"""Bit-exact parity, mutation-invalidation, and performance contract tests for
Wave A Slice 2 terrain heightmap, classification, and LOS optimizations.
"""

from __future__ import annotations

import copy
import math
import pickle
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest

from stochastic_warfare.core.types import Position
from stochastic_warfare.terrain.classification import (
    DEFAULT_PROPERTIES,
    ClassificationConfig,
    LandCover,
    SoilType,
    TerrainClassification,
    TerrainProperties,
)
from stochastic_warfare.terrain.heightmap import Heightmap, HeightmapConfig
from stochastic_warfare.terrain.infrastructure import (
    Building,
    InfrastructureManager,
    Road,
    RoadType,
)
from stochastic_warfare.terrain.los import LOSEngine, LOSResult


# ---------------------------------------------------------------------------
# Reference baseline helpers (pre-optimization formulas for exact comparison)
# ---------------------------------------------------------------------------


def _ref_enu_to_grid(hm: Heightmap, pos: Position) -> tuple[int, int]:
    col_f = (pos.easting - hm._config.origin_easting) / hm._config.cell_size - 0.5
    row_f = (pos.northing - hm._config.origin_northing) / hm._config.cell_size - 0.5
    row = int(np.clip(round(row_f), 0, hm._data.shape[0] - 1))
    col = int(np.clip(round(col_f), 0, hm._data.shape[1] - 1))
    return (row, col)


def _ref_elevation_at(hm: Heightmap, pos: Position) -> float:
    nrows, ncols = hm._data.shape
    cs = hm._config.cell_size
    col_f = (pos.easting - hm._config.origin_easting) / cs - 0.5
    row_f = (pos.northing - hm._config.origin_northing) / cs - 0.5
    row_f = max(0.0, min(row_f, nrows - 1.0))
    col_f = max(0.0, min(col_f, ncols - 1.0))
    r0 = int(np.floor(row_f))
    c0 = int(np.floor(col_f))
    r1 = min(r0 + 1, nrows - 1)
    c1 = min(c0 + 1, ncols - 1)
    dr = row_f - r0
    dc = col_f - c0
    v00 = hm._data[r0, c0]
    v01 = hm._data[r0, c1]
    v10 = hm._data[r1, c0]
    v11 = hm._data[r1, c1]
    return float(
        v00 * (1 - dr) * (1 - dc)
        + v01 * (1 - dr) * dc
        + v10 * dr * (1 - dc)
        + v11 * dr * dc
    )


def _ref_elevation_at_batch(
    hm: Heightmap, eastings: np.ndarray, northings: np.ndarray
) -> np.ndarray:
    nrows, ncols = hm._data.shape
    cs = hm._config.cell_size
    col_f = (eastings - hm._config.origin_easting) / cs - 0.5
    row_f = (northings - hm._config.origin_northing) / cs - 0.5
    row_f = np.clip(row_f, 0.0, nrows - 1.0)
    col_f = np.clip(col_f, 0.0, ncols - 1.0)
    r0 = np.floor(row_f).astype(int)
    c0 = np.floor(col_f).astype(int)
    r1 = np.minimum(r0 + 1, nrows - 1)
    c1 = np.minimum(c0 + 1, ncols - 1)
    dr = row_f - r0
    dc = col_f - c0
    v00 = hm._data[r0, c0]
    v01 = hm._data[r0, c1]
    v10 = hm._data[r1, c0]
    v11 = hm._data[r1, c1]
    return (
        v00 * (1 - dr) * (1 - dc)
        + v01 * (1 - dr) * dc
        + v10 * dr * (1 - dc)
        + v11 * dr * dc
    )


def _assert_los_bit_exact(actual: LOSResult, expected: LOSResult) -> None:
    assert actual.visible is expected.visible
    assert actual.blocked_by == expected.blocked_by
    if expected.blocked_at is None:
        assert actual.blocked_at is None
    else:
        assert actual.blocked_at is not None
        assert actual.blocked_at.easting == expected.blocked_at.easting
        assert actual.blocked_at.northing == expected.blocked_at.northing
        assert actual.blocked_at.altitude == expected.blocked_at.altitude
    if expected.grazing_distance is None:
        assert actual.grazing_distance is None
    elif math.isnan(expected.grazing_distance):
        assert actual.grazing_distance is not None and math.isnan(actual.grazing_distance)
    else:
        assert actual.grazing_distance == expected.grazing_distance


