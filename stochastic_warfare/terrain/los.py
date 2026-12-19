"""Line-of-sight analysis: DDA raycasting through the heightmap grid.

Checks terrain and building obstructions.  Earth curvature correction
applied for ranges > 2 km using the 4/3 effective earth radius model.

Phase 13a-4: Multi-tick LOS cache with selective invalidation based on
dirty grid cells (units that moved).
Phase 13a-5: Vectorized viewshed computation using numpy broadcasting.
"""

from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

from stochastic_warfare.core.numba_utils import optional_jit
from stochastic_warfare.core.types import Meters, Position
from stochastic_warfare.terrain.classification import (
    TerrainClassification,
    _VegetationHeightCache,
)
from stochastic_warfare.terrain.heightmap import Heightmap
from stochastic_warfare.terrain.infrastructure import InfrastructureManager


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_K_FACTOR: float = 4.0 / 3.0
_R_EARTH: float = 6_371_000.0
_SCALAR_MAX_STEPS: int = 48
_SCALAR_PREFIX_STEPS: int = 8

# Read-only step index buffer (32 KiB) avoiding repeated np.arange allocations
_STEPS_BUF_SIZE: int = 4096
_STEPS_BUF: np.ndarray = np.arange(1, _STEPS_BUF_SIZE + 1, dtype=np.float64)
_STEPS_BUF.setflags(write=False)


def _fracs_slice(start: int, num_steps: int) -> np.ndarray:
    """Return float64 ray fractions ``i / num_steps`` for ``i in range(start, num_steps)``."""
    if num_steps <= _STEPS_BUF_SIZE + 1:
        return _STEPS_BUF[start - 1 : num_steps - 1] / num_steps
    return np.arange(start, num_steps, dtype=np.float64) / num_steps


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


class LOSResult(NamedTuple):
    """Line-of-sight check result."""

    visible: bool
    blocked_at: Position | None
    blocked_by: str | None  # "terrain" or "building"
    grazing_distance: Meters | None  # closest clearance distance


LOSCacheCell = tuple[int, int]
LOSCacheKey = tuple[int, int, int, int, int, int]


# ---------------------------------------------------------------------------
# JIT kernel for terrain-only ray march
# ---------------------------------------------------------------------------


@optional_jit
def _los_terrain_kernel(
    obs_e: float, obs_n: float,
    obs_elev: float, tgt_elev: float,
    dx: float, dy: float,
    total_dist: float, num_steps: int,
    k_factor: float, r_earth: float,
    heightmap_data: np.ndarray,
    origin_e: float, origin_n: float, cell_size: float,
) -> tuple[int, float]:
    """JIT-compiled terrain-only LOS ray march.

    Returns (blocked_step, min_clearance).
    blocked_step = -1 if not blocked, otherwise the step index.
    """
    min_clearance = 1e30  # large initial value
    nrows = heightmap_data.shape[0]
    ncols = heightmap_data.shape[1]

    for i in range(1, num_steps):
        frac = i / num_steps
        d = frac * total_dist

        sample_e = obs_e + dx * frac
        sample_n = obs_n + dy * frac

        # Bounds check (inline)
        col_f = (sample_e - origin_e) / cell_size - 0.5
        row_f = (sample_n - origin_n) / cell_size - 0.5
        if row_f < 0 or row_f > nrows - 1 or col_f < 0 or col_f > ncols - 1:
            continue

        # Bilinear interpolation (inline)
        r0 = int(math.floor(row_f))
        c0 = int(math.floor(col_f))
        r1 = min(r0 + 1, nrows - 1)
        c1 = min(c0 + 1, ncols - 1)
        fr = row_f - r0
        fc = col_f - c0
        terrain_elev = (
            heightmap_data[r0, c0] * (1 - fr) * (1 - fc)
            + heightmap_data[r1, c0] * fr * (1 - fc)
            + heightmap_data[r0, c1] * (1 - fr) * fc
            + heightmap_data[r1, c1] * fr * fc
        )

        # Earth curvature
        curvature_drop = (d * (total_dist - d)) / (2 * k_factor * r_earth)
        ray_elev = obs_elev + (tgt_elev - obs_elev) * frac - curvature_drop
        clearance = ray_elev - terrain_elev

        if clearance < min_clearance:
            min_clearance = clearance

        if clearance < 0:
            return (i, min_clearance)

    return (-1, min_clearance)


