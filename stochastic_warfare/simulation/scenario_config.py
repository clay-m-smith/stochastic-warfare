"""Typed campaign-scenario configuration and strict source parsing."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

if TYPE_CHECKING:
    from stochastic_warfare.combat.directed_energy import DEWConfig
    from stochastic_warfare.escalation.ladder import EscalationLadderConfig

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)

from stochastic_warfare.cbrn.config import CBRNScenarioConfig
from stochastic_warfare.combat.concealment import UnconventionalScenarioConfig
from stochastic_warfare.combat.indirect_fire_config import (
    IndirectFireScenarioConfig,
)
from stochastic_warfare.terrain.population import PopulationScenarioConfig
from stochastic_warfare.c2.ai.commander import (
    CommanderScenarioConfig,
)
from stochastic_warfare.core.clock import (
    normalize_clock_duration_seconds,
)
from stochastic_warfare.core.strict_yaml import load_campaign_yaml
from stochastic_warfare.logistics.config import (
    LogisticsConfig,
    SupplyQuantityConfig,
)
from stochastic_warfare.logistics.stockpile import DepotType
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.campaign_identity import (
    CampaignInputIdentity,
    normalize_campaign_start,
)
from stochastic_warfare.simulation.deployment import (
    DeploymentConfig,
)
from stochastic_warfare.simulation.force_builder import (
    InitialUnitConfig,
)
from stochastic_warfare.space.config import SpaceConfig


class ScenarioReferenceError(ValueError):
    """A typed scenario reference cannot resolve before runtime mutation."""


def _looks_like_logistics_key(value: object) -> bool:
    if not isinstance(value, str) or value == "logistics":
        return False
    normalized = value.lower().replace("-", "_")
    return normalized.startswith("logist") or normalized == "logisitics"


def _looks_like_medical_key(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.casefold().replace("-", "_")
    return normalized in {
        "medical",
        "medical_config",
        "medical_facilities",
        "medical_logistics",
        "medevac",
    }


def _looks_like_population_key(value: object) -> bool:
    if not isinstance(value, str) or value == "population":
        return False
    normalized = value.casefold().replace("-", "_")
    return normalized in {
        "population_config",
        "population_zones",
        "population_density",
        "population_manager",
        "population_engine",
    }


def _looks_like_concealment_key(value: object) -> bool:
    if not isinstance(value, str) or value == "unconventional":
        return False
    normalized = value.casefold().replace("-", "_")
    return normalized in {
        "guerrilla_concealment",
        "concealment",
        "concealment_config",
        "unconventional_config",
    }


def _is_within_edit_distance(
    value: str,
    expected: str,
    *,
    maximum: int,
) -> bool:
    """Return whether two short normalized config keys are near matches."""
    if abs(len(value) - len(expected)) > maximum:
        return False
    previous = list(range(len(expected) + 1))
    for row, value_character in enumerate(value, start=1):
        current = [row]
        for column, expected_character in enumerate(expected, start=1):
            current.append(
                min(
                    current[column - 1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (value_character != expected_character),
                ),
            )
        # Subsequent row minima cannot decrease; equality can still be a match.
        if min(current) > maximum:
            return False
        previous = current
    return previous[-1] <= maximum


def _looks_like_indirect_fire_key(value: object) -> bool:
    if not isinstance(value, str) or value == "indirect_fire":
        return False
    normalized = value.casefold().replace("-", "_")
    compact = "".join(character for character in normalized if character.isalnum())
    return (
        "time_on_target" in normalized
        or normalized.startswith("tot_")
        or "indirectfire" in compact
        or "timeontarget" in compact
        or "totplan" in compact
        or "totmission" in compact
        or compact in {"enabletot", "totenabled"}
        or any(
            _is_within_edit_distance(compact, expected, maximum=2)
            for expected in (
                "indirectfire",
                "enableindirectfire",
                "enabletimeontarget",
                "timeontarget",
                "timeontargetmission",
                "timeontargetmissions",
            )
        )
    )


def _looks_like_communications_key(value: object) -> bool:
    if not isinstance(value, str) or value == "communications":
        return False
    normalized = value.casefold().replace("-", "_")
    compact = "".join(character for character in normalized if character.isalnum())
    return (
        normalized in {"comms", "comms_config", "communications_config", "c2_comms", "comm_topology", "comms_topology"}
        or compact in {"comm", "comms", "communication", "commsconfig", "c2comms", "commtopology", "commstopology"}
        or _is_within_edit_distance(compact, "communications", maximum=2)
    )


# ---------------------------------------------------------------------------
# Pydantic config models (campaign YAML schema)
# ---------------------------------------------------------------------------


class DepotConfig(BaseModel):
    """Supply depot definition within a scenario."""

    model_config = ConfigDict(extra="forbid")

    depot_id: str
    position: list[float]  # [easting, northing]
    depot_type: str | None = None
    capacity_tons: float = 1000.0
    throughput_tons_per_hour: float = 50.0
    condition: float | None = None
    initial_inventory: list[SupplyQuantityConfig] | None = None

    @field_validator("depot_id")
    @classmethod
    def _nonempty_depot_id(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip() or v != v.strip():
            raise ValueError("depot_id must be a non-empty trimmed string")
        return v

    @field_validator("position", mode="before")
    @classmethod
    def _valid_position(cls, v: Any) -> list[float]:
        if not isinstance(v, (list, tuple)) or len(v) not in (2, 3):
            raise ValueError(
                "position must contain [easting, northing] and optional altitude",
            )
        if any(
            isinstance(coordinate, bool)
            or not isinstance(coordinate, (int, float))
            or not math.isfinite(float(coordinate))
            for coordinate in v
        ):
            raise ValueError("position coordinates must be finite numbers")
        return [float(coordinate) for coordinate in v]

    @field_validator("depot_type")
    @classmethod
    def _known_depot_type(cls, v: str | None) -> str | None:
        if v is not None and v not in DepotType.__members__:
            raise ValueError(
                f"depot_type must be an exact DepotType name; got {v!r}",
            )
        return v

    @field_validator(
        "capacity_tons",
        "throughput_tons_per_hour",
        mode="before",
    )
    @classmethod
    def _positive_rates(cls, v: Any, info: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) <= 0.0:
            raise ValueError(f"{info.field_name} must be finite and positive")
        return float(v)

    @field_validator("condition", mode="before")
    @classmethod
    def _valid_condition(cls, v: Any) -> float | None:
        if v is None:
            return None
        if (
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(float(v))
            or not 0.0 <= float(v) <= 1.0
        ):
            raise ValueError("condition must be finite and in [0, 1]")
        return float(v)

    @field_validator("initial_inventory")
    @classmethod
    def _unique_inventory_items(
        cls,
        v: list[SupplyQuantityConfig] | None,
    ) -> list[SupplyQuantityConfig] | None:
        if v is None:
            return None
        keys = [(entry.supply_class_value, entry.item_id) for entry in v]
        if len(keys) != len(set(keys)):
            raise ValueError(
                "initial_inventory contains duplicate supply items",
            )
        return v


class ReinforcementUnitConfig(BaseModel):
    """Single unit entry in a reinforcement schedule."""

    model_config = ConfigDict(extra="forbid")

    unit_type: str
    count: int = 1
    overrides: dict[str, Any] = Field(default_factory=dict)

    @field_validator("unit_type")
    @classmethod
    def _non_empty_unit_type(cls, v: str) -> str:
        if not v:
            raise ValueError("reinforcement unit_type must be non-empty")
        return v

    @field_validator("count")
    @classmethod
    def _positive_count(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("reinforcement unit count must be positive")
        return v

    @field_validator("overrides")
    @classmethod
    def _preserve_structural_fields(
        cls,
        v: dict[str, Any],
    ) -> dict[str, Any]:
        if v:
            raise ValueError(
                "reinforcement unit overrides are not supported; define a validated unit catalog variant instead",
            )
        return v


class ReinforcementConfig(BaseModel):
    """Scheduled reinforcement arrival."""

    model_config = ConfigDict(extra="forbid")

    side: str
    arrival_time_s: float
    units: list[ReinforcementUnitConfig]
    position: list[float] = Field(
        default_factory=lambda: [0.0, 0.0],
    )  # spawn position
    arrival_sigma: float = 0.0  # log-normal sigma for stochastic arrival

    @field_validator("arrival_time_s")
    @classmethod
    def _positive_time(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError(
                "arrival_time_s must be finite and non-negative",
            )
        return v

    @field_validator("arrival_sigma")
    @classmethod
    def _non_negative_sigma(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError(
                "arrival_sigma must be finite and non-negative",
            )
        return v

    @field_validator("units")
    @classmethod
    def _non_empty_units(
        cls,
        v: list[ReinforcementUnitConfig],
    ) -> list[ReinforcementUnitConfig]:
        if not v:
            raise ValueError("reinforcement units must not be empty")
        return v

    @field_validator("position")
    @classmethod
    def _valid_position(cls, v: list[float]) -> list[float]:
        if len(v) not in (2, 3):
            raise ValueError(
                "reinforcement position must contain [easting, northing] and optional altitude",
            )
        if not all(math.isfinite(coordinate) for coordinate in v):
            raise ValueError(
                "reinforcement position coordinates must be finite",
            )
        return v


def _require_trimmed_scripted_identifier(value: object, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _require_finite_scripted_float(
    value: object,
    field_name: str,
    *,
    min_value: float | None = None,
    min_exclusive: bool = False,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be finite")
    if min_value is not None:
        if min_exclusive and normalized <= min_value:
            raise ValueError(f"{field_name} must be greater than {min_value:g}")
        if not min_exclusive and normalized < min_value:
            raise ValueError(f"{field_name} must be >= {min_value:g}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{field_name} must be <= {max_value:g}")
    return normalized


def _require_strict_scripted_int(
    value: object,
    field_name: str,
    *,
    min_value: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be a strict integer")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}")
    return value


def _require_scripted_enu_coords(value: object, field_name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 3):
        raise ValueError(
            f"{field_name} must contain [easting, northing] and optional altitude",
        )
    return [
        _require_finite_scripted_float(coord, f"{field_name}[{idx}]")
        for idx, coord in enumerate(value)
    ]


class InitialIEDConfig(BaseModel):
    """Pre-emplaced IED / HBIED at scenario start (Phase 101).

    Used for urban scenarios where insurgents have pre-prepared the
    battlespace (e.g. Fallujah house-borne IEDs, Chechnya wired blocks).
    """

    model_config = ConfigDict(extra="forbid")

    position: list[float]  # [easting, northing] or [easting, northing, altitude]
    subtype: str = "command_wire"  # command_wire | pressure_plate | remote | vbied | hbied
    blast_radius_m: float = 10.0
    concealment: float = 0.7
    emplaced_by: str = "pre_emplaced"  # placeholder unit id

    @field_validator("position", mode="before")
    @classmethod
    def _valid_position(cls, value: object) -> list[float]:
        return _require_scripted_enu_coords(value, "position")

    @field_validator("subtype", mode="before")
    @classmethod
    def _known_subtype(cls, v: object) -> str:
        allowed = {"command_wire", "pressure_plate", "remote", "vbied", "hbied"}
        if type(v) is not str or v not in allowed:
            raise ValueError(f"IED subtype must be one of {sorted(allowed)}; got {v!r}")
        return v

    @field_validator("blast_radius_m", mode="before")
    @classmethod
    def _positive_blast_radius(cls, v: object) -> float:
        return _require_finite_scripted_float(v, "blast_radius_m", min_value=0.0, min_exclusive=True)

    @field_validator("concealment", mode="before")
    @classmethod
    def _clamp_concealment(cls, v: object) -> float:
        return _require_finite_scripted_float(v, "concealment", min_value=0.0, max_value=1.0)

    @field_validator("emplaced_by", mode="before")
    @classmethod
    def _valid_emplaced_by(cls, v: object) -> str:
        return _require_trimmed_scripted_identifier(v, "emplaced_by")


class _ScriptedActionConfigBase(BaseModel):
    """Common strict header for one typed scripted scenario action (Phase 132)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
        frozen=True,
    )

    action_id: str
    time_s: float

    @field_validator("action_id", mode="before")
    @classmethod
    def _valid_action_id(cls, value: object) -> str:
        return _require_trimmed_scripted_identifier(value, "action_id")

    @field_validator("time_s", mode="before")
    @classmethod
    def _non_negative_time(cls, value: object) -> float:
        return _require_finite_scripted_float(value, "time_s", min_value=0.0)