def _rolling_heightmap(
    rows: int = 40,
    cols: int = 50,
    *,
    cell_size: float = 100.0,
    origin_e: float = 0.0,
    origin_n: float = 0.0,
    seed: int = 42,
) -> Heightmap:
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:rows, 0:cols]
    hills = (
        120.0
        + 45.0 * np.sin(x * 0.23) * np.cos(y * 0.19)
        + 30.0 * np.exp(-(((x - cols * 0.5) ** 2 + (y - rows * 0.5) ** 2) / 60.0))
        + rng.uniform(-8.0, 8.0, size=(rows, cols))
    )
    cfg = HeightmapConfig(
        origin_easting=origin_e,
        origin_northing=origin_n,
        cell_size=cell_size,
    )
    return Heightmap(hills.astype(np.float64), cfg)


def _mixed_classification(
    rows: int = 40,
    cols: int = 50,
    *,
    cell_size: float = 100.0,
    origin_e: float = 0.0,
    origin_n: float = 0.0,
    seed: int = 7,
) -> TerrainClassification:
    rng = np.random.default_rng(seed)
    lc_choices = np.array([int(lc) for lc in LandCover], dtype=np.int32)
    soil_choices = np.array([int(st) for st in SoilType], dtype=np.int32)
    lc = rng.choice(lc_choices, size=(rows, cols)).astype(np.int32)
    soil = rng.choice(soil_choices, size=(rows, cols)).astype(np.int32)
    cfg = ClassificationConfig(
        origin_easting=origin_e,
        origin_northing=origin_n,
        cell_size=cell_size,
    )
    return TerrainClassification(lc, soil, cfg)


# ---------------------------------------------------------------------------
# Heightmap bit-exact parity & mutation tests
# ---------------------------------------------------------------------------


