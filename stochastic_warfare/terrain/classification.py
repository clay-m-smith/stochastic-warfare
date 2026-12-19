"""Land-cover and soil classification layers.

Same grid convention as :mod:`heightmap` — ``grid[0, 0]`` is the south-west
corner.  Each cell carries a land-cover enum and a soil-type enum; a default
properties table maps land-cover codes to military-relevant terrain properties
(trafficability, concealment, cover, etc.).
"""

from __future__ import annotations

import copy
import enum
from typing import Any, NamedTuple

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.core.types import Meters, Position


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class LandCover(enum.IntEnum):
    """Land-cover classification codes."""

    OPEN = 0
    GRASSLAND = 1
    SHRUBLAND = 2
    FOREST_DECIDUOUS = 3
    FOREST_CONIFEROUS = 4
    FOREST_MIXED = 5
    URBAN_DENSE = 6
    URBAN_SUBURBAN = 7
    URBAN_RURAL = 8
    WATER = 9
    WETLAND = 10
    DESERT_SAND = 11
    DESERT_ROCK = 12
    SNOW_ICE = 13
    CULTIVATED = 14


class SoilType(enum.IntEnum):
    """Soil classification codes."""

    SAND = 0
    CLAY = 1
    LOAM = 2
    ROCK = 3
    GRAVEL = 4
    PEAT = 5
    MUD = 6


# ---------------------------------------------------------------------------
# Terrain properties
# ---------------------------------------------------------------------------


class TerrainProperties(NamedTuple):
    """Military-relevant properties for a land-cover / soil combination."""

    land_cover: LandCover
    soil_type: SoilType
    base_trafficability: float  # 0.0–1.0
    concealment: float  # 0.0–1.0
    cover: float  # 0.0–1.0
    vegetation_height: Meters  # metres
    combustibility: float  # 0.0–1.0


# Default properties keyed by LandCover (assuming LOAM soil where applicable)
DEFAULT_PROPERTIES: dict[LandCover, TerrainProperties] = {
    LandCover.OPEN: TerrainProperties(LandCover.OPEN, SoilType.LOAM, 1.0, 0.0, 0.0, 0.0, 0.1),
    LandCover.GRASSLAND: TerrainProperties(LandCover.GRASSLAND, SoilType.LOAM, 0.9, 0.2, 0.0, 0.5, 0.4),
    LandCover.SHRUBLAND: TerrainProperties(LandCover.SHRUBLAND, SoilType.LOAM, 0.7, 0.4, 0.1, 1.5, 0.5),
    LandCover.FOREST_DECIDUOUS: TerrainProperties(LandCover.FOREST_DECIDUOUS, SoilType.LOAM, 0.3, 0.9, 0.5, 15.0, 0.6),
    LandCover.FOREST_CONIFEROUS: TerrainProperties(LandCover.FOREST_CONIFEROUS, SoilType.LOAM, 0.3, 0.9, 0.5, 20.0, 0.7),
    LandCover.FOREST_MIXED: TerrainProperties(LandCover.FOREST_MIXED, SoilType.LOAM, 0.3, 0.9, 0.5, 18.0, 0.65),
    LandCover.URBAN_DENSE: TerrainProperties(LandCover.URBAN_DENSE, SoilType.ROCK, 0.4, 0.7, 0.8, 20.0, 0.2),
    LandCover.URBAN_SUBURBAN: TerrainProperties(LandCover.URBAN_SUBURBAN, SoilType.LOAM, 0.6, 0.5, 0.5, 10.0, 0.3),
    LandCover.URBAN_RURAL: TerrainProperties(LandCover.URBAN_RURAL, SoilType.LOAM, 0.7, 0.3, 0.3, 6.0, 0.3),
    LandCover.WATER: TerrainProperties(LandCover.WATER, SoilType.MUD, 0.0, 0.0, 0.0, 0.0, 0.0),
    LandCover.WETLAND: TerrainProperties(LandCover.WETLAND, SoilType.PEAT, 0.2, 0.4, 0.1, 1.0, 0.1),
    LandCover.DESERT_SAND: TerrainProperties(LandCover.DESERT_SAND, SoilType.SAND, 0.6, 0.0, 0.0, 0.0, 0.0),
    LandCover.DESERT_ROCK: TerrainProperties(LandCover.DESERT_ROCK, SoilType.ROCK, 0.8, 0.1, 0.2, 0.0, 0.0),
    LandCover.SNOW_ICE: TerrainProperties(LandCover.SNOW_ICE, SoilType.ROCK, 0.5, 0.0, 0.0, 0.0, 0.0),
    LandCover.CULTIVATED: TerrainProperties(LandCover.CULTIVATED, SoilType.LOAM, 0.7, 0.3, 0.0, 1.0, 0.5),
}