class HBIEDDetonationActionConfig(_ScriptedActionConfigBase):
    """Typed HBIED detonation action routed through ``UnconventionalWarfareEngine``."""

    event_type: Literal["hbied_detonation"] = "hbied_detonation"
    target_unit_id: str
    obstacle_index: int | None = None
    obstacle_id: str | None = None

    @field_validator("target_unit_id", mode="before")
    @classmethod
    def _valid_target_unit_id(cls, value: object) -> str:
        return _require_trimmed_scripted_identifier(value, "target_unit_id")

    @field_validator("obstacle_index", mode="before")
    @classmethod
    def _valid_obstacle_index(cls, value: object) -> int | None:
        if value is None:
            return None
        return _require_strict_scripted_int(value, "obstacle_index", min_value=0)

    @field_validator("obstacle_id", mode="before")
    @classmethod
    def _valid_obstacle_id(cls, value: object) -> str | None:
        if value is None:
            return None
        return _require_trimmed_scripted_identifier(value, "obstacle_id")

    @model_validator(mode="after")
    def _exactly_one_obstacle_selector(self) -> HBIEDDetonationActionConfig:
        if (self.obstacle_index is None) == (self.obstacle_id is None):
            raise ValueError(
                "hbied_detonation requires exactly one of obstacle_index or obstacle_id",
            )
        return self


class WPFireZoneActionConfig(_ScriptedActionConfigBase):
    """Typed white-phosphorus fire-zone creation routed through ``IncendiaryDamageEngine``."""

    event_type: Literal["wp_fire_zone"] = "wp_fire_zone"
    center: list[float]
    radius_m: float
    fuel_load: float = 0.6
    duration_s: float = 1800.0

    @field_validator("center", mode="before")
    @classmethod
    def _valid_center(cls, value: object) -> list[float]:
        return _require_scripted_enu_coords(value, "center")

    @field_validator("radius_m", mode="before")
    @classmethod
    def _valid_radius_m(cls, value: object) -> float:
        return _require_finite_scripted_float(value, "radius_m", min_value=0.0, min_exclusive=True)

    @field_validator("fuel_load", mode="before")
    @classmethod
    def _valid_fuel_load(cls, value: object) -> float:
        return _require_finite_scripted_float(
            value,
            "fuel_load",
            min_value=0.0,
            min_exclusive=True,
            max_value=1.0,
        )

    @field_validator("duration_s", mode="before")
    @classmethod
    def _valid_duration_s(cls, value: object) -> float:
        return _require_finite_scripted_float(value, "duration_s", min_value=0.0, min_exclusive=True)


class UnitTeleportActionConfig(_ScriptedActionConfigBase):
    """Typed unit relocation routed through authoritative movement/event lifecycles."""

    event_type: Literal["unit_teleport"] = "unit_teleport"
    unit_id: str
    position: list[float]

    @field_validator("unit_id", mode="before")
    @classmethod
    def _valid_unit_id(cls, value: object) -> str:
        return _require_trimmed_scripted_identifier(value, "unit_id")

    @field_validator("position", mode="before")
    @classmethod
    def _valid_position(cls, value: object) -> list[float]:
        return _require_scripted_enu_coords(value, "position")


class CasualtyPulseActionConfig(_ScriptedActionConfigBase):
    """Typed casualty pulse routed through authoritative personnel/status/morale lifecycles."""

    event_type: Literal["casualty_pulse"] = "casualty_pulse"
    unit_id: str
    casualties: int

    @field_validator("unit_id", mode="before")
    @classmethod
    def _valid_unit_id(cls, value: object) -> str:
        return _require_trimmed_scripted_identifier(value, "unit_id")

    @field_validator("casualties", mode="before")
    @classmethod
    def _valid_casualties(cls, value: object) -> int:
        return _require_strict_scripted_int(value, "casualties", min_value=1)


ScriptedEventConfig = Annotated[
    HBIEDDetonationActionConfig
    | WPFireZoneActionConfig
    | UnitTeleportActionConfig
    | CasualtyPulseActionConfig,
    Field(discriminator="event_type"),
]
SCRIPTED_ACTION_CONFIG_TYPES = (
    HBIEDDetonationActionConfig,
    WPFireZoneActionConfig,
    UnitTeleportActionConfig,
    CasualtyPulseActionConfig,
)
_SCRIPTED_EVENT_ADAPTER: TypeAdapter[ScriptedEventConfig] = TypeAdapter(
    ScriptedEventConfig,
)


def parse_scripted_event_config(raw: Any) -> ScriptedEventConfig:
    """Strictly validate one discriminated scripted-action declaration."""
    return _SCRIPTED_EVENT_ADAPTER.validate_python(raw)


def canonical_scripted_action_key(
    action: ScriptedEventConfig,
) -> tuple[float, str, str]:
    """Return the canonical total-ordering key ``(time_s, event_type, action_id)``."""
    return (action.time_s, action.event_type, action.action_id)