class TestHeightmapBitExactParity:
    @pytest.mark.parametrize(
        ("origin_e", "origin_n", "cell_size"),
        [
            (0.0, 0.0, 100.0),
            (-1250.5, 4321.25, 30.0),
            (500.0, -300.0, 33.333333333333336),
            (0.0, 0.0, 200.0),
        ],
    )
    def test_enu_to_grid_and_elevation_bit_exact_including_tie_edges(
        self, origin_e: float, origin_n: float, cell_size: float
    ) -> None:
        hm = _rolling_heightmap(
            25, 30, cell_size=cell_size, origin_e=origin_e, origin_n=origin_n
        )
        rng = np.random.default_rng(101)

        # Include exact half-integer grid tie-to-even boundaries, corners, and OOB
        test_coords: list[tuple[float, float]] = [
            (origin_e - 500.0, origin_n - 500.0),
            (origin_e, origin_n),
            (origin_e + 0.5 * cell_size, origin_n + 0.5 * cell_size),
            (origin_e + 1.0 * cell_size, origin_n + 1.0 * cell_size),
            (origin_e + 2.0 * cell_size, origin_n + 3.0 * cell_size),
            (origin_e + 3.0 * cell_size, origin_n + 2.0 * cell_size),
            (origin_e + 29.5 * cell_size, origin_n + 24.5 * cell_size),
            (origin_e + 35.0 * cell_size, origin_n + 30.0 * cell_size),
        ]
        # Random interior and boundary points
        es = rng.uniform(origin_e - 200.0, origin_e + 32.0 * cell_size, size=400)
        ns = rng.uniform(origin_n - 200.0, origin_n + 27.0 * cell_size, size=400)
        test_coords.extend(zip(es.tolist(), ns.tolist()))

        for e, n in test_coords:
            pos = Position(e, n)
            assert hm.enu_to_grid(pos) == _ref_enu_to_grid(hm, pos)
            assert hm.elevation_at(pos) == _ref_elevation_at(hm, pos)

        # Also check numpy float64 scalars inside Position
        np_pos = Position(np.float64(origin_e + 2.0 * cell_size), np.float64(origin_n + 3.0 * cell_size))
        r, c = hm.enu_to_grid(np_pos)
        assert type(r) is int and type(c) is int
        assert (r, c) == _ref_enu_to_grid(hm, np_pos)

        # Batch parity (elevation_at_batch, in_bounds_batch, elevation_and_bounds_batch)
        e_arr = np.array([p[0] for p in test_coords], dtype=np.float64)
        n_arr = np.array([p[1] for p in test_coords], dtype=np.float64)
        ref_elev = _ref_elevation_at_batch(hm, e_arr, n_arr)
        actual_elev = hm.elevation_at_batch(e_arr, n_arr)
        fused_elev, fused_bounds = hm.elevation_and_bounds_batch(e_arr, n_arr)
        actual_bounds = hm.in_bounds_batch(e_arr, n_arr)

        np.testing.assert_array_equal(actual_elev, ref_elev)
        np.testing.assert_array_equal(fused_elev, ref_elev)
        np.testing.assert_array_equal(fused_bounds, actual_bounds)

    def test_non_contiguous_heightmap_bit_exact(self) -> None:
        base = _rolling_heightmap(40, 40, seed=99)._data
        for arr in (base.T, base[::2, ::2]):
            assert not arr.flags.c_contiguous
            hm = Heightmap(arr, HeightmapConfig(origin_easting=-50.0, origin_northing=75.0, cell_size=100.0))
            assert hm._flat_data is None
            rng = np.random.default_rng(55)
            es = rng.uniform(-100.0, 2100.0, size=100)
            ns = rng.uniform(0.0, 2200.0, size=100)
            for e, n in zip(es.tolist(), ns.tolist()):
                p = Position(e, n)
                assert hm.elevation_at(p) == _ref_elevation_at(hm, p)
                assert hm.enu_to_grid(p) == _ref_enu_to_grid(hm, p)
            np.testing.assert_array_equal(
                hm.elevation_at_batch(es, ns),
                _ref_elevation_at_batch(hm, es, ns),
            )

    def test_in_place_data_mutation_reflected_immediately(self) -> None:
        """Simulates nuclear crater in-place heightmap._data[r, c] writes."""
        hm = Heightmap(
            np.full((15, 15), 100.0, dtype=np.float64),
            HeightmapConfig(cell_size=100.0),
        )
        los = LOSEngine(hm)
        obs = Position(50.0, 750.0)
        tgt = Position(1450.0, 750.0)
        assert los.check_los(obs, tgt).visible is True

        # Mutate heightmap._data in place (exact nuclear.py pattern)
        hm._data[7, 7] = 250.0
        assert hm.elevation_at(Position(750.0, 750.0)) == 250.0
        batch = hm.elevation_at_batch(np.array([750.0]), np.array([750.0]))
        assert float(batch[0]) == 250.0

        los.clear_los_cache()
        blocked = los.check_los(obs, tgt)
        assert blocked.visible is False
        assert blocked.blocked_by == "terrain"

    def test_set_state_refreshes_cached_geometry_and_views(self) -> None:
        hm1 = _rolling_heightmap(10, 12, cell_size=50.0, origin_e=100.0, origin_n=-200.0, seed=1)
        hm2 = _rolling_heightmap(20, 15, cell_size=125.0, origin_e=-500.0, origin_n=300.0, seed=2)
        state2 = hm2.get_state()

        hm1.set_state(state2)
        assert hm1.shape == (20, 15)
        assert hm1.cell_size == 125.0
        assert hm1.extent == hm2.extent
        for pos in (Position(-437.5, 362.5), Position(500.0, 1200.0), Position(5000.0, -5000.0)):
            assert hm1.enu_to_grid(pos) == hm2.enu_to_grid(pos)
            assert hm1.elevation_at(pos) == hm2.elevation_at(pos)
            assert hm1.in_bounds(pos) == hm2.in_bounds(pos)


# ---------------------------------------------------------------------------
# LOSEngine cache_key and terrain-only ray march bit-exact parity
# ---------------------------------------------------------------------------