_MAX_LAND_COVER_CODE: int = max(int(lc) for lc in LandCover)
_MAX_SOIL_TYPE_CODE: int = max(int(st) for st in SoilType)
_VALID_LAND_COVER_MASK: np.ndarray = np.zeros(_MAX_LAND_COVER_CODE + 1, dtype=bool)
for _lc_member in LandCover:
    _VALID_LAND_COVER_MASK[int(_lc_member)] = True
_VALID_LAND_COVER_MASK.setflags(write=False)

_VALID_SOIL_TYPE_MASK: np.ndarray = np.zeros(_MAX_SOIL_TYPE_CODE + 1, dtype=bool)
for _st_member in SoilType:
    _VALID_SOIL_TYPE_MASK[int(_st_member)] = True
_VALID_SOIL_TYPE_MASK.setflags(write=False)


class _VegetationHeightCache(NamedTuple):
    """Atomic immutable snapshot of the lazily cached vegetation-height raster."""

    grid: np.ndarray | None
    flat: np.ndarray | None
    mv: memoryview | None
    source_lc: np.ndarray
    source_soil: np.ndarray
    source_props: dict[LandCover, TerrainProperties]
    props_sig: tuple[tuple[int, float], ...]
    has_missing_props: bool


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class ClassificationConfig(BaseModel):
    """Grid geometry for classification layers."""

    origin_easting: float = 0.0
    origin_northing: float = 0.0
    cell_size: float  # meters per cell


# ---------------------------------------------------------------------------
# TerrainClassification
# ---------------------------------------------------------------------------