class ObjectiveConfig(BaseModel):
    """Campaign objective definition."""

    objective_id: str
    position: list[float]  # [easting, northing]
    radius_m: float = 500.0
    type: str = "territory"  # territory | key_terrain | infrastructure

    @field_validator("type")
    @classmethod
    def _known_type(cls, v: str) -> str:
        allowed = {"territory", "key_terrain", "infrastructure"}
        if v not in allowed:
            raise ValueError(f"objective type must be one of {allowed}; got {v!r}")
        return v

    @field_validator("radius_m")
    @classmethod
    def _positive_radius(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("radius_m must be positive")
        return v


class VictoryConditionConfig(BaseModel):
    """Campaign victory condition."""

    type: str  # territory_control | force_destroyed | time_expired | morale_collapsed | supply_exhausted
    side: str = ""  # which side wins when condition met (empty = any)
    params: dict[str, Any] = {}

    @field_validator("type")
    @classmethod
    def _known_vc_type(cls, v: str) -> str:
        allowed = {
            "territory_control",
            "force_destroyed",
            "time_expired",
            "morale_collapsed",
            "supply_exhausted",
            "ceasefire",
            "armistice",
            "attrition_ratio",
        }
        if v not in allowed:
            raise ValueError(f"victory condition type must be one of {allowed}; got {v!r}")
        return v


class SideConfig(BaseModel):
    """One side of a campaign — units, AI profile, logistics."""

    model_config = ConfigDict(extra="forbid")

    side: str
    units: list[InitialUnitConfig]
    experience_level: float = 0.5
    morale_initial: str = "STEADY"
    commander_profile: str = ""  # YAML commander personality ID
    doctrine_template: str = ""  # YAML doctrine template ID
    # Legacy side-level value is retained for schema compatibility; runtime
    # ROE is scenario-wide under calibration_overrides.
    roe_level: (
        Literal[
            "WEAPONS_HOLD",
            "WEAPONS_TIGHT",
            "WEAPONS_FREE",
        ]
        | None
    ) = Field(default=None, exclude=True)
    depots: list[DepotConfig] = Field(default_factory=list)

    @field_validator("side", mode="before")
    @classmethod
    def _valid_side(cls, value: Any) -> str:
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("side must be a non-empty trimmed string")
        return value

    @field_validator("commander_profile", mode="before")
    @classmethod
    def _valid_commander_profile(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("commander_profile must be a string")
        if value and value != value.strip():
            raise ValueError(
                "commander_profile must be empty or a trimmed profile ID",
            )
        return value

    @field_validator("experience_level")
    @classmethod
    def _clamp_experience(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"experience_level must be in [0, 1]; got {v}")
        return v

    @field_validator("morale_initial")
    @classmethod
    def _known_morale(cls, v: str) -> str:
        from stochastic_warfare.morale.state import validate_morale_state_name

        return validate_morale_state_name(v)


class DoctrineSideAssignment(BaseModel):
    """One strict side-to-school assignment supplied by runtime analysis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    side: str
    school_id: str

    @field_validator("side", "school_id", mode="before")
    @classmethod
    def _trimmed_identifier(cls, value: Any, info: Any) -> str:
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(
                f"{info.field_name} must be a non-empty trimmed string",
            )
        return value


class TickResolutionConfig(BaseModel):
    """Tick duration settings per resolution level."""

    model_config = ConfigDict(extra="forbid")

    strategic_s: float = 3600.0
    operational_s: float = 300.0
    tactical_s: float = 5.0

    @field_validator(
        "strategic_s",
        "operational_s",
        "tactical_s",
        mode="before",
    )
    @classmethod
    def _positive_finite_duration(cls, value: Any, info: Any) -> float:
        return normalize_clock_duration_seconds(
            value,
            field_name=info.field_name,
        )


class TerrainConfig(BaseModel):
    """Programmatic terrain specification for campaigns."""

    model_config = ConfigDict(extra="forbid")

    width_m: float
    height_m: float
    cell_size_m: float = 100.0
    base_elevation_m: float = 0.0
    terrain_source: str = "procedural"
    terrain_type: str = "flat_desert"
    features: list[dict[str, Any]] = []
    data_dir: str = "data/terrain_raw"
    cache_dir: str = "data/terrain_cache"

    @field_validator("terrain_source")
    @classmethod
    def _known_source(cls, v: str) -> str:
        allowed = {"procedural", "real"}
        if v not in allowed:
            raise ValueError(f"terrain_source must be one of {allowed}; got {v!r}")
        return v

    @field_validator("terrain_type")
    @classmethod
    def _known_terrain(cls, v: str, info: Any) -> str:
        source = info.data.get("terrain_source", "procedural")
        if source == "real":
            return v  # No constraint when using real terrain
        allowed = {"flat_desert", "open_ocean", "hilly_defense", "trench_warfare", "open_field"}
        if v not in allowed:
            raise ValueError(f"terrain_type must be one of {allowed}; got {v!r}")
        return v


class SchoolScenarioConfig(BaseModel):
    """Strict source-scenario configuration for exact school assignments."""

    model_config = ConfigDict(extra="forbid")

    unit_assignments: dict[str, str] = Field(default_factory=dict)

    @field_validator("unit_assignments", mode="before")
    @classmethod
    def _strict_assignments(cls, value: Any) -> dict[str, str]:
        if not isinstance(value, Mapping):
            raise ValueError("unit_assignments must be a mapping")
        assignments: dict[str, str] = {}
        for unit_id, school_id in value.items():
            if not isinstance(unit_id, str) or not unit_id or unit_id != unit_id.strip():
                raise ValueError(
                    "unit assignment IDs must be non-empty trimmed strings",
                )
            if not isinstance(school_id, str) or not school_id or school_id != school_id.strip():
                raise ValueError(
                    "unit assignment school IDs must be non-empty trimmed strings",
                )
            assignments[unit_id] = school_id
        return assignments


_ALLOWED_COMM_ROLES = frozenset({"hq", "relay", "subordinate"})
_ALLOWED_EMCON_STATES = frozenset({"RADIATE", "MINIMIZE", "SILENT"})
_ALLOWED_COURIER_TYPES = frozenset({"MOUNTED_ADC", "GALLOPER", "FOOT_MESSENGER", "DRUM_BUGLE"})
_ALLOWED_SIGNAL_TYPES = frozenset({"BANNER", "HORN", "RUNNER", "FIRE_BEACON"})
_ALLOWED_NET_TYPES = frozenset({"command", "operations", "fires", "sustainment", "data_link"})
_ALLOWED_JAMMING_BANDS = frozenset(
    {"RADIO_VHF", "RADIO_HF", "RADIO_UHF", "DATA_LINK", "SATELLITE", "VLF", "ELF"}
)


def _require_strict_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a strict boolean")
    return value


class CommUnitAssignmentConfig(BaseModel):
    """Exact communications equipment, role, and HQ binding for one unit (Phase 123)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
        frozen=True,
    )

    unit_id: str
    side: str
    role: Literal["hq", "relay", "subordinate"] = "subordinate"
    hq_id: str | None = None
    equipment_ids: list[str]
    emcon_state: Literal["RADIATE", "MINIMIZE", "SILENT"] = "RADIATE"
    courier_type: Literal["MOUNTED_ADC", "GALLOPER", "FOOT_MESSENGER", "DRUM_BUGLE"] | None = None
    signal_type: Literal["BANNER", "HORN", "RUNNER", "FIRE_BEACON"] | None = None

    @field_validator("unit_id", "side", mode="before")
    @classmethod
    def _valid_identifiers(cls, value: object, info: ValidationInfo) -> str:
        return _require_trimmed_scripted_identifier(value, info.field_name or "identifier")

    @field_validator("hq_id", mode="before")
    @classmethod
    def _valid_hq_id(cls, value: object) -> str | None:
        if value is None:
            return None
        return _require_trimmed_scripted_identifier(value, "hq_id")

    @field_validator("role", mode="before")
    @classmethod
    def _valid_role(cls, value: object) -> str:
        if type(value) is not str or value not in _ALLOWED_COMM_ROLES:
            raise ValueError(
                f"role must be one of {sorted(_ALLOWED_COMM_ROLES)}; got {value!r}",
            )
        return value

    @field_validator("emcon_state", mode="before")
    @classmethod
    def _valid_emcon_state(cls, value: object) -> str:
        if type(value) is not str or value not in _ALLOWED_EMCON_STATES:
            raise ValueError(
                f"emcon_state must be one of {sorted(_ALLOWED_EMCON_STATES)}; got {value!r}",
            )
        return value

    @field_validator("courier_type", mode="before")
    @classmethod
    def _valid_courier_type(cls, value: object) -> str | None:
        if value is None:
            return None
        if type(value) is not str or value not in _ALLOWED_COURIER_TYPES:
            raise ValueError(
                f"courier_type must be one of {sorted(_ALLOWED_COURIER_TYPES)}; got {value!r}",
            )
        return value

    @field_validator("signal_type", mode="before")
    @classmethod
    def _valid_signal_type(cls, value: object) -> str | None:
        if value is None:
            return None
        if type(value) is not str or value not in _ALLOWED_SIGNAL_TYPES:
            raise ValueError(
                f"signal_type must be one of {sorted(_ALLOWED_SIGNAL_TYPES)}; got {value!r}",
            )
        return value

    @field_validator("equipment_ids", mode="before")
    @classmethod
    def _valid_equipment_ids(cls, value: object) -> list[str]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("equipment_ids must be a non-empty list of equipment identifiers")
        normalized = [
            _require_trimmed_scripted_identifier(item, f"equipment_ids[{idx}]")
            for idx, item in enumerate(value)
        ]
        if len(normalized) != len(set(normalized)):
            raise ValueError("equipment_ids must not contain duplicate identifiers")
        return normalized

    @model_validator(mode="after")
    def _validate_assignment_invariants(self) -> CommUnitAssignmentConfig:
        if self.role != "hq" and self.hq_id is None:
            raise ValueError(
                f"unit {self.unit_id!r} with role {self.role!r} must specify hq_id",
            )
        if self.hq_id is not None and self.hq_id == self.unit_id:
            raise ValueError(f"unit {self.unit_id!r} cannot reference itself as hq_id")
        if self.courier_type is not None and self.signal_type is not None:
            raise ValueError(
                f"unit {self.unit_id!r} cannot declare both courier_type and signal_type",
            )
        return self


class CommLinkConfig(BaseModel):
    """One explicit unit-to-unit communications link backed by catalog equipment (Phase 123)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
        frozen=True,
    )

    link_id: str
    side: str
    from_unit_id: str
    to_unit_id: str
    equipment_id: str
    bidirectional: bool = True
    operational: bool = True
    max_range_m: float | None = None
    latency_s: float | None = None
    reliability: float | None = None

    @field_validator("link_id", "side", "from_unit_id", "to_unit_id", "equipment_id", mode="before")
    @classmethod
    def _valid_identifiers(cls, value: object, info: ValidationInfo) -> str:
        return _require_trimmed_scripted_identifier(value, info.field_name or "identifier")

    @field_validator("bidirectional", "operational", mode="before")
    @classmethod
    def _valid_flags(cls, value: object, info: ValidationInfo) -> bool:
        return _require_strict_bool(value, info.field_name or "flag")

    @field_validator("max_range_m", mode="before")
    @classmethod
    def _valid_max_range(cls, value: object) -> float | None:
        if value is None:
            return None
        return _require_finite_scripted_float(value, "max_range_m", min_value=0.0, min_exclusive=True)

    @field_validator("latency_s", mode="before")
    @classmethod
    def _valid_latency(cls, value: object) -> float | None:
        if value is None:
            return None
        return _require_finite_scripted_float(value, "latency_s", min_value=0.0)

    @field_validator("reliability", mode="before")
    @classmethod
    def _valid_reliability(cls, value: object) -> float | None:
        if value is None:
            return None
        return _require_finite_scripted_float(
            value,
            "reliability",
            min_value=0.0,
            min_exclusive=True,
            max_value=1.0,
        )

    @model_validator(mode="after")
    def _reject_self_link(self) -> CommLinkConfig:
        if self.from_unit_id == self.to_unit_id:
            raise ValueError(
                f"link {self.link_id!r} cannot connect unit {self.from_unit_id!r} to itself",
            )
        return self


class CommNetConfig(BaseModel):
    """Named tactical communications net anchored on an HQ unit (Phase 123)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
        frozen=True,
    )

    net_id: str
    side: str
    net_type: Literal["command", "operations", "fires", "sustainment", "data_link"] = "command"
    equipment_id: str
    hq_unit_id: str
    member_unit_ids: list[str]
    bidirectional: bool = True

    @field_validator("net_id", "side", "equipment_id", "hq_unit_id", mode="before")
    @classmethod
    def _valid_identifiers(cls, value: object, info: ValidationInfo) -> str:
        return _require_trimmed_scripted_identifier(value, info.field_name or "identifier")

    @field_validator("net_type", mode="before")
    @classmethod
    def _valid_net_type(cls, value: object) -> str:
        if type(value) is not str or value not in _ALLOWED_NET_TYPES:
            raise ValueError(
                f"net_type must be one of {sorted(_ALLOWED_NET_TYPES)}; got {value!r}",
            )
        return value

    @field_validator("bidirectional", mode="before")
    @classmethod
    def _valid_bidirectional(cls, value: object) -> bool:
        return _require_strict_bool(value, "bidirectional")

    @field_validator("member_unit_ids", mode="before")
    @classmethod
    def _valid_members(cls, value: object) -> list[str]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("member_unit_ids must be a non-empty list of unit identifiers")
        normalized = [
            _require_trimmed_scripted_identifier(item, f"member_unit_ids[{idx}]")
            for idx, item in enumerate(value)
        ]
        if len(normalized) != len(set(normalized)):
            raise ValueError("member_unit_ids must not contain duplicate unit identifiers")
        return normalized

    @model_validator(mode="after")
    def _reject_hq_self_member(self) -> CommNetConfig:
        if self.hq_unit_id in self.member_unit_ids:
            raise ValueError(
                f"net {self.net_id!r} member_unit_ids must not include hq_unit_id {self.hq_unit_id!r}",
            )
        return self