class TestLOSBitExactParity:
    def test_cache_key_exact_parity(self) -> None:
        cells = [((0, 0), (10, 20)), ((199, 199), (5, 7))]
        heights = [
            (1.8, 0.0),
            (np.float64(1.8), np.float64(0.0)),
            (1.8, 2.5),
            (2.0, 0.0),
            (0.0, 0.0),
            (1.805, 0.005),
            (1.815, 3.245),
            (10.0, 1.5),
        ]
        for obs_cell, tgt_cell in cells:
            for oh, th in heights:
                expected = (
                    obs_cell[0],
                    obs_cell[1],
                    tgt_cell[0],
                    tgt_cell[1],
                    int(round(oh * 100)),
                    int(round(th * 100)),
                )
                actual = LOSEngine.cache_key(obs_cell, tgt_cell, oh, th)
                assert actual == expected
                assert all(type(v) is int for v in actual)

    def test_terrain_only_vectorized_matches_scalar_bit_for_bit(self) -> None:
        hm = _rolling_heightmap(40, 50, cell_size=100.0, origin_e=-300.0, origin_n=150.0, seed=17)
        los = LOSEngine(hm)
        rng = np.random.default_rng(2025)

        # Cover short rays (<=48 steps), medium rays (>48 steps), boundary/OOB rays,
        # grazing top/right edge rays, and rays with both high and low elevation.
        pairs: list[tuple[Position, Position, float, float]] = [
            # Completely outside bounds
            (Position(-1000.0, -1000.0), Position(-500.0, -500.0), 1.8, 0.0),
            # Partially outside -> inside -> outside
            (Position(-500.0, 500.0), Position(5200.0, 4500.0), 50.0, 50.0),
            # Grazing exact top/right border (row_f == max_row_f, col_f == max_col_f)
            (Position(-250.0, 4100.0), Position(4650.0, 4100.0), 80.0, 80.0),
            (Position(4650.0, 200.0), Position(4650.0, 4100.0), 80.0, 80.0),
            # Very short ray (< 1m)
            (Position(500.0, 500.0), Position(500.4, 500.3), 1.8, 0.0),
        ]

        # Short rays (num_steps in [2, 48])
        for _ in range(150):
            oe = float(rng.uniform(-250.0, 4500.0))
            on = float(rng.uniform(200.0, 3900.0))
            te = oe + float(rng.uniform(-1500.0, 1500.0))
            tn = on + float(rng.uniform(-1500.0, 1500.0))
            oh = float(rng.choice([1.8, 5.0, 60.0]))
            th = float(rng.choice([0.0, 2.0, 40.0]))
            pairs.append((Position(oe, on), Position(te, tn), oh, th))

        # Long rays crossing most of the grid (num_steps in [50, 140])
        for _ in range(150):
            oe = float(rng.uniform(-400.0, 4800.0))
            on = float(rng.uniform(50.0, 4250.0))
            te = float(rng.uniform(-400.0, 4800.0))
            tn = float(rng.uniform(50.0, 4250.0))
            oh = float(rng.choice([1.8, 25.0, 120.0]))
            th = float(rng.choice([0.0, 15.0, 100.0]))
            pairs.append((Position(oe, on), Position(te, tn), oh, th))

        k_factor = 4.0 / 3.0
        r_earth = 6_371_000.0
        visible_count = 0
        blocked_count = 0
        for obs, tgt, oh, th in pairs:
            los.clear_los_cache()
            actual = los.check_los(obs, tgt, oh, th)

            dx = tgt.easting - obs.easting
            dy = tgt.northing - obs.northing
            total_dist = math.sqrt(dx * dx + dy * dy)
            if total_dist < 1.0:
                expected = LOSResult(True, None, None, None)
            else:
                obs_elev = hm.elevation_at(obs) + oh
                tgt_elev = hm.elevation_at(tgt) + th
                num_steps = max(2, int(total_dist / (hm.cell_size / 2.0)))
                expected = los._check_los_scalar(
                    obs, obs_elev, tgt_elev, dx, dy, total_dist,
                    num_steps, k_factor, r_earth,
                )
            _assert_los_bit_exact(actual, expected)
            if actual.visible:
                visible_count += 1
            else:
                blocked_count += 1
        assert visible_count > 0 and blocked_count > 0

    def test_very_long_ray_beyond_step_buffer_bit_exact(self) -> None:
        """Exercises num_steps > _STEPS_BUF_SIZE (4096) fallback cleanly."""
        hm = _rolling_heightmap(60, 60, cell_size=10.0, seed=31)
        los = LOSEngine(hm)
        obs = Position(5.0, 300.0)
        tgt = Position(25000.0, 300.0)  # num_steps = 4999 > 4096
        dx = tgt.easting - obs.easting
        dy = tgt.northing - obs.northing
        total_dist = math.sqrt(dx * dx + dy * dy)
        num_steps = max(2, int(total_dist / (hm.cell_size / 2.0)))
        assert num_steps > 4096

        obs_elev = hm.elevation_at(obs) + 200.0
        tgt_elev = hm.elevation_at(tgt) + 200.0
        actual = los._check_los_vectorized(
            obs, obs_elev, tgt_elev, dx, dy, total_dist, num_steps, 4.0 / 3.0, 6_371_000.0
        )
        expected = los._check_los_scalar(
            obs, obs_elev, tgt_elev, dx, dy, total_dist, num_steps, 4.0 / 3.0, 6_371_000.0
        )
        _assert_los_bit_exact(actual, expected)