class TerrainClassification:
    """Raster land-cover and soil layers with property lookup.

    Parameters
    ----------
    land_cover:
        2-D integer array of :class:`LandCover` codes.
    soil:
        2-D integer array of :class:`SoilType` codes (same shape).
    config:
        Grid geometry metadata.
    properties_table:
        Optional override for the default properties mapping.
    """

    def __init__(
        self,
        land_cover: np.ndarray,
        soil: np.ndarray,
        config: ClassificationConfig,
        properties_table: dict[LandCover, TerrainProperties] | None = None,
    ) -> None:
        if land_cover.shape != soil.shape:
            raise ValueError("land_cover and soil arrays must have the same shape")
        self._land_cover = land_cover.astype(np.int32, copy=False)
        self._soil = soil.astype(np.int32, copy=False)
        self._config = config
        self._properties = properties_table if properties_table is not None else DEFAULT_PROPERTIES
        self._refresh_caches()

    def _refresh_caches(self) -> None:
        """Refresh cached scalar geometry and invalidate derived raster caches."""
        nrows, ncols = self._land_cover.shape
        self._nrows: int = int(nrows)
        self._ncols: int = int(ncols)
        self._max_row: int = self._nrows - 1
        self._max_col: int = self._ncols - 1
        self._origin_e: float = float(self._config.origin_easting)
        self._origin_n: float = float(self._config.origin_northing)
        self._cell_size: float = float(self._config.cell_size)
        self._veg_cache: _VegetationHeightCache | None = None

    def invalidate_caches(self) -> None:
        """Invalidate lazily cached derived grids (e.g. after direct array mutation)."""
        self._veg_cache = None

    def set_land_cover(self, row: int, col: int, land_cover: LandCover | int) -> None:
        """Update a single cell's land-cover code and invalidate derived caches."""
        self._land_cover[row, col] = int(land_cover)
        self._veg_cache = None

    def set_soil(self, row: int, col: int, soil_type: SoilType | int) -> None:
        """Update a single cell's soil-type code and invalidate derived caches."""
        self._soil[row, col] = int(soil_type)
        self._veg_cache = None

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def land_cover_at(self, pos: Position) -> LandCover:
        """Land-cover code at an ENU position."""
        row, col = self._enu_to_grid(pos)
        return LandCover(int(self._land_cover.item(row, col)))

    def soil_at(self, pos: Position) -> SoilType:
        """Soil-type code at an ENU position."""
        row, col = self._enu_to_grid(pos)
        return SoilType(int(self._soil.item(row, col)))

    def properties_at(self, pos: Position) -> TerrainProperties:
        """Full terrain properties at an ENU position."""
        row, col = self._enu_to_grid(pos)
        lc = LandCover(int(self._land_cover.item(row, col)))
        soil = SoilType(int(self._soil.item(row, col)))
        base = self._properties[lc]
        # Return with actual soil from grid (base may assume LOAM)
        return TerrainProperties(
            land_cover=lc,
            soil_type=soil,
            base_trafficability=base.base_trafficability,
            concealment=base.concealment,
            cover=base.cover,
            vegetation_height=base.vegetation_height,
            combustibility=base.combustibility,
        )

    def trafficability_at(self, pos: Position) -> float:
        """Base dry-weather trafficability (0–1) at an ENU position."""
        lc = self.land_cover_at(pos)
        return self._properties[lc].base_trafficability

    def vegetation_height_grid(self) -> np.ndarray:
        """Lazily cached 2-D float64 array of cell vegetation heights (meters).

        Cells whose land-cover or soil code is outside valid enum domains map
        to ``0.0`` (matching :meth:`LOSEngine._check_los_scalar`'s handling of
        invalid classification codes).  The returned array is read-only and is
        invalidated automatically on :meth:`set_state`, :meth:`set_land_cover`,
        :meth:`set_soil`, :meth:`invalidate_caches`, or if the underlying
        arrays/properties table change.
        """
        cache = self._get_or_build_veg_cache(allow_missing_props=False)
        assert cache.grid is not None
        return cache.grid

    def _get_veg_cache_for_los(self) -> _VegetationHeightCache | None:
        """Return cached vegetation-height views for vectorized LOS, or None."""
        if self._nrows == 0 or self._ncols == 0:
            return None
        cache = self._get_or_build_veg_cache(allow_missing_props=True)
        if cache.has_missing_props or cache.grid is None:
            return None
        return cache

    def _props_veg_signature(self) -> tuple[tuple[int, float], ...]:
        return tuple(
            sorted((int(k), float(v.vegetation_height)) for k, v in self._properties.items())
        )

    def _get_or_build_veg_cache(self, *, allow_missing_props: bool) -> _VegetationHeightCache:
        cache = self._veg_cache
        lc_arr = self._land_cover
        soil_arr = self._soil
        props = self._properties

        if (
            cache is not None
            and cache.source_lc is lc_arr
            and cache.source_soil is soil_arr
            and (
                (props is DEFAULT_PROPERTIES and cache.source_props is DEFAULT_PROPERTIES)
                or (
                    cache.source_props is props
                    and cache.props_sig == self._props_veg_signature()
                )
            )
            and (allow_missing_props or not cache.has_missing_props)
        ):
            return cache

        props_sig = self._props_veg_signature()
        lut = np.zeros(_MAX_LAND_COVER_CODE + 1, dtype=np.float64)
        has_prop = np.zeros(_MAX_LAND_COVER_CODE + 1, dtype=bool)
        for code, veg_h in props_sig:
            if 0 <= code <= _MAX_LAND_COVER_CODE:
                lut[code] = veg_h
                has_prop[code] = True

        in_lc_range = (lc_arr >= 0) & (lc_arr <= _MAX_LAND_COVER_CODE)
        safe_lc_idx = np.where(in_lc_range, lc_arr, 0)
        valid_lc = in_lc_range & _VALID_LAND_COVER_MASK[safe_lc_idx]

        in_soil_range = (soil_arr >= 0) & (soil_arr <= _MAX_SOIL_TYPE_CODE)
        safe_soil_idx = np.where(in_soil_range, soil_arr, 0)
        valid_soil = in_soil_range & _VALID_SOIL_TYPE_MASK[safe_soil_idx]

        valid_both = valid_lc & valid_soil

        if not has_prop.all():
            missing = valid_both & ~has_prop[safe_lc_idx]
            if bool(missing.any()):
                if allow_missing_props:
                    built = _VegetationHeightCache(
                        grid=None,
                        flat=None,
                        mv=None,
                        source_lc=lc_arr,
                        source_soil=soil_arr,
                        source_props=props,
                        props_sig=props_sig,
                        has_missing_props=True,
                    )
                    self._veg_cache = built
                    return built
                missing_code = int(lc_arr[missing].flat[0])
                raise KeyError(LandCover(missing_code))

        if bool(valid_both.all()):
            veg_grid = np.ascontiguousarray(lut[lc_arr], dtype=np.float64)
        else:
            veg_grid = np.ascontiguousarray(
                np.where(valid_both, lut[safe_lc_idx], 0.0),
                dtype=np.float64,
            )
        veg_grid.setflags(write=False)
        veg_flat = veg_grid.ravel()
        veg_flat.setflags(write=False)
        veg_mv = memoryview(veg_grid)

        built = _VegetationHeightCache(
            grid=veg_grid,
            flat=veg_flat,
            mv=veg_mv,
            source_lc=lc_arr,
            source_soil=soil_arr,
            source_props=props,
            props_sig=props_sig,
            has_missing_props=False,
        )
        self._veg_cache = built
        return built

    @property
    def shape(self) -> tuple[int, int]:
        return (self._nrows, self._ncols)

    @property
    def cell_size(self) -> Meters:
        return self._cell_size

    # ------------------------------------------------------------------
    # Grid helpers
    # ------------------------------------------------------------------

    def grid_to_enu(self, row: int, col: int) -> Position:
        """Convert integer grid indices to an ENU position (cell centre)."""
        cs = self._cell_size
        easting = self._origin_e + (col + 0.5) * cs
        northing = self._origin_n + (row + 0.5) * cs
        return Position(easting, northing, 0.0)

    def enu_to_grid(self, pos: Position) -> tuple[int, int]:
        """Convert an ENU position to the nearest grid cell (row, col)."""
        return self._enu_to_grid(pos)

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def get_state(self) -> dict:
        return {
            "land_cover": self._land_cover.tolist(),
            "soil": self._soil.tolist(),
            "config": self._config.model_dump(),
        }

    def set_state(self, state: dict) -> None:
        self._land_cover = np.array(state["land_cover"], dtype=np.int32)
        self._soil = np.array(state["soil"], dtype=np.int32)
        self._config = ClassificationConfig.model_validate(state["config"])
        self._refresh_caches()

    def __getstate__(self) -> dict[str, Any]:
        return {
            "_land_cover": self._land_cover,
            "_soil": self._soil,
            "_config": self._config,
            "_properties": self._properties,
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._land_cover = state["_land_cover"]
        self._soil = state["_soil"]
        self._config = state["_config"]
        self._properties = state["_properties"]
        self._refresh_caches()

    def __deepcopy__(self, memo: dict[int, Any]) -> TerrainClassification:
        clone = self.__class__.__new__(self.__class__)
        memo[id(self)] = clone
        clone._land_cover = copy.deepcopy(self._land_cover, memo)
        clone._soil = copy.deepcopy(self._soil, memo)
        clone._config = copy.deepcopy(self._config, memo)
        clone._properties = (
            DEFAULT_PROPERTIES
            if self._properties is DEFAULT_PROPERTIES
            else copy.deepcopy(self._properties, memo)
        )
        clone._refresh_caches()
        return clone

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _enu_to_grid(self, pos: Position) -> tuple[int, int]:
        """Nearest grid cell for an ENU position, clamped to bounds."""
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