class CommJammingZoneConfig(BaseModel):
    """Static electromagnetic jamming zone targeting one RF comm band (Phase 123)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
        frozen=True,
    )

    zone_id: str
    center: list[float]
    radius_m: float
    band: Literal["RADIO_VHF", "RADIO_HF", "RADIO_UHF", "DATA_LINK", "SATELLITE", "VLF", "ELF"]
    strength: float

    @field_validator("zone_id", mode="before")
    @classmethod
    def _valid_zone_id(cls, value: object) -> str:
        return _require_trimmed_scripted_identifier(value, "zone_id")

    @field_validator("center", mode="before")
    @classmethod
    def _valid_center(cls, value: object) -> list[float]:
        return _require_scripted_enu_coords(value, "center")

    @field_validator("radius_m", mode="before")
    @classmethod
    def _valid_radius(cls, value: object) -> float:
        return _require_finite_scripted_float(value, "radius_m", min_value=0.0, min_exclusive=True)

    @field_validator("band", mode="before")
    @classmethod
    def _valid_band(cls, value: object) -> str:
        if type(value) is not str or value not in _ALLOWED_JAMMING_BANDS:
            raise ValueError(
                f"band must be an RF comm band in {sorted(_ALLOWED_JAMMING_BANDS)}; got {value!r}",
            )
        return value

    @field_validator("strength", mode="before")
    @classmethod
    def _valid_strength(cls, value: object) -> float:
        return _require_finite_scripted_float(
            value,
            "strength",
            min_value=0.0,
            min_exclusive=True,
            max_value=1.0,
        )


class CommunicationsScenarioConfig(BaseModel):
    """Strict scenario-level C2 communications topology declaration (Phase 123)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
        frozen=True,
    )

    enabled: bool = False
    enable_multi_hop: bool = True
    max_relay_hops: int = 5
    enable_network_degradation: bool = False
    env_factor: float = 1.0
    require_acknowledgement: bool = True
    allow_interception: bool = True
    unit_assignments: list[CommUnitAssignmentConfig] = Field(default_factory=list)
    links: list[CommLinkConfig] = Field(default_factory=list)
    nets: list[CommNetConfig] = Field(default_factory=list)
    jamming_zones: list[CommJammingZoneConfig] = Field(default_factory=list)

    @field_validator(
        "enabled",
        "enable_multi_hop",
        "enable_network_degradation",
        "require_acknowledgement",
        "allow_interception",
        mode="before",
    )
    @classmethod
    def _valid_bools(cls, value: object, info: ValidationInfo) -> bool:
        return _require_strict_bool(value, info.field_name or "flag")

    @field_validator("max_relay_hops", mode="before")
    @classmethod
    def _valid_max_relay_hops(cls, value: object) -> int:
        hops = _require_strict_scripted_int(value, "max_relay_hops", min_value=1)
        if hops > 16:
            raise ValueError("max_relay_hops must be <= 16")
        return hops

    @field_validator("env_factor", mode="before")
    @classmethod
    def _valid_env_factor(cls, value: object) -> float:
        return _require_finite_scripted_float(value, "env_factor", min_value=0.0, max_value=1.0)

    @model_validator(mode="after")
    def _validate_topology_graph(self) -> CommunicationsScenarioConfig:
        if self.enabled and not self.unit_assignments:
            raise ValueError(
                "communications.enabled=true requires at least one unit_assignment",
            )

        assignments_by_id: dict[str, CommUnitAssignmentConfig] = {}
        for assignment in self.unit_assignments:
            if assignment.unit_id in assignments_by_id:
                raise ValueError(
                    f"duplicate communications unit_assignment for {assignment.unit_id!r}",
                )
            assignments_by_id[assignment.unit_id] = assignment

        for assignment in self.unit_assignments:
            if assignment.hq_id is not None:
                hq = assignments_by_id.get(assignment.hq_id)
                if hq is None:
                    raise ValueError(
                        f"communications unit {assignment.unit_id!r} references unassigned hq_id {assignment.hq_id!r}",
                    )
                if hq.side != assignment.side:
                    raise ValueError(
                        f"communications unit {assignment.unit_id!r} (side={assignment.side!r}) "
                        f"references HQ {assignment.hq_id!r} on wrong side {hq.side!r}",
                    )
                if hq.role != "hq":
                    raise ValueError(
                        f"communications unit {assignment.unit_id!r} references hq_id "
                        f"{assignment.hq_id!r} whose role is {hq.role!r}, expected 'hq'",
                    )

        # Reject cyclic HQ chains
        for unit_id in sorted(assignments_by_id):
            visited: set[str] = {unit_id}
            cursor = assignments_by_id[unit_id].hq_id
            while cursor is not None:
                if cursor in visited:
                    raise ValueError(
                        f"communications HQ hierarchy contains a cycle involving {unit_id!r}",
                    )
                visited.add(cursor)
                cursor = assignments_by_id[cursor].hq_id

        seen_link_ids: set[str] = set()
        seen_edges: set[tuple[str, str, str]] = set()
        for link in self.links:
            if link.link_id in seen_link_ids:
                raise ValueError(f"duplicate communications link_id {link.link_id!r}")
            seen_link_ids.add(link.link_id)

            src = assignments_by_id.get(link.from_unit_id)
            dst = assignments_by_id.get(link.to_unit_id)
            if src is None:
                raise ValueError(
                    f"link {link.link_id!r} references unassigned from_unit_id {link.from_unit_id!r}",
                )
            if dst is None:
                raise ValueError(
                    f"link {link.link_id!r} references unassigned to_unit_id {link.to_unit_id!r}",
                )
            if src.side != link.side or dst.side != link.side:
                raise ValueError(
                    f"link {link.link_id!r} crosses sides or disagrees with link side {link.side!r}",
                )
            if link.equipment_id not in src.equipment_ids:
                raise ValueError(
                    f"link {link.link_id!r} requires equipment {link.equipment_id!r} "
                    f"which is not assigned to from_unit_id {link.from_unit_id!r}",
                )
            if link.equipment_id not in dst.equipment_ids:
                raise ValueError(
                    f"link {link.link_id!r} requires equipment {link.equipment_id!r} "
                    f"which is not assigned to to_unit_id {link.to_unit_id!r}",
                )
            fwd_edge = (link.from_unit_id, link.to_unit_id, link.equipment_id)
            rev_edge = (link.to_unit_id, link.from_unit_id, link.equipment_id)
            if fwd_edge in seen_edges or (link.bidirectional and rev_edge in seen_edges):
                raise ValueError(
                    f"duplicate communications link between {link.from_unit_id!r} and "
                    f"{link.to_unit_id!r} over {link.equipment_id!r}",
                )
            seen_edges.add(fwd_edge)
            if link.bidirectional:
                seen_edges.add(rev_edge)

        seen_net_ids: set[str] = set()
        for net in self.nets:
            if net.net_id in seen_net_ids:
                raise ValueError(f"duplicate communications net_id {net.net_id!r}")
            seen_net_ids.add(net.net_id)
            hq = assignments_by_id.get(net.hq_unit_id)
            if hq is None:
                raise ValueError(
                    f"net {net.net_id!r} references unassigned hq_unit_id {net.hq_unit_id!r}",
                )
            if hq.side != net.side:
                raise ValueError(
                    f"net {net.net_id!r} HQ {net.hq_unit_id!r} belongs to wrong side {hq.side!r}",
                )
            if hq.role != "hq":
                raise ValueError(
                    f"net {net.net_id!r} hq_unit_id {net.hq_unit_id!r} must have role 'hq'",
                )
            if net.equipment_id not in hq.equipment_ids:
                raise ValueError(
                    f"net {net.net_id!r} equipment {net.equipment_id!r} is not assigned to HQ {net.hq_unit_id!r}",
                )
            for member_id in net.member_unit_ids:
                member = assignments_by_id.get(member_id)
                if member is None:
                    raise ValueError(
                        f"net {net.net_id!r} references unassigned member {member_id!r}",
                    )
                if member.side != net.side:
                    raise ValueError(
                        f"net {net.net_id!r} member {member_id!r} belongs to wrong side {member.side!r}",
                    )
                if net.equipment_id not in member.equipment_ids:
                    raise ValueError(
                        f"net {net.net_id!r} equipment {net.equipment_id!r} "
                        f"is not assigned to member {member_id!r}",
                    )
                expanded_link_id = f"net:{net.net_id}:{net.hq_unit_id}->{member_id}"
                if expanded_link_id in seen_link_ids:
                    raise ValueError(
                        f"net {net.net_id!r} collides with explicit link_id {expanded_link_id!r}",
                    )
                seen_link_ids.add(expanded_link_id)
                fwd_edge = (net.hq_unit_id, member_id, net.equipment_id)
                rev_edge = (member_id, net.hq_unit_id, net.equipment_id)
                if fwd_edge in seen_edges or (net.bidirectional and rev_edge in seen_edges):
                    raise ValueError(
                        f"net {net.net_id!r} duplicates existing link between "
                        f"{net.hq_unit_id!r} and {member_id!r} over {net.equipment_id!r}",
                    )
                seen_edges.add(fwd_edge)
                if net.bidirectional:
                    seen_edges.add(rev_edge)

        seen_zone_ids: set[str] = set()
        for zone in self.jamming_zones:
            if zone.zone_id in seen_zone_ids:
                raise ValueError(f"duplicate communications jamming zone_id {zone.zone_id!r}")
            seen_zone_ids.add(zone.zone_id)

        return self


