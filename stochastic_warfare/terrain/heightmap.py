"""Elevation data layer backed by a 2-D numpy array.

Grid convention: ``grid[0, 0]`` is the south-west corner.  Row index
increases northward, column index increases eastward.  The grid origin is
specified in ENU meters.  Bilinear interpolation is used for sub-cell
queries; slope and aspect are derived from the gradient of the surface.
"""

from __future__ import annotations

import copy
from typing import Any

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.core.types import Meters, Position, Radians


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class HeightmapConfig(BaseModel):
    """Metadata describing the spatial extent of a heightmap grid."""

    origin_easting: float = 0.0
    origin_northing: float = 0.0
    cell_size: float  # meters per cell
    no_data_value: float = -9999.0


# ---------------------------------------------------------------------------
# Heightmap
# ---------------------------------------------------------------------------


class Heightmap:
    """Raster elevation model with bilinear interpolation.

    Parameters
    ----------
    data:
        2-D float array of elevations (meters ASL).  ``data[0, 0]`` is the
        south-west corner of the data extent.
    config:
        Grid geometry metadata.
    """

    def __init__(self, data: np.ndarray, config: HeightmapConfig) -> None:
        if data.ndim != 2:
            raise ValueError("heightmap data must be 2-D")
        self._data = data.astype(np.float64, copy=False)
        self._config = config

        # Cached derived arrays (computed lazily)
        self._slope_grid: np.ndarray | None = None
        self._aspect_grid: np.ndarray | None = None
        self._refresh_caches()

    def _refresh_caches(self) -> None:
        """Cache immutable grid scalar geometry and zero-copy elevation views."""
        nrows, ncols = self._data.shape
        self._nrows: int = int(nrows)
        self._ncols: int = int(ncols)
        self._max_row: int = self._nrows - 1
        self._max_col: int = self._ncols - 1
        self._max_row_f: float = float(self._max_row)
        self._max_col_f: float = float(self._max_col)
        self._origin_e: float = float(self._config.origin_easting)
        self._origin_n: float = float(self._config.origin_northing)
        self._cell_size: float = float(self._config.cell_size)
        # Zero-copy views automatically reflect in-place self._data[r, c] writes
        # (e.g. nuclear crater modification).
        self._mv: memoryview = memoryview(self._data)
        self._flat_data: np.ndarray | None = (
            self._data.ravel() if self._data.flags.c_contiguous else None
        )

    # ------------------------------------------------------------------
    # Core queries
    # ------------------------------------------------------------------

    def elevation_at(self, pos: Position) -> Meters:
        """Bilinear-interpolated elevation at an ENU position."""
        cs = self._cell_size
        col_f = (pos.easting - self._origin_e) / cs - 0.5
        row_f = (pos.northing - self._origin_n) / cs - 0.5
        return self._bilinear(row_f, col_f)

    def elevation_at_batch(
        self, eastings: np.ndarray, northings: np.ndarray
    ) -> np.ndarray:
        """Vectorized bilinear-interpolated elevation for arrays of positions.

        Parameters
        ----------
        eastings:
            1-D array of easting coordinates (ENU meters).
        northings:
            1-D array of northing coordinates (ENU meters).

        Returns
        -------
        1-D array of elevations.
        """
        cs = self._cell_size
        col_f = (eastings - self._origin_e) / cs - 0.5
        row_f = (northings - self._origin_n) / cs - 0.5
        return self._bilinear_batch_from_grid(row_f, col_f)

    def elevation_and_bounds_batch(
        self, eastings: np.ndarray, northings: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Fused vectorized bounds check and bilinear elevation lookup.

        Computes fractional grid coordinates once and returns
        ``(elevations, in_bounds)`` with exact parity to calling
        :meth:`elevation_at_batch` and :meth:`in_bounds_batch`.
        """
        cs = self._cell_size
        col_f = (eastings - self._origin_e) / cs - 0.5
        row_f = (northings - self._origin_n) / cs - 0.5
        in_bounds = (
            (row_f >= 0.0)
            & (row_f <= self._max_row_f)
            & (col_f >= 0.0)
            & (col_f <= self._max_col_f)
        )
        elevations = self._bilinear_batch_from_grid(row_f, col_f)
        return elevations, in_bounds

    def in_bounds_batch(
        self, eastings: np.ndarray, northings: np.ndarray
    ) -> np.ndarray:
        """Vectorized bounds check for arrays of positions.

        Returns a boolean array: True where positions fall within the grid.
        """
        cs = self._cell_size
        col_f = (eastings - self._origin_e) / cs - 0.5
        row_f = (northings - self._origin_n) / cs - 0.5
        return (
            (row_f >= 0.0)
            & (row_f <= self._max_row_f)
            & (col_f >= 0.0)
            & (col_f <= self._max_col_f)
        )

    def elevation_at_grid(self, row: int, col: int) -> Meters:
        """Elevation at an integer grid cell."""
        return float(self._data.item(row, col))

    def slope_at(self, pos: Position) -> Radians:
        """Terrain slope (steepest descent angle) at an ENU position."""
        row, col = self.enu_to_grid(pos)
        return float(self.slope_grid().item(row, col))

    def aspect_at(self, pos: Position) -> Radians:
        """Downhill direction (north-referenced azimuth) at an ENU position."""
        row, col = self.enu_to_grid(pos)
        return float(self.aspect_grid().item(row, col))

    def slope_grid(self) -> np.ndarray:
        """Full slope array (cached).  Units: radians."""
        if self._slope_grid is None:
            self._compute_gradients()
        return self._slope_grid  # type: ignore[return-value]

    def aspect_grid(self) -> np.ndarray:
        """Full aspect array (cached).  Units: radians, 0 = north."""
        if self._aspect_grid is None:
            self._compute_gradients()
        return self._aspect_grid  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Grid geometry
    # ------------------------------------------------------------------

    def grid_to_enu(self, row: int, col: int) -> Position:
        """Convert integer grid indices to an ENU position (cell centre)."""
        cs = self._cell_size
        easting = self._origin_e + (col + 0.5) * cs
        northing = self._origin_n + (row + 0.5) * cs
        return Position(easting, northing, float(self._data.item(row, col)))

    def enu_to_grid(self, pos: Position) -> tuple[int, int]:
        """Convert an ENU position to the nearest grid cell (row, col)."""
        cs = self._cell_size
        col = round((pos.easting - self._origin_e) / cs - 0.5)
        row = round((pos.northing - self._origin_n) / cs - 0.5)
        max_row = self._max_row
        if row < 0:
            row = 0
        elif row > max_row:
            row = max_row
        max_col = self._max_col
        if col < 0:
            col = 0
        elif col > max_col:
            col = max_col
        return (row, col)

    def in_bounds(self, pos: Position) -> bool:
        """True if the ENU position falls within the grid extent."""
        cs = self._cell_size
        col_f = (pos.easting - self._origin_e) / cs - 0.5
        row_f = (pos.northing - self._origin_n) / cs - 0.5
        return 0.0 <= row_f <= self._max_row_f and 0.0 <= col_f <= self._max_col_f

    @property
    def shape(self) -> tuple[int, int]:
        """(rows, cols) of the underlying grid."""
        return (self._nrows, self._ncols)

    @property
    def cell_size(self) -> Meters:
        return self._cell_size

    @property
    def extent(self) -> tuple[float, float, float, float]:
        """Spatial extent as (min_easting, max_easting, min_northing, max_northing)."""
        cs = self._cell_size
        return (
            self._origin_e,
            self._origin_e + self._ncols * cs,
            self._origin_n,
            self._origin_n + self._nrows * cs,
        )

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def get_state(self) -> dict:
        return {
            "data": self._data.tolist(),
            "config": self._config.model_dump(),
        }

    def set_state(self, state: dict) -> None:
        self._data = np.array(state["data"], dtype=np.float64)
        self._config = HeightmapConfig.model_validate(state["config"])
        self._slope_grid = None
        self._aspect_grid = None
        self._refresh_caches()

    def __getstate__(self) -> dict[str, Any]:
        return {
            "_data": self._data,
            "_config": self._config,
            "_slope_grid": self._slope_grid,
            "_aspect_grid": self._aspect_grid,
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._data = state["_data"]
        self._config = state["_config"]
        self._slope_grid = state["_slope_grid"]
        self._aspect_grid = state["_aspect_grid"]
        self._refresh_caches()

    def __deepcopy__(self, memo: dict[int, Any]) -> Heightmap:
        clone = self.__class__.__new__(self.__class__)
        memo[id(self)] = clone
        clone._data = copy.deepcopy(self._data, memo)
        clone._config = copy.deepcopy(self._config, memo)
        clone._slope_grid = copy.deepcopy(self._slope_grid, memo)
        clone._aspect_grid = copy.deepcopy(self._aspect_grid, memo)
        clone._refresh_caches()
        return clone

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _enu_to_grid_float(self, pos: Position) -> tuple[float, float]:
        """Return fractional (col, row) for an ENU position."""
        cs = self._cell_size
        col_f = (pos.easting - self._origin_e) / cs - 0.5
        row_f = (pos.northing - self._origin_n) / cs - 0.5
        return (col_f, row_f)

    def _bilinear(self, row_f: float, col_f: float) -> float:
        """Bilinear interpolation of the elevation grid."""
        max_row_f = self._max_row_f
        if not (row_f > 0.0):
            row_f = 0.0
        elif row_f > max_row_f:
            row_f = max_row_f

        max_col_f = self._max_col_f
        if not (col_f > 0.0):
            col_f = 0.0
        elif col_f > max_col_f:
            col_f = max_col_f

        r0 = int(row_f)
        c0 = int(col_f)
        r1 = r0 + 1 if r0 < self._max_row else self._max_row
        c1 = c0 + 1 if c0 < self._max_col else self._max_col

        dr = row_f - r0
        dc = col_f - c0
        om_dr = 1.0 - dr
        om_dc = 1.0 - dc

        mv = self._mv
        return (
            mv[r0, c0] * om_dr * om_dc
            + mv[r0, c1] * om_dr * dc
            + mv[r1, c0] * dr * om_dc
            + mv[r1, c1] * dr * dc
        )

    def _bilinear_batch_from_grid(
        self,
        row_f: np.ndarray,
        col_f: np.ndarray,
        *,
        already_clamped: bool = False,
        strict_interior: bool = False,
        consume_coords: bool = False,
    ) -> np.ndarray:
        """Vectorized bilinear interpolation from fractional grid coordinates.

        Preserves exact IEEE-754 summation order of the four corner terms:
        ``((v00*(1-dr))*(1-dc) + (v01*(1-dr))*dc) + (v10*dr)*(1-dc) + (v11*dr)*dc``.
        """
        max_row = self._max_row
        max_col = self._max_col

        if not already_clamped:
            if consume_coords:
                np.clip(row_f, 0.0, self._max_row_f, out=row_f)
                np.clip(col_f, 0.0, self._max_col_f, out=col_f)
            else:
                row_f = np.clip(row_f, 0.0, self._max_row_f)
                col_f = np.clip(col_f, 0.0, self._max_col_f)

        # Clamped values are >= 0.0, so truncation matches floor bit-for-bit.
        r0 = row_f.astype(np.intp)
        c0 = col_f.astype(np.intp)

        if consume_coords:
            row_f -= r0
            col_f -= c0
            dr = row_f
            dc = col_f
        else:
            dr = row_f - r0
            dc = col_f - c0

        om_dr = 1.0 - dr
        om_dc = 1.0 - dc

        flat_data = self._flat_data
        if flat_data is not None:
            ncols = self._ncols
            if strict_interior:
                idx = r0 * ncols
                idx += c0
                out = flat_data.take(idx)
                out *= om_dr
                out *= om_dc

                idx += 1
                tmp = flat_data.take(idx)
                tmp *= om_dr
                tmp *= dc
                out += tmp

                idx += ncols - 1
                flat_data.take(idx, out=tmp)
                tmp *= dr
                tmp *= om_dc
                out += tmp

                idx += 1
                flat_data.take(idx, out=tmp)
                tmp *= dr
                tmp *= dc
                out += tmp
                return out

            r1 = np.minimum(r0 + 1, max_row)
            c1 = np.minimum(c0 + 1, max_col)
            row0 = r0 * ncols
            row1 = r1 * ncols

            out = flat_data.take(row0 + c0)
            out *= om_dr
            out *= om_dc

            tmp = flat_data.take(row0 + c1)
            tmp *= om_dr
            tmp *= dc
            out += tmp

            flat_data.take(row1 + c0, out=tmp)
            tmp *= dr
            tmp *= om_dc
            out += tmp

            flat_data.take(row1 + c1, out=tmp)
            tmp *= dr
            tmp *= dc
            out += tmp
            return out

        data = self._data
        if strict_interior:
            r1 = r0 + 1
            c1 = c0 + 1
        else:
            r1 = np.minimum(r0 + 1, max_row)
            c1 = np.minimum(c0 + 1, max_col)

        out = data[r0, c0].copy()
        out *= om_dr
        out *= om_dc

        tmp = data[r0, c1].copy()
        tmp *= om_dr
        tmp *= dc
        out += tmp

        tmp = data[r1, c0].copy()
        tmp *= dr
        tmp *= om_dc
        out += tmp

        tmp = data[r1, c1].copy()
        tmp *= dr
        tmp *= dc
        out += tmp
        return out

    def _compute_gradients(self) -> None:
        """Compute slope and aspect grids from elevation via np.gradient."""
        cs = self._cell_size
        # np.gradient returns [dz/drow, dz/dcol] — row increases northward
        dz_dn, dz_de = np.gradient(self._data, cs)

        self._slope_grid = np.arctan(np.sqrt(dz_de**2 + dz_dn**2))
        # Aspect: azimuth of downhill direction (north-referenced)
        # Downhill = negative gradient direction
        self._aspect_grid = np.arctan2(-dz_de, -dz_dn) % (2 * np.pi)
