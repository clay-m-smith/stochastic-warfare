"""Civilian population density and disposition layers.

Population density is stored as a raster grid (people per square kilometre).
Regional disposition (friendly / neutral / hostile) is modelled as polygonal
regions that can shift over time in response to events.

Phase 119 / REM-032 establishes :class:`PopulationManager` as the authoritative
production population-density and disposition query boundary loaded from strict
typed :class:`PopulationScenarioConfig` declarations.
"""

from __future__ import annotations

import enum
import hashlib
import json
import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from shapely.geometry import Point, Polygon

from stochastic_warfare.core.types import Position


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Disposition(enum.IntEnum):
    """Civilian population disposition toward the counterinsurgent/player force."""

    FRIENDLY = 0
    NEUTRAL = 1
    HOSTILE = 2


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _require_trimmed_str(value: Any, *, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _require_finite_float(
    value: Any,
    *,
    field_name: str,
    minimum: float | None = None,
    min_exclusive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be a finite number")
    if minimum is not None:
        if min_exclusive and parsed <= minimum:
            raise ValueError(f"{field_name} must be strictly greater than {minimum:g}")
        if not min_exclusive and parsed < minimum:
            raise ValueError(f"{field_name} must be at least {minimum:g}")
    return parsed


def _parse_point_2d(value: Any, *, field_name: str) -> tuple[float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{field_name} must be a 2-element [easting, northing] coordinate")
    return (
        _require_finite_float(value[0], field_name=f"{field_name}[0]"),
        _require_finite_float(value[1], field_name=f"{field_name}[1]"),
    )


# ---------------------------------------------------------------------------
# Data models & strict scenario schemas
# ---------------------------------------------------------------------------


class PopulationRegion(BaseModel):
    """A named region with a population disposition."""

    region_id: str
    name: str
    disposition: Disposition
    boundary: list[tuple[float, float]]  # polygon vertices (easting, northing)
    sympathetic_side: str | None = None

    @field_validator("region_id", mode="before")
    @classmethod
    def _valid_region_id(cls, value: Any) -> str:
        return _require_trimmed_str(value, field_name="region_id")

    @field_validator("sympathetic_side", mode="before")
    @classmethod
    def _valid_sympathetic_side(cls, value: Any) -> str | None:
        if value is None:
            return None
        return _require_trimmed_str(value, field_name="sympathetic_side")


class PopulationConfig(BaseModel):
    """Grid geometry for the population density raster."""

    origin_easting: float = 0.0
    origin_northing: float = 0.0
    cell_size: float

    @field_validator("origin_easting", "origin_northing", mode="before")
    @classmethod
    def _valid_origin(cls, value: Any, info: Any) -> float:
        return _require_finite_float(value, field_name=str(info.field_name))

    @field_validator("cell_size", mode="before")
    @classmethod
    def _valid_cell_size(cls, value: Any) -> float:
        return _require_finite_float(
            value,
            field_name="cell_size",
            minimum=0.0,
            min_exclusive=True,
        )


class PopulationZoneConfig(BaseModel):
    """One strictly validated authored population zone in ENU meters."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    zone_id: str
    name: str = ""
    center: tuple[float, float] | None = None
    radius_m: float | None = None
    boundary: tuple[tuple[float, float], ...] | None = None
    density_per_km2: float
    disposition: Literal["FRIENDLY", "NEUTRAL", "HOSTILE"] = "NEUTRAL"
    sympathetic_side: str | None = None

    @field_validator("zone_id", mode="before")
    @classmethod
    def _valid_zone_id(cls, value: Any) -> str:
        return _require_trimmed_str(value, field_name="zone_id")

    @field_validator("name", mode="before")
    @classmethod
    def _valid_name(cls, value: Any) -> str:
        if type(value) is not str:
            raise ValueError("population zone name must be a string")
        return value

    @field_validator("center", mode="before")
    @classmethod
    def _valid_center(cls, value: Any) -> tuple[float, float] | None:
        if value is None:
            return None
        return _parse_point_2d(value, field_name="center")

    @field_validator("radius_m", mode="before")
    @classmethod
    def _valid_radius(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _require_finite_float(
            value,
            field_name="radius_m",
            minimum=0.0,
            min_exclusive=True,
        )

    @field_validator("boundary", mode="before")
    @classmethod
    def _valid_boundary(cls, value: Any) -> tuple[tuple[float, float], ...] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)) or len(value) < 3:
            raise ValueError("population zone boundary must have at least 3 vertices")
        return tuple(
            _parse_point_2d(vertex, field_name=f"boundary[{idx}]")
            for idx, vertex in enumerate(value)
        )

    @field_validator("density_per_km2", mode="before")
    @classmethod
    def _valid_density(cls, value: Any) -> float:
        return _require_finite_float(
            value,
            field_name="density_per_km2",
            minimum=0.0,
        )

    @field_validator("sympathetic_side", mode="before")
    @classmethod
    def _valid_sympathetic_side(cls, value: Any) -> str | None:
        if value is None:
            return None
        return _require_trimmed_str(value, field_name="sympathetic_side")

    @model_validator(mode="after")
    def _validate_geometry(self) -> PopulationZoneConfig:
        has_circle = self.center is not None or self.radius_m is not None
        has_polygon = self.boundary is not None
        if has_circle == has_polygon:
            raise ValueError(
                f"population zone {self.zone_id!r} must specify either "
                "(center and radius_m) or boundary, not both or neither",
            )
        if has_circle and (self.center is None or self.radius_m is None):
            raise ValueError(
                f"population zone {self.zone_id!r} requires both center and radius_m",
            )
        if has_polygon:
            assert self.boundary is not None
            poly = Polygon(self.boundary)
            if not poly.is_valid or poly.area <= 0.0:
                raise ValueError(
                    f"population zone {self.zone_id!r} boundary must be a valid "
                    "polygon with positive area",
                )
        return self


class PopulationScenarioConfig(BaseModel):
    """Strict scenario-level population density and regional disposition config."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    cell_size_m: float | None = None
    base_density_per_km2: float = 0.0
    zones: tuple[PopulationZoneConfig, ...] = Field(default_factory=tuple)

    @field_validator("cell_size_m", mode="before")
    @classmethod
    def _valid_cell_size(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _require_finite_float(
            value,
            field_name="cell_size_m",
            minimum=0.0,
            min_exclusive=True,
        )

    @field_validator("base_density_per_km2", mode="before")
    @classmethod
    def _valid_base_density(cls, value: Any) -> float:
        return _require_finite_float(
            value,
            field_name="base_density_per_km2",
            minimum=0.0,
        )

    @field_validator("zones", mode="before")
    @classmethod
    def _valid_zones(cls, value: Any) -> Any:
        if isinstance(value, list):
            return tuple(value)
        return value

    @model_validator(mode="after")
    def _validate_unique_zone_ids(self) -> PopulationScenarioConfig:
        seen: set[str] = set()
        for zone in self.zones:
            if zone.zone_id in seen:
                raise ValueError(f"duplicate population zone_id {zone.zone_id!r}")
            seen.add(zone.zone_id)
        return self


@dataclass(frozen=True, slots=True)
class PopulationQueryResult:
    """Authoritative population density and disposition reading at an ENU position."""

    density_per_km2: float
    disposition: Disposition
    region_id: str | None
    sympathetic_side: str | None
    in_bounds: bool


@dataclass(frozen=True, slots=True)
class PopulationManagerStatePlan:
    """Owner-bound validated restore plan for :class:`PopulationManager`."""

    owner_id: int
    density: np.ndarray
    config: PopulationConfig
    regions: tuple[PopulationRegion, ...]


# ---------------------------------------------------------------------------
# PopulationManager
# ---------------------------------------------------------------------------


def _circle_boundary(
    center: tuple[float, float],
    radius_m: float,
    *,
    segments: int = 32,
) -> list[tuple[float, float]]:
    cx, cy = center
    return [
        (
            cx + radius_m * math.cos(2.0 * math.pi * idx / segments),
            cy + radius_m * math.sin(2.0 * math.pi * idx / segments),
        )
        for idx in range(segments)
    ]


class PopulationManager:
    """Manages population density and regional disposition.

    Parameters
    ----------
    density:
        2-D float array of population density (people/km²).
    config:
        Grid geometry metadata.
    regions:
        Optional list of disposition regions.
    """

    def __init__(
        self,
        density: np.ndarray,
        config: PopulationConfig,
        regions: list[PopulationRegion] | None = None,
    ) -> None:
        arr = np.asarray(density, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
            raise ValueError("PopulationManager density must be a non-empty 2-D array")
        if not np.all(np.isfinite(arr)) or np.any(arr < 0.0):
            raise ValueError(
                "PopulationManager density must contain finite non-negative values",
            )
        if not isinstance(config, PopulationConfig):
            raise TypeError("PopulationManager requires a PopulationConfig")
        self._density = np.array(arr, dtype=np.float64, copy=True)
        self._config = config
        self._regions: dict[str, PopulationRegion] = {}
        self._region_geoms: dict[str, Polygon] = {}
        for reg in regions or []:
            if reg.region_id in self._regions:
                raise ValueError(f"Duplicate population region_id {reg.region_id!r}")
            poly = Polygon(reg.boundary)
            if not poly.is_valid or poly.area <= 0.0:
                raise ValueError(
                    f"PopulationRegion {reg.region_id!r} boundary must be a valid "
                    "polygon with positive area",
                )
            self._regions[reg.region_id] = reg
            self._region_geoms[reg.region_id] = poly

    @classmethod
    def from_scenario_config(
        cls,
        pop_config: PopulationScenarioConfig,
        *,
        width_m: float,
        height_m: float,
        default_cell_size_m: float,
    ) -> PopulationManager:
        """Build a validated raster + regional population owner from scenario config."""
        if not isinstance(pop_config, PopulationScenarioConfig):
            raise TypeError("pop_config must be a PopulationScenarioConfig")
        width = _require_finite_float(
            width_m,
            field_name="width_m",
            minimum=0.0,
            min_exclusive=True,
        )
        height = _require_finite_float(
            height_m,
            field_name="height_m",
            minimum=0.0,
            min_exclusive=True,
        )
        cell_size = (
            pop_config.cell_size_m
            if pop_config.cell_size_m is not None
            else _require_finite_float(
                default_cell_size_m,
                field_name="default_cell_size_m",
                minimum=0.0,
                min_exclusive=True,
            )
        )
        cols = max(1, int(math.ceil(width / cell_size)))
        rows = max(1, int(math.ceil(height / cell_size)))
        density = np.full(
            (rows, cols),
            float(pop_config.base_density_per_km2),
            dtype=np.float64,
        )

        # Precompute cell centers (row increases northward, col increases eastward)
        xs = (np.arange(cols, dtype=np.float64) + 0.5) * cell_size
        ys = (np.arange(rows, dtype=np.float64) + 0.5) * cell_size
        grid_x, grid_y = np.meshgrid(xs, ys)

        regions: list[PopulationRegion] = []
        for zone in sorted(pop_config.zones, key=lambda item: item.zone_id):
            if zone.center is not None and zone.radius_m is not None:
                cx, cy = zone.center
                radius_m = zone.radius_m
                mask = (grid_x - cx) ** 2 + (grid_y - cy) ** 2 <= radius_m**2
                # Guarantee sub-cell populated centers are never raster-aliased away
                c_col = max(0, min(cols - 1, int(math.floor(cx / cell_size))))
                c_row = max(0, min(rows - 1, int(math.floor(cy / cell_size))))
                mask[c_row, c_col] = True
                density = np.where(
                    mask,
                    np.maximum(density, float(zone.density_per_km2)),
                    density,
                )
                boundary = _circle_boundary(zone.center, radius_m)
            else:
                assert zone.boundary is not None
                poly = Polygon(zone.boundary)
                min_x, min_y, max_x, max_y = poly.bounds
                col_min = max(0, int(math.floor(min_x / cell_size)))
                col_max = min(cols - 1, int(math.floor(max_x / cell_size)))
                row_min = max(0, int(math.floor(min_y / cell_size)))
                row_max = min(rows - 1, int(math.floor(max_y / cell_size)))
                any_cell = False
                for r in range(row_min, row_max + 1):
                    cy_cell = float(ys[r])
                    for c in range(col_min, col_max + 1):
                        if poly.covers(Point(float(xs[c]), cy_cell)):
                            if zone.density_per_km2 > density[r, c]:
                                density[r, c] = float(zone.density_per_km2)
                            any_cell = True
                if not any_cell:
                    centroid = poly.centroid
                    c_col = max(0, min(cols - 1, int(math.floor(centroid.x / cell_size))))
                    c_row = max(0, min(rows - 1, int(math.floor(centroid.y / cell_size))))
                    if zone.density_per_km2 > density[c_row, c_col]:
                        density[c_row, c_col] = float(zone.density_per_km2)
                boundary = list(zone.boundary)

            regions.append(
                PopulationRegion(
                    region_id=zone.zone_id,
                    name=zone.name or zone.zone_id,
                    disposition=Disposition[zone.disposition],
                    boundary=boundary,
                    sympathetic_side=zone.sympathetic_side,
                )
            )

        return cls(
            density=density,
            config=PopulationConfig(
                origin_easting=0.0,
                origin_northing=0.0,
                cell_size=cell_size,
            ),
            regions=regions,
        )

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    @property
    def shape(self) -> tuple[int, int]:
        """Raster grid dimensions ``(rows, cols)``."""
        return (int(self._density.shape[0]), int(self._density.shape[1]))

    @property
    def config(self) -> PopulationConfig:
        """Grid geometry metadata."""
        return self._config

    @property
    def extent(self) -> tuple[float, float, float, float]:
        """Spatial extent as ``(min_easting, max_easting, min_northing, max_northing)``."""
        rows, cols = self._density.shape
        return (
            self._config.origin_easting,
            self._config.origin_easting + cols * self._config.cell_size,
            self._config.origin_northing,
            self._config.origin_northing + rows * self._config.cell_size,
        )

    def contains(self, pos: Position) -> bool:
        """Return whether *pos* lies within the closed raster grid bounds."""
        rows, cols = self._density.shape
        min_e = self._config.origin_easting
        min_n = self._config.origin_northing
        max_e = min_e + cols * self._config.cell_size
        max_n = min_n + rows * self._config.cell_size
        return (
            math.isfinite(pos.easting)
            and math.isfinite(pos.northing)
            and min_e <= pos.easting <= max_e
            and min_n <= pos.northing <= max_n
        )

    def density_at(self, pos: Position) -> float:
        """Population density (people/km²) at an ENU position.

        Positions strictly outside the raster grid bounds return ``0.0``
        rather than clamping edge urban density to infinity.
        """
        if not self.contains(pos):
            return 0.0
        row, col = self._enu_to_grid(pos)
        return float(self._density[row, col])

    def is_populated_at(
        self,
        pos: Position,
        *,
        min_density_per_km2: float = 300.0,
    ) -> bool:
        """Return whether *pos* meets or exceeds *min_density_per_km2*."""
        threshold = _require_finite_float(
            min_density_per_km2,
            field_name="min_density_per_km2",
            minimum=0.0,
        )
        return self.density_at(pos) >= threshold

    def disposition_at(self, pos: Position) -> Disposition:
        """Population disposition at *pos* (NEUTRAL if outside all regions)."""
        region = self.region_at(pos)
        if region is None:
            return Disposition.NEUTRAL
        return region.disposition

    def region_at(self, pos: Position) -> PopulationRegion | None:
        """Return the region containing *pos*, or None (deterministic ID order)."""
        pt = Point(pos.easting, pos.northing)
        for rid in sorted(self._region_geoms):
            if self._region_geoms[rid].covers(pt):
                return self._regions[rid]
        return None

    def query_at(self, pos: Position) -> PopulationQueryResult:
        """Return one complete atomic density/disposition reading at *pos*."""
        in_bounds = self.contains(pos)
        density = self.density_at(pos) if in_bounds else 0.0
        region = self.region_at(pos) if in_bounds else None
        return PopulationQueryResult(
            density_per_km2=density,
            disposition=region.disposition if region is not None else Disposition.NEUTRAL,
            region_id=region.region_id if region is not None else None,
            sympathetic_side=region.sympathetic_side if region is not None else None,
            in_bounds=in_bounds,
        )

    def shift_disposition(self, region_id: str, new_disposition: Disposition) -> None:
        """Change the disposition of a region."""
        if region_id not in self._regions:
            raise KeyError(f"Unknown region: {region_id}")
        self._regions[region_id].disposition = new_disposition

    def raster_fingerprint(self) -> str:
        """Return a deterministic SHA-256 digest of raster geometry and densities."""
        payload = json.dumps(
            {
                "config": self._config.model_dump(mode="json"),
                "shape": list(self._density.shape),
                "density": self._density.tolist(),
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------
    # State persistence (TYPED_ATOMIC)
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        return {
            "density": self._density.tolist(),
            "config": self._config.model_dump(mode="json"),
            "regions": [
                {
                    "region_id": r.region_id,
                    "name": r.name,
                    "disposition": int(r.disposition),
                    "boundary": [[float(x), float(y)] for x, y in r.boundary],
                    "sympathetic_side": r.sympathetic_side,
                }
                for _, r in sorted(self._regions.items())
            ],
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_sides: Collection[str] | None = None,
        require_matching_grid: bool = False,
    ) -> PopulationManagerStatePlan:
        """Strictly validate checkpoint state without mutating the live owner."""
        if not isinstance(state, Mapping) or set(state) != {"density", "config", "regions"}:
            raise ValueError(
                "PopulationManager checkpoint state must contain exact keys "
                "{'density', 'config', 'regions'}",
            )
        raw_config = state["config"]
        if not isinstance(raw_config, Mapping) or set(raw_config) != {
            "origin_easting",
            "origin_northing",
            "cell_size",
        }:
            raise ValueError("PopulationManager checkpoint config has invalid key topology")
        parsed_config = PopulationConfig.model_validate(dict(raw_config))

        raw_density = state["density"]
        if not isinstance(raw_density, (list, tuple)) or not raw_density:
            raise ValueError("PopulationManager checkpoint density must be a non-empty 2-D list")
        row_lengths: set[int] = set()
        parsed_rows: list[list[float]] = []
        for r_idx, row in enumerate(raw_density):
            if not isinstance(row, (list, tuple)) or not row:
                raise ValueError(
                    f"PopulationManager checkpoint density[{r_idx}] must be a non-empty list",
                )
            row_lengths.add(len(row))
            parsed_rows.append(
                [
                    _require_finite_float(
                        val,
                        field_name=f"density[{r_idx}][{c_idx}]",
                        minimum=0.0,
                    )
                    for c_idx, val in enumerate(row)
                ]
            )
        if len(row_lengths) != 1:
            raise ValueError("PopulationManager checkpoint density must be rectangular")
        density_arr = np.asarray(parsed_rows, dtype=np.float64)

        if require_matching_grid:
            if (
                density_arr.shape != self._density.shape
                or parsed_config != self._config
                or not np.array_equal(density_arr, self._density)
            ):
                raise ValueError(
                    "PopulationManager checkpoint raster grid disagrees with "
                    "the scenario-loaded population density layer",
                )

        raw_regions = state["regions"]
        if not isinstance(raw_regions, (list, tuple)):
            raise ValueError("PopulationManager checkpoint regions must be a list")
        expected_side_set = set(expected_sides) if expected_sides is not None else None
        seen_ids: set[str] = set()
        staged_regions: list[PopulationRegion] = []
        for idx, raw_reg in enumerate(raw_regions):
            if not isinstance(raw_reg, Mapping):
                raise ValueError(f"PopulationManager regions[{idx}] must be a mapping")
            allowed_keys = {"region_id", "name", "disposition", "boundary", "sympathetic_side"}
            required_keys = {"region_id", "name", "disposition", "boundary"}
            if not required_keys <= set(raw_reg) or not set(raw_reg) <= allowed_keys:
                raise ValueError(
                    f"PopulationManager regions[{idx}] has invalid key topology",
                )
            raw_disp = raw_reg["disposition"]
            if isinstance(raw_disp, bool) or not isinstance(raw_disp, int):
                raise ValueError(
                    f"PopulationManager regions[{idx}].disposition must be a strict integer",
                )
            try:
                disp = Disposition(raw_disp)
            except ValueError as exc:
                raise ValueError(
                    f"PopulationManager regions[{idx}].disposition unknown value {raw_disp!r}",
                ) from exc
            raw_boundary = raw_reg["boundary"]
            if not isinstance(raw_boundary, (list, tuple)) or len(raw_boundary) < 3:
                raise ValueError(
                    f"PopulationManager regions[{idx}].boundary must have at least 3 points",
                )
            boundary = [
                _parse_point_2d(pt, field_name=f"regions[{idx}].boundary[{p_idx}]")
                for p_idx, pt in enumerate(raw_boundary)
            ]
            poly = Polygon(boundary)
            if not poly.is_valid or poly.area <= 0.0:
                raise ValueError(
                    f"PopulationManager regions[{idx}].boundary must be a valid "
                    "polygon with positive area",
                )
            symp_side = raw_reg.get("sympathetic_side")
            if symp_side is not None:
                symp_side = _require_trimmed_str(
                    symp_side,
                    field_name=f"regions[{idx}].sympathetic_side",
                )
                if expected_side_set is not None and symp_side not in expected_side_set:
                    raise ValueError(
                        f"PopulationManager regions[{idx}].sympathetic_side "
                        f"{symp_side!r} references an unknown scenario side",
                    )
            if type(raw_reg["name"]) is not str:
                raise ValueError(f"PopulationManager regions[{idx}].name must be a string")
            reg = PopulationRegion(
                region_id=_require_trimmed_str(
                    raw_reg["region_id"],
                    field_name=f"regions[{idx}].region_id",
                ),
                name=raw_reg["name"],
                disposition=disp,
                boundary=boundary,
                sympathetic_side=symp_side,
            )
            if reg.region_id in seen_ids:
                raise ValueError(
                    f"PopulationManager checkpoint has duplicate region_id {reg.region_id!r}",
                )
            seen_ids.add(reg.region_id)
            staged_regions.append(reg)

        if require_matching_grid:
            if seen_ids != set(self._regions):
                raise ValueError(
                    "PopulationManager checkpoint region topology does not match runtime",
                )
            for reg in staged_regions:
                live_reg = self._regions[reg.region_id]
                if (
                    reg.boundary != live_reg.boundary
                    or reg.sympathetic_side != live_reg.sympathetic_side
                ):
                    raise ValueError(
                        f"PopulationManager checkpoint region {reg.region_id!r} "
                        "geometry or sympathetic_side disagrees with scenario runtime",
                    )

        return PopulationManagerStatePlan(
            owner_id=id(self),
            density=density_arr,
            config=parsed_config,
            regions=tuple(sorted(staged_regions, key=lambda item: item.region_id)),
        )

    def commit_state(self, plan: PopulationManagerStatePlan) -> None:
        """Atomically commit a validated :class:`PopulationManagerStatePlan`."""
        if not isinstance(plan, PopulationManagerStatePlan) or plan.owner_id != id(self):
            raise ValueError("PopulationManager restore plan belongs to another runtime")
        self._density = np.array(plan.density, dtype=np.float64, copy=True)
        self._config = plan.config
        self._regions.clear()
        self._region_geoms.clear()
        for reg in plan.regions:
            copied = PopulationRegion.model_validate(reg.model_dump(mode="python"))
            self._regions[copied.region_id] = copied
            self._region_geoms[copied.region_id] = Polygon(copied.boundary)

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_sides: Collection[str] | None = None,
        require_matching_grid: bool = False,
    ) -> None:
        """Validate and atomically restore population density and regions."""
        self.commit_state(
            self.stage_state(
                state,
                expected_sides=expected_sides,
                require_matching_grid=require_matching_grid,
            )
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _enu_to_grid(self, pos: Position) -> tuple[int, int]:
        col = int(
            math.floor((pos.easting - self._config.origin_easting) / self._config.cell_size)
        )
        row = int(
            math.floor((pos.northing - self._config.origin_northing) / self._config.cell_size)
        )
        row = max(0, min(row, self._density.shape[0] - 1))
        col = max(0, min(col, self._density.shape[1] - 1))
        return (row, col)