class CampaignScenarioConfig(CampaignInputIdentity):
    """Top-level campaign scenario definition loaded from YAML."""

    duration_hours: float
    latitude: float = 0.0
    longitude: float = 0.0
    era: str = "modern"
    tick_duration_seconds: float | None = None
    tick_resolution: TickResolutionConfig = TickResolutionConfig()
    weather_conditions: dict[str, Any] = {}
    terrain: TerrainConfig
    sides: list[SideConfig]
    objectives: list[ObjectiveConfig] = []
    victory_conditions: list[VictoryConditionConfig] = []
    reinforcements: list[ReinforcementConfig] = []
    initial_ieds: list[InitialIEDConfig] = []  # Phase 101 — pre-emplaced IEDs/HBIEDs
    scripted_events: list[ScriptedEventConfig] = []  # Phase 101 — timed scripted events
    deployment: DeploymentConfig = DeploymentConfig()  # Phase 104 — deployment modes
    calibration_overrides: CalibrationSchema = CalibrationSchema()
    escalation_config: dict[str, Any] | None = None
    ew_config: dict[str, Any] | None = None
    space_config: SpaceConfig | None = None
    cbrn_config: CBRNScenarioConfig | None = None
    school_config: SchoolScenarioConfig | None = None
    commander_config: CommanderScenarioConfig | None = None
    dew_config: dict[str, Any] | None = None
    behavior_rules: dict[str, Any] = {}
    indirect_fire: IndirectFireScenarioConfig = Field(
        default_factory=IndirectFireScenarioConfig,
    )
    logistics: LogisticsConfig = Field(default_factory=LogisticsConfig)
    communications: CommunicationsScenarioConfig = Field(
        default_factory=CommunicationsScenarioConfig,
    )
    population: PopulationScenarioConfig | None = None
    unconventional: UnconventionalScenarioConfig = Field(
        default_factory=UnconventionalScenarioConfig,
    )

    @field_validator("escalation_config", "dew_config")
    @classmethod
    def _reject_retired_switches(
        cls,
        value: dict[str, Any] | None,
        info: ValidationInfo,
    ) -> dict[str, Any] | None:
        if value is not None:
            keys = ("enable_escalation",) if info.field_name == "escalation_config" else ("enable_dew", "enable_laser")
            for key in keys:
                if key in value:
                    raise ValueError(f"Declaration rejected: {info.field_name}.{key} is not an on/off switch.")
            if info.field_name == "escalation_config":
                from stochastic_warfare.escalation.ladder import EscalationLadderConfig

                EscalationLadderConfig.model_validate(value)
            elif info.field_name == "dew_config":
                from stochastic_warfare.combat.directed_energy import DEWConfig

                DEWConfig.model_validate(value)
        return value

    def resolved_escalation_config(self) -> EscalationLadderConfig | None:
        """Return the strict typed ``EscalationLadderConfig`` when enabled, else ``None``."""
        if self.escalation_config is None:
            return None
        from stochastic_warfare.escalation.ladder import EscalationLadderConfig

        return EscalationLadderConfig.model_validate(self.escalation_config)

    def resolved_dew_config(self) -> DEWConfig | None:
        """Return the strict typed ``DEWConfig`` when enabled, else ``None``."""
        if self.dew_config is None:
            return None
        from stochastic_warfare.combat.directed_energy import DEWConfig

        return DEWConfig.model_validate(self.dew_config)

    @field_validator("victory_conditions")
    @classmethod
    def _require_executable_conditions(
        cls,
        conditions: list[VictoryConditionConfig],
    ) -> list[VictoryConditionConfig]:
        for condition in conditions:
            if condition.type in {"ceasefire", "armistice"}:
                raise ValueError(f"Unsupported terminal condition: {condition.type} is a marker only")
        return conditions

    @field_validator("date", mode="before")
    @classmethod
    def _strict_date(cls, value: Any) -> str:
        if type(value) is not str or not value or value != value.strip():
            raise ValueError("date must be a non-empty trimmed strict string")
        return value

    @field_validator("calibration_overrides", mode="before")
    @classmethod
    def _strict_calibration_overrides(
        cls,
        value: Any,
    ) -> CalibrationSchema:
        if isinstance(value, CalibrationSchema):
            return value
        return CalibrationSchema.model_validate(value, strict=True)

    @field_validator("sides")
    @classmethod
    def _at_least_two_sides(cls, v: list[SideConfig]) -> list[SideConfig]:
        if len(v) < 2:
            raise ValueError("campaign requires at least 2 sides")
        return v

    @field_validator("duration_hours", mode="before")
    @classmethod
    def _positive_duration(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                "duration_hours must be a finite positive number",
            )
        try:
            normalized = float(value)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "duration_hours must be a finite positive number",
            ) from exc
        if not math.isfinite(normalized) or normalized <= 0.0:
            raise ValueError(
                "duration_hours must be a finite positive number",
            )
        return normalized

    @field_validator("era", mode="before")
    @classmethod
    def _normalized_era_identifier(cls, value: Any) -> str:
        """Validate identity syntax; runtime boundaries resolve registry data."""
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("era must be a non-empty trimmed string")
        return value.lower()

    @field_validator("tick_duration_seconds", mode="before")
    @classmethod
    def _positive_uniform_duration(cls, value: Any) -> float | None:
        if value is None:
            return None
        return normalize_clock_duration_seconds(
            value,
            field_name="tick_duration_seconds",
        )

    @model_validator(mode="before")
    @classmethod
    def _reject_misplaced_feature_gate(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            if "disabled_modules" in data:
                raise ValueError(
                    "disabled_modules belongs to the registered era configuration, not the scenario root",
                )
            if "cbrn" in data:
                raise ValueError(
                    "bare 'cbrn' scenario root key is unsupported; use typed 'cbrn_config'",
                )
            medical_typos = sorted(key for key in data if _looks_like_medical_key(key))
            if medical_typos:
                raise ValueError(
                    f"Misplaced scenario medical field(s) {medical_typos!r}; "
                    "declare medical lifecycle topology under 'logistics.medical'",
                )
            logistics_typos = sorted(key for key in data if _looks_like_logistics_key(key))
            if logistics_typos:
                raise ValueError(
                    f"Unknown scenario logistics field(s): {logistics_typos!r}",
                )
            indirect_fire_typos = sorted(key for key in data if _looks_like_indirect_fire_key(key))
            if indirect_fire_typos:
                raise ValueError(
                    f"Unknown or misplaced scenario indirect-fire field(s): {indirect_fire_typos!r}",
                )
            comms_typos = sorted(key for key in data if _looks_like_communications_key(key))
            if comms_typos:
                raise ValueError(
                    f"Unknown or misplaced scenario communications field(s): {comms_typos!r}",
                )
            pop_typos = sorted(key for key in data if _looks_like_population_key(key))
            if pop_typos:
                raise ValueError(
                    f"Misplaced scenario population field(s) {pop_typos!r}; "
                    "declare population density and zones under typed 'population'",
                )
            conceal_typos = sorted(key for key in data if _looks_like_concealment_key(key))
            if conceal_typos:
                raise ValueError(
                    f"Misplaced scenario unconventional/concealment field(s) {conceal_typos!r}; "
                    "declare guerrilla concealment under 'unconventional.concealment'",
                )
            indirect_fire = data.get("indirect_fire")
            declared_missions = (
                indirect_fire.get("time_on_target_missions") if isinstance(indirect_fire, Mapping) else None
            )
            if declared_missions:
                cadence = data.get("tick_duration_seconds")
                if (
                    isinstance(cadence, bool)
                    or not isinstance(cadence, (int, float))
                    or not math.isfinite(float(cadence))
                    or float(cadence) <= 0.0
                    or not float(cadence).is_integer()
                ):
                    raise ValueError(
                        "declared time-on-target missions require a finite positive whole-second tick_duration_seconds",
                    )
        return data

    @model_validator(mode="after")
    def _validate_side_references(self) -> CampaignScenarioConfig:
        side_names = [side.side for side in self.sides]
        if len(side_names) != len(set(side_names)):
            raise ValueError("scenario side names must be unique")
        known_sides = set(side_names)
        commander_profiles = [side.commander_profile for side in self.sides]
        populated_profiles = [profile_id for profile_id in commander_profiles if profile_id]
        if populated_profiles and len(populated_profiles) != len(self.sides):
            raise ValueError(
                "commander profiles must be populated for every side or omitted for every side",
            )
        if self.commander_config is not None and not populated_profiles:
            raise ValueError(
                "commander_config requires canonical commander_profile values on every side",
            )
        if self.space_config is not None:
            space_config = self.space_config
            if space_config.enable_space and not space_config.constellation_ids:
                raise ValueError(
                    "space_config.enable_space requires at least one explicit constellation_id",
                )
            for asset in space_config.asat_assets:
                if asset.side not in known_sides:
                    raise ValueError(
                        f"ASAT asset {asset.asset_id!r} references unknown scenario side {asset.side!r}",
                    )
            maximum_time_s = self.duration_hours * 3600.0
            for order in space_config.asat_orders:
                if order.execute_at_s > maximum_time_s:
                    raise ValueError(
                        f"ASAT order {order.order_id!r} execute_at_s "
                        f"{order.execute_at_s} exceeds scenario duration "
                        f"{maximum_time_s}",
                    )
            theater_updates: dict[str, float] = {}
            if space_config.theater_lat is None:
                theater_updates["theater_lat"] = self.latitude
            if space_config.theater_lon is None:
                theater_updates["theater_lon"] = self.longitude
            if theater_updates:
                self.space_config = SpaceConfig.model_validate(
                    {
                        **space_config.model_dump(mode="python"),
                        **theater_updates,
                    },
                )
                space_config = self.space_config
            if space_config.imint_fusion_constellation_ids and not self.calibration_overrides.enable_space_effects:
                raise ValueError(
                    "space_config.imint_fusion_constellation_ids requires "
                    "calibration_overrides.enable_space_effects=true",
                )
        if self.cbrn_config is not None:
            cbrn_cfg = self.cbrn_config
            for asset in cbrn_cfg.delivery_assets:
                if asset.owner_side not in known_sides:
                    raise ValueError(
                        f"CBRN delivery asset {asset.asset_id!r} references "
                        f"unknown scenario side {asset.owner_side!r}",
                    )
            maximum_time_s = self.duration_hours * 3600.0
            for action in cbrn_cfg.scheduled_actions:
                if action.time_s > maximum_time_s:
                    raise ValueError(
                        f"CBRN scheduled action {action.action_id!r} time_s "
                        f"{action.time_s} exceeds scenario duration "
                        f"{maximum_time_s}",
                    )
                target_e, target_n = action.target_position[0], action.target_position[1]
                if not (0.0 <= target_e <= self.terrain.width_m and 0.0 <= target_n <= self.terrain.height_m):
                    raise ValueError(
                        f"CBRN scheduled action {action.action_id!r} target_position "
                        f"{action.target_position!r} is outside terrain bounds "
                        f"[0, {self.terrain.width_m}] x [0, {self.terrain.height_m}]",
                    )
        for index, reinforcement in enumerate(self.reinforcements):
            if reinforcement.side not in known_sides:
                raise ValueError(
                    f"reinforcement {index} references unknown side {reinforcement.side!r}",
                )

        depots_by_id: dict[str, str] = {}
        declared_unit_types: dict[str, set[str]] = {
            side.side: {unit.unit_type for unit in side.units} for side in self.sides
        }
        for reinforcement in self.reinforcements:
            declared_unit_types[reinforcement.side].update(unit.unit_type for unit in reinforcement.units)
        for side in self.sides:
            for depot in side.depots:
                if depot.depot_id in depots_by_id:
                    raise ValueError(
                        f"depot_id {depot.depot_id!r} must be globally unique",
                    )
                depots_by_id[depot.depot_id] = side.side
                if self.logistics.enabled and (
                    depot.depot_type is None or depot.condition is None or depot.initial_inventory is None
                ):
                    raise ValueError(
                        f"enabled logistics depot {depot.depot_id!r} requires "
                        "explicit depot_type, condition, and initial_inventory",
                    )

        profile_keys = {(profile.side, profile.unit_type) for profile in self.logistics.unit_profiles}
        for side, unit_type in sorted(profile_keys):
            if side not in known_sides:
                raise ValueError(
                    f"logistics profile references unknown side {side!r}",
                )
            if unit_type not in declared_unit_types[side]:
                raise ValueError(
                    f"logistics profile references an undeclared unit type {side!r}/{unit_type!r}",
                )
        if self.logistics.enabled:
            expected_profiles = {
                (side, unit_type) for side, unit_types in declared_unit_types.items() for unit_type in unit_types
            }
            missing_profiles = sorted(expected_profiles - profile_keys)
            if missing_profiles:
                raise ValueError(
                    "enabled logistics requires profiles for every initial "
                    "and reinforcement unit type; missing "
                    f"{missing_profiles!r}",
                )

        expanded_template_keys: set[tuple[str, str]] = set()
        for route in self.logistics.route_templates:
            depot_side = depots_by_id.get(route.depot_id)
            if depot_side is None:
                raise ValueError(
                    f"route {route.route_id!r} references unknown depot {route.depot_id!r}",
                )
            if depot_side != route.side:
                raise ValueError(
                    f"route {route.route_id!r} crosses scenario sides",
                )
            for unit_type in route.unit_types:
                if (route.side, unit_type) not in profile_keys:
                    raise ValueError(
                        f"route {route.route_id!r} references unit type "
                        f"without a matching profile: "
                        f"{route.side!r}/{unit_type!r}",
                    )
                key = (route.depot_id, unit_type)
                if key in expanded_template_keys:
                    raise ValueError(
                        f"parallel route templates for the same depot and unit type are unsupported: {key!r}",
                    )
                expanded_template_keys.add(key)

        medical_cfg = self.logistics.medical
        for facility in medical_cfg.facilities:
            if facility.side not in known_sides:
                raise ValueError(
                    f"medical facility {facility.facility_id!r} references "
                    f"unknown side {facility.side!r}",
                )
            depot_side = depots_by_id.get(facility.supply_depot_id)
            if depot_side is None:
                raise ValueError(
                    f"medical facility {facility.facility_id!r} references "
                    f"unknown supply depot {facility.supply_depot_id!r}",
                )
            if depot_side != facility.side:
                raise ValueError(
                    f"medical facility {facility.facility_id!r} supply depot "
                    f"{facility.supply_depot_id!r} belongs to side {depot_side!r}, "
                    f"expected {facility.side!r}",
                )
            fac_e, fac_n = facility.position[0], facility.position[1]
            if not (0.0 <= fac_e <= self.terrain.width_m and 0.0 <= fac_n <= self.terrain.height_m):
                raise ValueError(
                    f"medical facility {facility.facility_id!r} position "
                    f"{facility.position!r} is outside terrain bounds "
                    f"[0, {self.terrain.width_m}] x [0, {self.terrain.height_m}]",
                )
        for asset in medical_cfg.evacuation_assets:
            if asset.side not in known_sides:
                raise ValueError(
                    f"evacuation asset {asset.asset_id!r} references "
                    f"unknown side {asset.side!r}",
                )
        for route in medical_cfg.evacuation_routes:
            if route.side not in known_sides:
                raise ValueError(
                    f"evacuation route {route.route_id!r} references "
                    f"unknown side {route.side!r}",
                )
            if route.unit_types is not None:
                for unit_type in route.unit_types:
                    if unit_type not in declared_unit_types[route.side]:
                        raise ValueError(
                            f"evacuation route {route.route_id!r} references "
                            f"undeclared unit type {route.side!r}/{unit_type!r}",
                        )

        missions = self.indirect_fire.time_on_target_missions
        if missions:
            cadence = self.tick_duration_seconds
            if (
                isinstance(cadence, bool)
                or not isinstance(cadence, (int, float))
                or not math.isfinite(float(cadence))
                or float(cadence) <= 0.0
                or not float(cadence).is_integer()
            ):
                raise ValueError(
                    "declared time-on-target missions require a finite positive whole-second tick_duration_seconds",
                )
            cadence_seconds = int(cadence)
            duration_seconds = self.duration_hours * 3600.0
            for mission in missions:
                if mission.impact_time_s > duration_seconds:
                    raise ValueError(
                        f"time-on-target mission {mission.mission_id!r} "
                        f"impact_time_s {mission.impact_time_s:g} exceeds "
                        f"scenario duration {duration_seconds:g}",
                    )
                if int(mission.impact_time_s) % cadence_seconds:
                    raise ValueError(
                        f"time-on-target mission {mission.mission_id!r} "
                        "impact time is not aligned to "
                        "tick_duration_seconds",
                    )
                for battery in mission.batteries:
                    fire_time_s = mission.impact_time_s - battery.time_of_flight_s
                    if int(fire_time_s) % cadence_seconds:
                        raise ValueError(
                            f"time-on-target mission {mission.mission_id!r} "
                            f"battery {battery.unit_id!r} fire time is not "
                            "aligned to tick_duration_seconds",
                        )

        for assignment in self.communications.unit_assignments:
            if assignment.side not in known_sides:
                raise ValueError(
                    f"communications unit_assignment {assignment.unit_id!r} references unknown side {assignment.side!r}",
                )
        for link in self.communications.links:
            if link.side not in known_sides:
                raise ValueError(
                    f"communications link {link.link_id!r} references unknown side {link.side!r}",
                )
        for net in self.communications.nets:
            if net.side not in known_sides:
                raise ValueError(
                    f"communications net {net.net_id!r} references unknown side {net.side!r}",
                )

        if self.population is not None:
            for zone in self.population.zones:
                if zone.sympathetic_side is not None and zone.sympathetic_side not in known_sides:
                    raise ValueError(
                        f"population zone {zone.zone_id!r} sympathetic_side "
                        f"{zone.sympathetic_side!r} references unknown scenario side",
                    )
                if zone.center is not None:
                    cx, cy = zone.center
                    if not (0.0 <= cx <= self.terrain.width_m and 0.0 <= cy <= self.terrain.height_m):
                        raise ValueError(
                            f"population zone {zone.zone_id!r} center {zone.center!r} "
                            f"is outside terrain bounds [0, {self.terrain.width_m}] x [0, {self.terrain.height_m}]",
                        )
                elif zone.boundary is not None:
                    for v_idx, (vx, vy) in enumerate(zone.boundary):
                        if not (0.0 <= vx <= self.terrain.width_m and 0.0 <= vy <= self.terrain.height_m):
                            raise ValueError(
                                f"population zone {zone.zone_id!r} boundary[{v_idx}] ({vx}, {vy}) "
                                f"is outside terrain bounds [0, {self.terrain.width_m}] x [0, {self.terrain.height_m}]",
                            )

        if self.unconventional.concealment.enabled:
            if not self.calibration_overrides.enable_unconventional_warfare:
                raise ValueError(
                    "unconventional.concealment.enabled=true requires "
                    "calibration_overrides.enable_unconventional_warfare=true",
                )
            if self.population is None:
                raise ValueError(
                    "unconventional.concealment.enabled=true requires an explicit "
                    "scenario 'population' density configuration; missing population "
                    "layers cannot be fabricated",
                )

        if self.scripted_events:
            duration_seconds = self.duration_hours * 3600.0
            seen_action_ids: set[str] = set()
            seen_hbied_indices: set[int] = set()
            seen_hbied_ids: set[str] = set()
            seen_semantic_targets: set[tuple[Any, ...]] = set()
            prev_order_key: tuple[float, str, str] | None = None
            for action in self.scripted_events:
                if action.time_s > duration_seconds:
                    raise ValueError(
                        f"scripted action {action.action_id!r} time_s "
                        f"{action.time_s:g} exceeds scenario duration "
                        f"{duration_seconds:g}",
                    )
                if action.action_id in seen_action_ids:
                    raise ValueError(
                        f"duplicate scripted action_id {action.action_id!r}",
                    )
                seen_action_ids.add(action.action_id)
                order_key = canonical_scripted_action_key(action)
                if prev_order_key is not None and order_key <= prev_order_key:
                    raise ValueError(
                        "scripted_events must be in canonical order "
                        "(time_s, event_type, action_id) with unique identity",
                    )
                prev_order_key = order_key

                if isinstance(action, HBIEDDetonationActionConfig):
                    if action.obstacle_index is not None:
                        if not (0 <= action.obstacle_index < len(self.initial_ieds)):
                            raise ValueError(
                                f"hbied_detonation {action.action_id!r} "
                                f"obstacle_index {action.obstacle_index} is out of "
                                f"range for {len(self.initial_ieds)} initial_ieds",
                            )
                        target_ied = self.initial_ieds[action.obstacle_index]
                        if target_ied.subtype != "hbied":
                            raise ValueError(
                                f"hbied_detonation {action.action_id!r} "
                                f"obstacle_index {action.obstacle_index} targets "
                                f"subtype {target_ied.subtype!r}, expected 'hbied'",
                            )
                        if action.obstacle_index in seen_hbied_indices:
                            raise ValueError(
                                f"duplicate hbied_detonation targeting "
                                f"obstacle_index {action.obstacle_index}",
                            )
                        seen_hbied_indices.add(action.obstacle_index)
                    elif action.obstacle_id is not None:
                        if action.obstacle_id in seen_hbied_ids:
                            raise ValueError(
                                f"duplicate hbied_detonation targeting "
                                f"obstacle_id {action.obstacle_id!r}",
                            )
                        seen_hbied_ids.add(action.obstacle_id)
                elif isinstance(action, (UnitTeleportActionConfig, CasualtyPulseActionConfig)):
                    semantic_key = (action.time_s, action.event_type, action.unit_id)
                    if semantic_key in seen_semantic_targets:
                        raise ValueError(
                            f"duplicate scripted {action.event_type} targeting "
                            f"{action.unit_id!r} at t={action.time_s:g}s",
                        )
                    seen_semantic_targets.add(semantic_key)
                elif isinstance(action, WPFireZoneActionConfig):
                    center_3d = (
                        action.center[0],
                        action.center[1],
                        action.center[2] if len(action.center) == 3 else 0.0,
                    )
                    semantic_key = (
                        action.time_s,
                        action.event_type,
                        center_3d,
                    )
                    if semantic_key in seen_semantic_targets:
                        raise ValueError(
                            f"duplicate scripted wp_fire_zone targeting "
                            f"{action.center!r} at t={action.time_s:g}s",
                        )
                    seen_semantic_targets.add(semantic_key)
        return self


def _merge_config_patch(
    base: dict[str, Any],
    patch: Mapping[str, Any],
) -> None:
    """Recursively merge one sparse configuration patch into ``base``."""
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _merge_config_patch(base[key], value)
        else:
            base[key] = copy.deepcopy(value)


NON_RUNTIME_SCENARIO_ROOT_FIELDS = frozenset(
    {
        "ai_expectations",
        "blue_forces",
        "documented_outcomes",
        "id",
        "red_forces",
        "sources",
        "weather",
    },
)


def _validate_source_values(
    value: Any,
    *,
    path: str,
    require_string_keys: bool,
) -> None:
    """Reject nonfinite numbers everywhere and non-string keys before runtime JSON encoding."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(
                f"{path} must contain only finite numbers",
            )
        return
    if require_string_keys and isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(
            f"{path} must not contain binary byte values; encode text explicitly as str",
        )
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if require_string_keys and not isinstance(key, str):
                raise ValueError(f"{path}: runtime mapping keys must be strings; got {key!r}")
            _validate_source_values(
                nested,
                path=f"{path}.{key}",
                require_string_keys=require_string_keys,
            )
        return
    if isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            _validate_source_values(
                nested,
                path=f"{path}[{index}]",
                require_string_keys=require_string_keys,
            )


def parse_campaign_scenario_config(
    raw: Any,
) -> CampaignScenarioConfig:
    """Parse one strict runtime config while explicitly excluding metadata."""
    if not isinstance(raw, Mapping):
        raise ValueError("campaign scenario source must be a mapping")
    raw = normalize_campaign_start(raw)
    runtime_fields = set(CampaignScenarioConfig.model_fields)
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError(f"scenario: root field names must be strings; got {key!r}")
        _validate_source_values(value, path=f"scenario.{key}", require_string_keys=key in runtime_fields)
    unknown = sorted(
        set(raw) - runtime_fields - NON_RUNTIME_SCENARIO_ROOT_FIELDS,
    )
    if unknown:
        raise ValueError(
            f"unknown scenario root field(s): {unknown!r}",
        )
    normalized = {key: copy.deepcopy(value) for key, value in raw.items() if key in runtime_fields}
    return CampaignScenarioConfig.model_validate_json(
        json.dumps(
            normalized,
            allow_nan=False,
            separators=(",", ":"),
        ),
        strict=True,
        extra="forbid",
    )


def load_campaign_scenario_config(
    scenario_path: Path | None = None,
    calibration_overrides: Mapping[str, Any] | CalibrationSchema | None = None,
    *,
    source_config: CampaignScenarioConfig | None = None,
) -> CampaignScenarioConfig:
    """Load or revalidate one source and apply a sparse typed overlay."""
    if (scenario_path is None) == (source_config is None):
        raise ValueError(
            "Provide exactly one of scenario_path or source_config",
        )
    if source_config is None:
        with open(scenario_path, encoding="utf-8") as config_file:
            raw = load_campaign_yaml(config_file)
        config = parse_campaign_scenario_config(raw)
    else:
        # Python-mode keeps original mapping keys, including under untyped values.
        # Check them before validation can admit a config with a lossy JSON export.
        source = source_config.model_dump(mode="python")
        _validate_source_values(source, path="scenario", require_string_keys=True)
        config = CampaignScenarioConfig.model_validate(
            source,
            strict=True,
            extra="forbid",
        )
    if calibration_overrides is None:
        return config

    if isinstance(calibration_overrides, CalibrationSchema):
        patch = calibration_overrides.to_sparse_patch(mode="json")
    else:
        raw_patch = dict(calibration_overrides)
        dead_keys = sorted(
            set(raw_patch) & CalibrationSchema._DEAD_KEYS,
        )
        if dead_keys:
            raise ValueError(
                f"Unsupported dead calibration overrides: {dead_keys!r}",
            )
        patch = CalibrationSchema.model_validate(
            raw_patch,
            strict=True,
        ).to_sparse_patch(mode="json")

    scenario_sides = {side.side for side in config.sides}
    referenced_sides = set(patch.get("side_overrides", {}))
    referenced_sides.update(patch.get("defensive_sides", []))
    unknown_sides = sorted(referenced_sides - scenario_sides)
    if unknown_sides:
        raise ScenarioReferenceError(
            f"Calibration overrides reference unknown sides: {unknown_sides!r}",
        )

    merged = config.calibration_overrides.model_dump(mode="json")
    _merge_config_patch(merged, patch)
    config.calibration_overrides = CalibrationSchema.model_validate(
        merged,
        strict=True,
    )
    return config


def _doctrine_policy_index(
    assignments: tuple[DoctrineSideAssignment, ...],
) -> dict[str, str]:
    """Validate a typed ordered policy before creating an internal index."""
    sides = [assignment.side for assignment in assignments]
    if len(sides) != len(set(sides)):
        raise ValueError(
            f"Doctrine policy side IDs must be unique: {sides!r}",
        )
    return {assignment.side: assignment.school_id for assignment in assignments}


def parse_scenario_start_time(date_str: str) -> datetime:
    """Parse ISO date/datetime string into UTC-aware datetime."""
    if "T" in date_str:
        dt = datetime.fromisoformat(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    parts = date_str.split("-")
    return datetime(int(parts[0]), int(parts[1]), int(parts[2]), tzinfo=timezone.utc)