# ---------------------------------------------------------------------------
# LOSEngine
# ---------------------------------------------------------------------------


class LOSEngine:
    """Terrain-aware line-of-sight analysis.

    Parameters
    ----------
    heightmap:
        Elevation data.
    infrastructure:
        Optional building data for obstruction checking.

    Notes
    -----
    A per-tick LOS result cache avoids redundant ray-march computations
    when the same observer→target pair is checked more than once in a
    single simulation tick (e.g. detection and engagement in the same
    tick, or viewshed computation).  Call :meth:`clear_los_cache` at the
    start of each tick (or whenever unit positions change).
    """

    def __init__(
        self,
        heightmap: Heightmap,
        infrastructure: InfrastructureManager | None = None,
        classification: TerrainClassification | None = None,
    ) -> None:
        self._hm = heightmap
        self._infra = infrastructure
        self._classification = classification
        self._vegetation_density: float = 1.0  # seasonal modulation (0-1)
        # Per-tick LOS result cache.
        # Key: (obs_row, obs_col, tgt_row, tgt_col, obs_height_cm, tgt_height_cm)
        # Value: LOSResult
        self._los_cache: dict[tuple[int, int, int, int, int, int], LOSResult] = {}

    def set_vegetation_density(self, factor: float) -> None:
        """Set seasonal vegetation density (0-1) for LOS blocking modulation."""
        self._vegetation_density = max(0.0, min(1.0, factor))

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def clear_los_cache(self) -> None:
        """Clear the per-tick LOS result cache.

        Should be called at the start of each simulation tick so that
        stale results from prior ticks (before movement) are discarded.
        """
        self._los_cache.clear()

    def invalidate_cells(self, dirty_cells: set[tuple[int, int]]) -> None:
        """Selectively invalidate cache entries involving dirty grid cells.

        Only removes entries whose observer OR target grid cell is in
        *dirty_cells*.  More efficient than :meth:`clear_los_cache` when
        only a few units moved (Phase 13a-4).

        Parameters
        ----------
        dirty_cells:
            Set of (row, col) grid cells that changed (units moved to/from).
        """
        if not dirty_cells or not self._los_cache:
            return
        keys_to_remove = [
            key for key in self._los_cache
            if (key[0], key[1]) in dirty_cells or (key[2], key[3]) in dirty_cells
        ]
        for key in keys_to_remove:
            del self._los_cache[key]

    @property
    def los_cache_size(self) -> int:
        """Number of entries currently in the LOS cache."""
        return len(self._los_cache)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def cache_cell(self, position: Position) -> LOSCacheCell:
        """Return the exact grid-cell identity used by the LOS cache."""
        return self._hm.enu_to_grid(position)

    @staticmethod
    def cache_key(
        observer_cell: LOSCacheCell,
        target_cell: LOSCacheCell,
        observer_height: Meters = 1.8,
        target_height: Meters = 0.0,
    ) -> LOSCacheKey:
        """Return the directed cell-and-height identity used by LOS results."""
        obs_row, obs_col = observer_cell
        tgt_row, tgt_col = target_cell
        if observer_height == 1.8 and target_height == 0.0:
            return (obs_row, obs_col, tgt_row, tgt_col, 180, 0)
        obs_h_cm = 180 if observer_height == 1.8 else int(round(observer_height * 100))
        tgt_h_cm = 0 if target_height == 0.0 else int(round(target_height * 100))
        return (obs_row, obs_col, tgt_row, tgt_col, obs_h_cm, tgt_h_cm)

    def check_los(
        self,
        observer: Position,
        target: Position,
        observer_height: Meters = 1.8,
        target_height: Meters = 0.0,
    ) -> LOSResult:
        """Check line of sight from observer to target.

        Returns a :class:`LOSResult` indicating whether the target is
        visible and, if not, what blocks the view.

        Uses vectorized numpy operations for the ray march when no
        infrastructure (building) data is present — including classified
        vegetation-height grids. Falls back to per-sample scalar lookups
        when buildings (or custom non-raster classification objects) must
        be checked.

        Results are cached by grid-cell coordinates and quantized height
        so that repeated queries for the same pair within a tick skip
        the expensive ray march.
        """
        hm = self._hm
        cs = hm._cell_size
        origin_e = hm._origin_e
        origin_n = hm._origin_n
        max_row = hm._max_row
        max_col = hm._max_col

        obs_e = observer.easting
        obs_n = observer.northing
        tgt_e = target.easting
        tgt_n = target.northing

        # Build cache key from grid-cell coordinates + quantized heights
        # (centimetre precision avoids float-key issues), reusing fractional
        # grid coordinates for endpoint bilinear lookups on cache miss.
        obs_col_f = (obs_e - origin_e) / cs - 0.5
        obs_row_f = (obs_n - origin_n) / cs - 0.5
        obs_row = round(obs_row_f)
        if obs_row < 0:
            obs_row = 0
        elif obs_row > max_row:
            obs_row = max_row
        obs_col = round(obs_col_f)
        if obs_col < 0:
            obs_col = 0
        elif obs_col > max_col:
            obs_col = max_col

        tgt_col_f = (tgt_e - origin_e) / cs - 0.5
        tgt_row_f = (tgt_n - origin_n) / cs - 0.5
        tgt_row = round(tgt_row_f)
        if tgt_row < 0:
            tgt_row = 0
        elif tgt_row > max_row:
            tgt_row = max_row
        tgt_col = round(tgt_col_f)
        if tgt_col < 0:
            tgt_col = 0
        elif tgt_col > max_col:
            tgt_col = max_col

        if observer_height == 1.8 and target_height == 0.0:
            cache_key: LOSCacheKey = (obs_row, obs_col, tgt_row, tgt_col, 180, 0)
        else:
            obs_h_cm = 180 if observer_height == 1.8 else int(round(observer_height * 100))
            tgt_h_cm = 0 if target_height == 0.0 else int(round(target_height * 100))
            cache_key = (obs_row, obs_col, tgt_row, tgt_col, obs_h_cm, tgt_h_cm)

        cached = self._los_cache.get(cache_key)
        if cached is not None:
            return cached

        dx = tgt_e - obs_e
        dy = tgt_n - obs_n
        total_dist = math.sqrt(dx * dx + dy * dy)

        if total_dist < 1.0:
            result = LOSResult(True, None, None, None)
            self._los_cache[cache_key] = result
            return result

        obs_elev = hm._bilinear(obs_row_f, obs_col_f) + observer_height
        tgt_elev = hm._bilinear(tgt_row_f, tgt_col_f) + target_height

        num_steps = max(2, int(total_dist / (cs / 2.0)))

        infra = self._infra
        has_buildings = infra is not None and (
            not isinstance(infra, InfrastructureManager) or infra._building_tree is not None
        )
        cls = self._classification

        if not has_buildings:
            if cls is None:
                result = self._check_los_vectorized(
                    observer, obs_elev, tgt_elev, dx, dy, total_dist,
                    num_steps, _K_FACTOR, _R_EARTH,
                )
            elif isinstance(cls, TerrainClassification):
                veg_cache = cls._get_veg_cache_for_los()
                if veg_cache is not None:
                    result = self._check_los_vectorized_vegetation(
                        observer, obs_elev, tgt_elev, dx, dy, total_dist,
                        num_steps, _K_FACTOR, _R_EARTH,
                        cls, veg_cache,
                    )
                else:
                    result = self._check_los_scalar(
                        observer, obs_elev, tgt_elev, dx, dy, total_dist,
                        num_steps, _K_FACTOR, _R_EARTH,
                    )
            else:
                result = self._check_los_scalar(
                    observer, obs_elev, tgt_elev, dx, dy, total_dist,
                    num_steps, _K_FACTOR, _R_EARTH,
                )
        else:
            result = self._check_los_scalar(
                observer, obs_elev, tgt_elev, dx, dy, total_dist,
                num_steps, _K_FACTOR, _R_EARTH,
            )

        self._los_cache[cache_key] = result
        return result

    def _check_los_vectorized(
        self,
        observer: Position,
        obs_elev: float,
        tgt_elev: float,
        dx: float,
        dy: float,
        total_dist: float,
        num_steps: int,
        k_factor: float,
        r_earth: float,
    ) -> LOSResult:
        """Fused vectorized LOS ray march with bit-exact scalar early-block prefix."""
        n_samples = num_steps - 1
        if n_samples <= 0:
            return LOSResult(True, None, None, None)

        hm = self._hm
        obs_e = observer.easting
        obs_n = observer.northing
        origin_e = hm._origin_e
        origin_n = hm._origin_n
        cs = hm._cell_size
        max_row = hm._max_row
        max_col = hm._max_col
        max_row_f = hm._max_row_f
        max_col_f = hm._max_col_f
        elev_diff = tgt_elev - obs_elev
        curv_denom = 2 * k_factor * r_earth

        # Monotonicity of IEEE-754 affine maps means the endpoint fractional
        # grid coordinates bound every intermediate ray sample exactly.
        f_first = 1.0 / num_steps
        f_last = n_samples / num_steps
        c_first = (obs_e + dx * f_first - origin_e) / cs - 0.5
        c_last = (obs_e + dx * f_last - origin_e) / cs - 0.5
        r_first = (obs_n + dy * f_first - origin_n) / cs - 0.5
        r_last = (obs_n + dy * f_last - origin_n) / cs - 0.5

        if (
            (c_first < 0.0 and c_last < 0.0)
            or (c_first > max_col_f and c_last > max_col_f)
            or (r_first < 0.0 and r_last < 0.0)
            or (r_first > max_row_f and r_last > max_row_f)
        ):
            return LOSResult(True, None, None, None)

        all_in_bounds = (
            0.0 <= c_first <= max_col_f
            and 0.0 <= c_last <= max_col_f
            and 0.0 <= r_first <= max_row_f
            and 0.0 <= r_last <= max_row_f
        )
        strict_interior = (
            all_in_bounds
            and c_first < max_col_f
            and c_last < max_col_f
            and r_first < max_row_f
            and r_last < max_row_f
        )

        min_clearance = float("inf")
        start = 1

        # Stage 1: pure-Python memoryview scalar pass for short rays or early
        # blockage prefix (avoids NumPy dispatch overhead when blocked early).
        if all_in_bounds:
            scalar_end = n_samples if n_samples <= _SCALAR_MAX_STEPS else _SCALAR_PREFIX_STEPS
            mv = hm._mv
            if strict_interior:
                for i in range(1, scalar_end + 1):
                    frac = i / num_steps
                    sample_e = obs_e + dx * frac
                    sample_n = obs_n + dy * frac
                    col_f_s = (sample_e - origin_e) / cs - 0.5
                    row_f_s = (sample_n - origin_n) / cs - 0.5
                    r0 = int(row_f_s)
                    c0 = int(col_f_s)
                    r1 = r0 + 1
                    c1 = c0 + 1
                    dr = row_f_s - r0
                    dc = col_f_s - c0
                    om_dr = 1.0 - dr
                    om_dc = 1.0 - dc
                    terrain_elev_s = (
                        mv[r0, c0] * om_dr * om_dc
                        + mv[r0, c1] * om_dr * dc
                        + mv[r1, c0] * dr * om_dc
                        + mv[r1, c1] * dr * dc
                    )
                    d_s = frac * total_dist
                    curv_s = (d_s * (total_dist - d_s)) / curv_denom
                    clearance_s = obs_elev + elev_diff * frac - curv_s - terrain_elev_s
                    if clearance_s < 0.0:
                        return LOSResult(False, Position(sample_e, sample_n), "terrain", 0.0)
                    if clearance_s < min_clearance:
                        min_clearance = clearance_s
                    elif clearance_s != clearance_s:
                        min_clearance = clearance_s
            else:
                for i in range(1, scalar_end + 1):
                    frac = i / num_steps
                    sample_e = obs_e + dx * frac
                    sample_n = obs_n + dy * frac
                    col_f_s = (sample_e - origin_e) / cs - 0.5
                    row_f_s = (sample_n - origin_n) / cs - 0.5
                    r0 = int(row_f_s)
                    c0 = int(col_f_s)
                    r1 = r0 + 1 if r0 < max_row else max_row
                    c1 = c0 + 1 if c0 < max_col else max_col
                    dr = row_f_s - r0
                    dc = col_f_s - c0
                    om_dr = 1.0 - dr
                    om_dc = 1.0 - dc
                    terrain_elev_s = (
                        mv[r0, c0] * om_dr * om_dc
                        + mv[r0, c1] * om_dr * dc
                        + mv[r1, c0] * dr * om_dc
                        + mv[r1, c1] * dr * dc
                    )
                    d_s = frac * total_dist
                    curv_s = (d_s * (total_dist - d_s)) / curv_denom
                    clearance_s = obs_elev + elev_diff * frac - curv_s - terrain_elev_s
                    if clearance_s < 0.0:
                        return LOSResult(False, Position(sample_e, sample_n), "terrain", 0.0)
                    if clearance_s < min_clearance:
                        min_clearance = clearance_s
                    elif clearance_s != clearance_s:
                        min_clearance = clearance_s

            if scalar_end == n_samples:
                return LOSResult(True, None, None, min_clearance)
            start = scalar_end + 1

        # Stage 2: fused vectorized NumPy ray march (computes grid coords once)
        fracs = _fracs_slice(start, num_steps)

        col_f = fracs * dx
        col_f += obs_e
        if origin_e != 0.0:
            col_f -= origin_e
        col_f /= cs
        col_f -= 0.5

        row_f = fracs * dy
        row_f += obs_n
        if origin_n != 0.0:
            row_f -= origin_n
        row_f /= cs
        row_f -= 0.5

        if all_in_bounds:
            terrain_elev = hm._bilinear_batch_from_grid(
                row_f,
                col_f,
                already_clamped=True,
                strict_interior=strict_interior,
                consume_coords=True,
            )
            in_bounds: np.ndarray | None = None
        else:
            in_bounds = (
                (row_f >= 0.0)
                & (row_f <= max_row_f)
                & (col_f >= 0.0)
                & (col_f <= max_col_f)
            )
            if not bool(in_bounds.any()):
                return LOSResult(True, None, None, None)
            terrain_elev = hm._bilinear_batch_from_grid(
                row_f,
                col_f,
                already_clamped=False,
                strict_interior=False,
                consume_coords=True,
            )

        d = fracs * total_dist
        curv = total_dist - d
        curv *= d
        curv /= curv_denom

        clearance = fracs * elev_diff
        clearance += obs_elev
        clearance -= curv
        clearance -= terrain_elev

        if in_bounds is not None:
            clearance[~in_bounds] = np.inf

        rest_min = float(clearance.min())
        if rest_min < 0.0:
            idx = int(np.argmax(clearance < 0.0))
            frac_b = float(fracs.item(idx))
            return LOSResult(
                False,
                Position(obs_e + dx * frac_b, obs_n + dy * frac_b),
                "terrain",
                0.0,
            )
        if rest_min != rest_min:
            blocked_mask = clearance < 0.0
            if bool(blocked_mask.any()):
                idx = int(np.argmax(blocked_mask))
                frac_b = float(fracs.item(idx))
                return LOSResult(
                    False,
                    Position(obs_e + dx * frac_b, obs_n + dy * frac_b),
                    "terrain",
                    0.0,
                )
            min_clearance = rest_min
        elif rest_min < min_clearance:
            min_clearance = rest_min

        return LOSResult(True, None, None, min_clearance)

    def _check_los_vectorized_vegetation(
        self,
        observer: Position,
        obs_elev: float,
        tgt_elev: float,
        dx: float,
        dy: float,
        total_dist: float,
        num_steps: int,
        k_factor: float,
        r_earth: float,
        classification: TerrainClassification,
        veg_cache: _VegetationHeightCache,
    ) -> LOSResult:
        """Vectorized LOS ray march with cached 2-D vegetation heights (no buildings)."""
        veg_density = self._vegetation_density
        if veg_density == 0.0:
            return self._check_los_vectorized(
                observer, obs_elev, tgt_elev, dx, dy, total_dist,
                num_steps, k_factor, r_earth,
            )

        n_samples = num_steps - 1
        if n_samples <= 0:
            return LOSResult(True, None, None, None)

        hm = self._hm
        obs_e = observer.easting
        obs_n = observer.northing
        origin_e = hm._origin_e
        origin_n = hm._origin_n
        cs = hm._cell_size
        max_row = hm._max_row
        max_col = hm._max_col
        max_row_f = hm._max_row_f
        max_col_f = hm._max_col_f
        elev_diff = tgt_elev - obs_elev
        curv_denom = 2 * k_factor * r_earth

        cls_origin_e = classification._origin_e
        cls_origin_n = classification._origin_n
        cls_cs = classification._cell_size
        cls_max_row = classification._max_row
        cls_max_col = classification._max_col
        cls_ncols = classification._ncols
        same_grid = (
            cls_origin_e == origin_e
            and cls_origin_n == origin_n
            and cls_cs == cs
        )

        f_first = 1.0 / num_steps
        f_last = n_samples / num_steps
        c_first = (obs_e + dx * f_first - origin_e) / cs - 0.5
        c_last = (obs_e + dx * f_last - origin_e) / cs - 0.5
        r_first = (obs_n + dy * f_first - origin_n) / cs - 0.5
        r_last = (obs_n + dy * f_last - origin_n) / cs - 0.5

        if (
            (c_first < 0.0 and c_last < 0.0)
            or (c_first > max_col_f and c_last > max_col_f)
            or (r_first < 0.0 and r_last < 0.0)
            or (r_first > max_row_f and r_last > max_row_f)
        ):
            return LOSResult(True, None, None, None)

        all_in_bounds = (
            0.0 <= c_first <= max_col_f
            and 0.0 <= c_last <= max_col_f
            and 0.0 <= r_first <= max_row_f
            and 0.0 <= r_last <= max_row_f
        )
        strict_interior = (
            all_in_bounds
            and c_first < max_col_f
            and c_last < max_col_f
            and r_first < max_row_f
            and r_last < max_row_f
        )

        min_clearance = float("inf")
        start = 1

        # Stage 1: pure-Python memoryview prefix (short rays or early block)
        if all_in_bounds:
            scalar_end = n_samples if n_samples <= _SCALAR_MAX_STEPS else _SCALAR_PREFIX_STEPS
            mv = hm._mv
            veg_mv = veg_cache.mv
            assert veg_mv is not None
            for i in range(1, scalar_end + 1):
                frac = i / num_steps
                sample_e = obs_e + dx * frac
                sample_n = obs_n + dy * frac
                col_f_s = (sample_e - origin_e) / cs - 0.5
                row_f_s = (sample_n - origin_n) / cs - 0.5
                r0 = int(row_f_s)
                c0 = int(col_f_s)
                r1 = r0 + 1 if r0 < max_row else max_row
                c1 = c0 + 1 if c0 < max_col else max_col
                dr = row_f_s - r0
                dc = col_f_s - c0
                om_dr = 1.0 - dr
                om_dc = 1.0 - dc
                terrain_elev_s = (
                    mv[r0, c0] * om_dr * om_dc
                    + mv[r0, c1] * om_dr * dc
                    + mv[r1, c0] * dr * om_dc
                    + mv[r1, c1] * dr * dc
                )
                if same_grid:
                    cls_r = round(row_f_s)
                    cls_c = round(col_f_s)
                else:
                    cls_c = round((sample_e - cls_origin_e) / cls_cs - 0.5)
                    cls_r = round((sample_n - cls_origin_n) / cls_cs - 0.5)
                if cls_r < 0:
                    cls_r = 0
                elif cls_r > cls_max_row:
                    cls_r = cls_max_row
                if cls_c < 0:
                    cls_c = 0
                elif cls_c > cls_max_col:
                    cls_c = cls_max_col
                veg_h_s = veg_mv[cls_r, cls_c] * veg_density
                surface_elev_s = terrain_elev_s + (veg_h_s if veg_h_s > 0.0 else 0.0)

                d_s = frac * total_dist
                curv_s = (d_s * (total_dist - d_s)) / curv_denom
                clearance_s = obs_elev + elev_diff * frac - curv_s - surface_elev_s
                if clearance_s < 0.0:
                    blocked_by = "vegetation" if veg_h_s > 0.0 else "terrain"
                    return LOSResult(False, Position(sample_e, sample_n), blocked_by, 0.0)
                if clearance_s < min_clearance:
                    min_clearance = clearance_s
                elif clearance_s != clearance_s:
                    min_clearance = clearance_s

            if scalar_end == n_samples:
                return LOSResult(True, None, None, min_clearance)
            start = scalar_end + 1

        # Stage 2: fused vectorized terrain + vegetation-height ray march
        fracs = _fracs_slice(start, num_steps)

        if same_grid:
            col_f = fracs * dx
            col_f += obs_e
            if origin_e != 0.0:
                col_f -= origin_e
            col_f /= cs
            col_f -= 0.5

            row_f = fracs * dy
            row_f += obs_n
            if origin_n != 0.0:
                row_f -= origin_n
            row_f /= cs
            row_f -= 0.5

            cls_r_arr = np.clip(np.rint(row_f), 0.0, float(cls_max_row)).astype(np.intp)
            cls_c_arr = np.clip(np.rint(col_f), 0.0, float(cls_max_col)).astype(np.intp)
        else:
            sample_e_arr = fracs * dx
            sample_e_arr += obs_e
            sample_n_arr = fracs * dy
            sample_n_arr += obs_n

            col_f = (sample_e_arr - origin_e) / cs - 0.5
            row_f = (sample_n_arr - origin_n) / cs - 0.5

            cls_col_f = (sample_e_arr - cls_origin_e) / cls_cs - 0.5
            cls_row_f = (sample_n_arr - cls_origin_n) / cls_cs - 0.5
            cls_r_arr = np.clip(np.rint(cls_row_f), 0.0, float(cls_max_row)).astype(np.intp)
            cls_c_arr = np.clip(np.rint(cls_col_f), 0.0, float(cls_max_col)).astype(np.intp)

        if all_in_bounds:
            terrain_elev = hm._bilinear_batch_from_grid(
                row_f,
                col_f,
                already_clamped=True,
                strict_interior=strict_interior,
                consume_coords=True,
            )
            in_bounds: np.ndarray | None = None
        else:
            in_bounds = (
                (row_f >= 0.0)
                & (row_f <= max_row_f)
                & (col_f >= 0.0)
                & (col_f <= max_col_f)
            )
            if not bool(in_bounds.any()):
                return LOSResult(True, None, None, None)
            terrain_elev = hm._bilinear_batch_from_grid(
                row_f,
                col_f,
                already_clamped=False,
                strict_interior=False,
                consume_coords=True,
            )

        veg_flat = veg_cache.flat
        assert veg_flat is not None
        cls_r_arr *= cls_ncols
        cls_r_arr += cls_c_arr
        veg_h = veg_flat.take(cls_r_arr)
        veg_h *= veg_density

        # Match scalar: surface_elev = terrain_elev + max(0.0, veg_h)
        terrain_elev += np.maximum(0.0, veg_h)

        d = fracs * total_dist
        curv = total_dist - d
        curv *= d
        curv /= curv_denom

        clearance = fracs * elev_diff
        clearance += obs_elev
        clearance -= curv
        clearance -= terrain_elev

        if in_bounds is not None:
            clearance[~in_bounds] = np.inf

        rest_min = float(clearance.min())
        if rest_min < 0.0:
            idx = int(np.argmax(clearance < 0.0))
            frac_b = float(fracs.item(idx))
            blocked_by = "vegetation" if float(veg_h.item(idx)) > 0.0 else "terrain"
            return LOSResult(
                False,
                Position(obs_e + dx * frac_b, obs_n + dy * frac_b),
                blocked_by,
                0.0,
            )
        if rest_min != rest_min:
            blocked_mask = clearance < 0.0
            if bool(blocked_mask.any()):
                idx = int(np.argmax(blocked_mask))
                frac_b = float(fracs.item(idx))
                blocked_by = "vegetation" if float(veg_h.item(idx)) > 0.0 else "terrain"
                return LOSResult(
                    False,
                    Position(obs_e + dx * frac_b, obs_n + dy * frac_b),
                    blocked_by,
                    0.0,
                )
            min_clearance = rest_min
        elif rest_min < min_clearance:
            min_clearance = rest_min

        return LOSResult(True, None, None, min_clearance)

    def _check_los_scalar(
        self,
        observer: Position,
        obs_elev: float,
        tgt_elev: float,
        dx: float,
        dy: float,
        total_dist: float,
        num_steps: int,
        k_factor: float,
        r_earth: float,
    ) -> LOSResult:
        """Scalar LOS ray march (with infrastructure/building checks)."""
        min_clearance = float("inf")

        for i in range(1, num_steps):
            frac = i / num_steps
            d = frac * total_dist

            sample_e = observer.easting + dx * frac
            sample_n = observer.northing + dy * frac
            sample_pos = Position(sample_e, sample_n)

            if not self._hm.in_bounds(sample_pos):
                continue

            terrain_elev = self._hm.elevation_at(sample_pos)

            building_h = 0.0
            if self._infra is not None:
                building_h = self._infra.max_building_height_at(sample_pos)

            # Phase 78a: vegetation height blocks ground-level LOS
            veg_h = 0.0
            if self._classification is not None:
                try:
                    props = self._classification.properties_at(sample_pos)
                    veg_h = props.vegetation_height * self._vegetation_density
                except (IndexError, ValueError):
                    pass

            surface_elev = terrain_elev + max(building_h, veg_h)

            curvature_drop = (d * (total_dist - d)) / (2 * k_factor * r_earth)
            ray_elev = obs_elev + (tgt_elev - obs_elev) * frac - curvature_drop
            clearance = ray_elev - surface_elev

            if clearance < min_clearance:
                min_clearance = clearance

            if clearance < 0:
                if building_h > 0 and building_h >= veg_h:
                    blocked_by = "building"
                elif veg_h > 0:
                    blocked_by = "vegetation"
                else:
                    blocked_by = "terrain"
                return LOSResult(False, sample_pos, blocked_by, 0.0)

        grazing = min_clearance if min_clearance < float("inf") else None
        return LOSResult(True, None, None, grazing)

    def _check_los_terrain_jit(
        self,
        observer: Position,
        obs_elev: float,
        tgt_elev: float,
        dx: float,
        dy: float,
        total_dist: float,
        num_steps: int,
        k_factor: float,
        r_earth: float,
    ) -> LOSResult:
        """JIT-accelerated terrain-only LOS check (no infrastructure)."""
        blocked_step, min_clearance = _los_terrain_kernel(
            observer.easting, observer.northing,
            obs_elev, tgt_elev,
            dx, dy, total_dist, num_steps,
            k_factor, r_earth,
            self._hm._data,
            self._hm._config.origin_easting,
            self._hm._config.origin_northing,
            self._hm._config.cell_size,
        )
        if blocked_step >= 0:
            frac = blocked_step / num_steps
            bx = observer.easting + dx * frac
            by = observer.northing + dy * frac
            return LOSResult(False, Position(bx, by), "terrain", 0.0)
        grazing = min_clearance if min_clearance < 1e29 else None
        return LOSResult(True, None, None, grazing)

    def visible_area(
        self,
        observer: Position,
        max_range: Meters,
        observer_height: Meters = 1.8,
        resolution: Meters | None = None,
    ) -> np.ndarray:
        """Compute a viewshed (boolean grid) around the observer.

        Returns a 2-D boolean array aligned with the heightmap where
        True = visible from the observer position.

        Uses vectorized distance computation to skip out-of-range cells
        (Phase 13a-5).  Individual LOS checks still go through
        :meth:`check_los` (which benefits from the per-tick cache).
        """
        rows, cols = self._hm.shape
        cs = self._hm.cell_size

        # Build grid-cell centre coordinate arrays
        row_indices = np.arange(rows)
        col_indices = np.arange(cols)
        # Northing increases with row, easting increases with col
        northings = self._hm._config.origin_northing + (row_indices + 0.5) * cs
        eastings = self._hm._config.origin_easting + (col_indices + 0.5) * cs

        # 2-D broadcast: (rows, 1) and (1, cols)
        de = eastings[np.newaxis, :] - observer.easting   # (1, cols)
        dn = northings[:, np.newaxis] - observer.northing  # (rows, 1)
        dist_sq = de * de + dn * dn
        max_range_sq = max_range * max_range
        in_range_mask = dist_sq <= max_range_sq

        viewshed = np.zeros((rows, cols), dtype=bool)

        # Get indices of in-range cells (avoids iterating all cells)
        in_range_rows, in_range_cols = np.where(in_range_mask)

        for idx in range(len(in_range_rows)):
            r = int(in_range_rows[idx])
            c = int(in_range_cols[idx])
            target = self._hm.grid_to_enu(r, c)
            result = self.check_los(observer, target, observer_height)
            viewshed[r, c] = result.visible

        return viewshed

    def los_profile(
        self, observer: Position, target: Position
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return the elevation profile along the LOS ray.

        Returns (distances, elevations) arrays.
        """
        dx = target.easting - observer.easting
        dy = target.northing - observer.northing
        total_dist = math.sqrt(dx * dx + dy * dy)

        num_samples = max(2, int(total_dist / (self._hm.cell_size / 2)))
        distances = np.linspace(0, total_dist, num_samples)
        elevations = np.zeros(num_samples)

        for i, d in enumerate(distances):
            frac = d / total_dist if total_dist > 0 else 0
            e = observer.easting + dx * frac
            n = observer.northing + dy * frac
            pos = Position(e, n)
            if self._hm.in_bounds(pos):
                elevations[i] = self._hm.elevation_at(pos)
            else:
                elevations[i] = 0.0

        return (distances, elevations)