# ---------------------------------------------------------------------------
# Classified vegetation-height LOS vectorization & cache invalidation tests
# ---------------------------------------------------------------------------


class TestVegetationVectorizedLOSAndCacheInvalidation:
    def test_vegetation_height_grid_lazy_readonly_and_invalidation(self) -> None:
        tc = _mixed_classification(10, 12, seed=11)
        # Lazily created — not built during __init__
        assert tc._veg_cache is None

        g1 = tc.vegetation_height_grid()
        assert g1.shape == (10, 12)
        assert g1.dtype == np.float64
        assert g1.flags.writeable is False
        assert tc.vegetation_height_grid() is g1

        # Verify every cell matches properties_at
        for r in range(10):
            for c in range(12):
                pos = tc.grid_to_enu(r, c)
                assert g1[r, c] == tc.properties_at(pos).vegetation_height

        # 1. set_land_cover invalidates cache
        tc.set_land_cover(3, 4, LandCover.FOREST_CONIFEROUS)
        g2 = tc.vegetation_height_grid()
        assert g2 is not g1
        assert g2[3, 4] == DEFAULT_PROPERTIES[LandCover.FOREST_CONIFEROUS].vegetation_height

        # 2. set_soil invalidates cache (including invalid soil code -> 0.0)
        tc.set_soil(3, 4, 999)
        g3 = tc.vegetation_height_grid()
        assert g3 is not g2
        assert g3[3, 4] == 0.0

        # 3. Direct mutation + invalidate_caches refreshes cache
        tc._soil[3, 4] = int(SoilType.LOAM)
        tc.invalidate_caches()
        g4 = tc.vegetation_height_grid()
        assert g4[3, 4] == DEFAULT_PROPERTIES[LandCover.FOREST_CONIFEROUS].vegetation_height

        # 4. set_state invalidates cache and refreshes grid geometry
        other = _mixed_classification(6, 8, cell_size=250.0, origin_e=100.0, origin_n=200.0, seed=22)
        tc.set_state(other.get_state())
        assert tc._veg_cache is None
        g5 = tc.vegetation_height_grid()
        assert g5.shape == (6, 8)
        np.testing.assert_array_equal(g5, other.vegetation_height_grid())

        # 5. Mutating a custom properties_table invalidates cache automatically
        custom_props = dict(DEFAULT_PROPERTIES)
        tc_custom = TerrainClassification(
            np.full((4, 4), LandCover.OPEN, dtype=np.int32),
            np.full((4, 4), SoilType.LOAM, dtype=np.int32),
            ClassificationConfig(cell_size=100.0),
            properties_table=custom_props,
        )
        g_before = tc_custom.vegetation_height_grid()
        assert g_before[0, 0] == 0.0
        custom_props[LandCover.OPEN] = TerrainProperties(
            LandCover.OPEN, SoilType.LOAM, 1.0, 0.0, 0.0, 12.5, 0.1
        )
        g_after = tc_custom.vegetation_height_grid()
        assert g_after is not g_before
        assert g_after[0, 0] == 12.5

    def test_vegetation_los_matches_scalar_across_densities_and_geometries(self) -> None:
        hm = _rolling_heightmap(35, 45, cell_size=100.0, origin_e=0.0, origin_n=0.0, seed=19)
        cls_same = _mixed_classification(35, 45, cell_size=100.0, origin_e=0.0, origin_n=0.0, seed=23)
        cls_diff = _mixed_classification(25, 30, cell_size=150.0, origin_e=-200.0, origin_n=100.0, seed=29)

        rng = np.random.default_rng(777)
        rays: list[tuple[Position, Position, float, float]] = [
            # Exact half-cell tie-to-even boundaries along x and y
            (Position(100.0, 100.0), Position(3200.0, 100.0), 1.8, 0.0),
            (Position(200.0, 200.0), Position(200.0, 3100.0), 5.0, 2.0),
            # Partially out of heightmap bounds
            (Position(-300.0, 500.0), Position(4700.0, 2500.0), 25.0, 15.0),
            # Grazing top/right border
            (Position(50.0, 3450.0), Position(4450.0, 3450.0), 40.0, 40.0),
        ]
        for _ in range(120):
            oe = float(rng.uniform(-150.0, 4550.0))
            on = float(rng.uniform(-150.0, 3550.0))
            te = float(rng.uniform(-150.0, 4550.0))
            tn = float(rng.uniform(-150.0, 3550.0))
            oh = float(rng.choice([1.8, 12.0, 60.0]))
            th = float(rng.choice([0.0, 5.0, 50.0]))
            rays.append((Position(oe, on), Position(te, tn), oh, th))

        blocked_reasons: set[str | None] = set()
        for cls in (cls_same, cls_diff):
            los = LOSEngine(hm, classification=cls)
            for density in (0.0, 0.4, 1.0):
                los.set_vegetation_density(density)
                for obs, tgt, oh, th in rays:
                    los.clear_los_cache()
                    actual = los.check_los(obs, tgt, oh, th)

                    dx = tgt.easting - obs.easting
                    dy = tgt.northing - obs.northing
                    total_dist = math.sqrt(dx * dx + dy * dy)
                    if total_dist < 1.0:
                        expected = LOSResult(True, None, None, None)
                    else:
                        obs_elev = hm.elevation_at(obs) + oh
                        tgt_elev = hm.elevation_at(tgt) + th
                        num_steps = max(2, int(total_dist / (hm.cell_size / 2.0)))
                        expected = los._check_los_scalar(
                            obs, obs_elev, tgt_elev, dx, dy, total_dist,
                            num_steps, 4.0 / 3.0, 6_371_000.0,
                        )
                    _assert_los_bit_exact(actual, expected)
                    blocked_reasons.add(actual.blocked_by)
        assert {"vegetation", "terrain", None}.issubset(blocked_reasons)

    def test_vegetation_density_zero_control_and_blocking_attribution(self) -> None:
        hm = Heightmap(np.zeros((20, 20), dtype=np.float64), HeightmapConfig(cell_size=100.0))
        lc = np.full((20, 20), LandCover.OPEN, dtype=np.int32)
        lc[:, 10] = LandCover.FOREST_CONIFEROUS  # 20m vegetation wall at col 10
        soil = np.full((20, 20), SoilType.LOAM, dtype=np.int32)
        cls = TerrainClassification(lc, soil, ClassificationConfig(cell_size=100.0))
        los = LOSEngine(hm, classification=cls)

        obs = Position(250.0, 1050.0)
        tgt = Position(1750.0, 1050.0)

        # Active vegetation (density=1.0) blocks LOS and attributes to "vegetation"
        los.set_vegetation_density(1.0)
        blocked = los.check_los(obs, tgt, observer_height=2.0, target_height=2.0)
        assert blocked.visible is False
        assert blocked.blocked_by == "vegetation"

        # Negative/disabled control (density=0.0): same forest no longer blocks
        los.set_vegetation_density(0.0)
        los.clear_los_cache()
        unblocked = los.check_los(obs, tgt, observer_height=2.0, target_height=2.0)
        assert unblocked.visible is True

    def test_invalid_codes_duck_typed_classification_and_buildings_fallback(self) -> None:
        hm = Heightmap(np.zeros((20, 20), dtype=np.float64), HeightmapConfig(cell_size=100.0))
        lc = np.full((20, 20), LandCover.OPEN, dtype=np.int32)
        lc[:, 10] = 999  # invalid LandCover code -> treated as 0.0 veg height
        soil = np.full((20, 20), SoilType.LOAM, dtype=np.int32)
        soil[:, 12] = -5  # invalid SoilType code -> treated as 0.0 veg height
        cls = TerrainClassification(lc, soil, ClassificationConfig(cell_size=100.0))

        los_invalid = LOSEngine(hm, classification=cls)
        obs = Position(250.0, 1050.0)
        tgt = Position(1750.0, 1050.0)
        actual = los_invalid.check_los(obs, tgt, observer_height=2.0, target_height=2.0)
        dx = tgt.easting - obs.easting
        dy = tgt.northing - obs.northing
        dist = math.sqrt(dx * dx + dy * dy)
        expected = los_invalid._check_los_scalar(
            obs, 2.0, 2.0, dx, dy, dist, max(2, int(dist / 50.0)), 4.0 / 3.0, 6_371_000.0
        )
        _assert_los_bit_exact(actual, expected)

        # Custom properties table missing a present LandCover code falls back to scalar
        partial_props = {LandCover.OPEN: DEFAULT_PROPERTIES[LandCover.OPEN]}
        lc_partial = np.full((10, 10), LandCover.OPEN, dtype=np.int32)
        lc_partial[9, 9] = LandCover.FOREST_DECIDUOUS  # away from ray
        cls_partial = TerrainClassification(
            lc_partial,
            np.full((10, 10), SoilType.LOAM, dtype=np.int32),
            ClassificationConfig(cell_size=100.0),
            properties_table=partial_props,
        )
        los_partial = LOSEngine(hm, classification=cls_partial)
        assert los_partial.check_los(Position(50.0, 50.0), Position(550.0, 50.0)).visible is True

        # Duck-typed classification mock falls back to scalar without error
        mock_cls = SimpleNamespace(
            properties_at=lambda _pos: SimpleNamespace(vegetation_height=25.0)
        )
        los_mock = LOSEngine(hm, classification=mock_cls)  # type: ignore[arg-type]
        res_mock = los_mock.check_los(obs, tgt, observer_height=2.0, target_height=2.0)
        assert res_mock.visible is False
        assert res_mock.blocked_by == "vegetation"

        # Road-only InfrastructureManager has no buildings -> vectorized vegetation still exact
        roads_only = InfrastructureManager(
            roads=[Road(road_id="r1", road_type=RoadType.PAVED, points=[(0, 500), (2000, 500)])]
        )
        lc_forest = np.full((20, 20), LandCover.OPEN, dtype=np.int32)
        lc_forest[:, 10] = LandCover.FOREST_CONIFEROUS
        cls_forest = TerrainClassification(
            lc_forest,
            np.full((20, 20), SoilType.LOAM, dtype=np.int32),
            ClassificationConfig(cell_size=100.0),
        )
        los_roads = LOSEngine(hm, infrastructure=roads_only, classification=cls_forest)
        res_roads = los_roads.check_los(obs, tgt, observer_height=2.0, target_height=2.0)
        assert res_roads.visible is False
        assert res_roads.blocked_by == "vegetation"

        # Building taller than vegetation -> falls back to scalar and reports "building"
        bldg = Building(
            building_id="b1",
            footprint=[(950, 950), (1150, 950), (1150, 1150), (950, 1150)],
            height=40.0,
        )
        infra_bldg = InfrastructureManager(buildings=[bldg])
        los_bldg = LOSEngine(hm, infrastructure=infra_bldg, classification=cls_forest)
        res_bldg = los_bldg.check_los(obs, tgt, observer_height=2.0, target_height=2.0)
        assert res_bldg.visible is False
        assert res_bldg.blocked_by == "building"

    def test_concurrent_thread_safety_shared_los_and_classification(self) -> None:
        hm = _rolling_heightmap(40, 40, cell_size=100.0, seed=41)
        cls = _mixed_classification(40, 40, cell_size=100.0, seed=43)
        los = LOSEngine(hm, classification=cls)

        rng = np.random.default_rng(88)
        queries = [
            (
                Position(float(rng.uniform(50.0, 3950.0)), float(rng.uniform(50.0, 3950.0))),
                Position(float(rng.uniform(50.0, 3950.0)), float(rng.uniform(50.0, 3950.0))),
            )
            for _ in range(120)
        ]

        # Serial baseline
        expected = [los.check_los(o, t) for o, t in queries]

        # Concurrent queries on fresh cache + fresh lazy vegetation cache
        los.clear_los_cache()
        cls.invalidate_caches()

        def _worker(chunk: list[tuple[Position, Position]]) -> list[LOSResult]:
            return [los.check_los(o, t) for o, t in chunk]

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_worker, queries[i::4]) for i in range(4)]
            interleaved = [f.result() for f in futs]

        matched = 0
        for offset, results in enumerate(interleaved):
            for idx, res in enumerate(results):
                _assert_los_bit_exact(res, expected[offset + idx * 4])
                matched += 1
        assert matched == len(queries)

    def test_deepcopy_and_pickle_roundtrip_with_live_caches(self) -> None:
        hm = _rolling_heightmap(20, 20, cell_size=100.0, seed=51)
        cls = _mixed_classification(20, 20, cell_size=100.0, seed=53)
        los = LOSEngine(hm, classification=cls)

        obs = Position(250.0, 350.0)
        tgt = Position(1650.0, 1550.0)
        baseline = los.check_los(obs, tgt)
        # Ensure lazy vegetation cache is populated before deepcopy/pickle
        assert cls._veg_cache is not None

        # Deepcopy bound method (exact DetectionEngine._los_checker staging pattern)
        cloned_checker = copy.deepcopy(los.check_los)
        _assert_los_bit_exact(cloned_checker(obs, tgt), baseline)

        # Deepcopy Heightmap & TerrainClassification and verify mutation isolation
        cls.set_land_cover(10, 10, LandCover.FOREST_CONIFEROUS)
        assert cls.vegetation_height_grid()[10, 10] == 20.0
        hm_copy = copy.deepcopy(hm)
        cls_copy = copy.deepcopy(cls)
        hm_copy._data[10, 10] += 500.0
        cls_copy.set_land_cover(10, 10, LandCover.WATER)
        assert hm.elevation_at_grid(10, 10) != hm_copy.elevation_at_grid(10, 10)
        assert cls.vegetation_height_grid()[10, 10] == 20.0
        assert cls_copy.vegetation_height_grid()[10, 10] == 0.0
        assert cls.land_cover_at(cls.grid_to_enu(10, 10)) == LandCover.FOREST_CONIFEROUS
        assert cls_copy.land_cover_at(cls_copy.grid_to_enu(10, 10)) == LandCover.WATER

        # Pickle round-trip for Heightmap, TerrainClassification, and LOSEngine
        hm_unpickled = pickle.loads(pickle.dumps(hm))
        cls_unpickled = pickle.loads(pickle.dumps(cls))
        los_unpickled = pickle.loads(pickle.dumps(los))
        assert hm_unpickled.elevation_at(obs) == hm.elevation_at(obs)
        np.testing.assert_array_equal(
            cls_unpickled.vegetation_height_grid(), cls.vegetation_height_grid()
        )
        los_unpickled.clear_los_cache()
        _assert_los_bit_exact(los_unpickled.check_los(obs, tgt), baseline)
