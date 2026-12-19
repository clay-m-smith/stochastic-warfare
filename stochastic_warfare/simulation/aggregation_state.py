"""Strict staging, reconstruction, attrition, and owner helpers for aggregation.

All constituent unit-class reconstruction uses a fixed allowlist matching
``docs/specs/checkpoint-state.md`` and never imports classes dynamically.
Every staging, loadout-restoration, and proportional-attrition routine is
strictly deterministic and consumes zero RNG draws.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.equipment import EquipmentCategory
from stochastic_warfare.entities.personnel import (
    CrewRole,
    InjuryState,
    SkillLevel,
)
from stochastic_warfare.entities.unit_classes.aerial import (
    AerialUnit,
    AerialUnitType,
    AirPosture,
    FlightState,
)
from stochastic_warfare.entities.unit_classes.air_defense import (
    ADUnitType,
    AirDefenseUnit,
    RadarState,
)
from stochastic_warfare.entities.unit_classes.ground import (
    GroundUnit,
    GroundUnitType,
    Posture,
)
from stochastic_warfare.entities.unit_classes.naval import (
    NavalPosture,
    NavalUnit,
    NavalUnitType,
)
from stochastic_warfare.entities.unit_classes.support import (
    SupportUnit,
    SupportUnitType,
)
from stochastic_warfare.logistics.consumption import (
    ActivityLevel,
    parse_demand_regime_key,
)
from stochastic_warfare.logistics.maintenance import (
    MaintenanceEngine,
    MaintenanceRestorePlan,
    MaintenanceStatus,
    maintenance_priority_for,
)
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.simulation.loadouts import (
    EquipmentResolution,
    RuntimeLoadoutBuilder,
    RuntimeLoadouts,
    SensorAttachment,
    WeaponAttachment,
)
from stochastic_warfare.simulation.movement_diagnostics import (
    MovementDiagnostics,
    MovementDiagnosticsRestorePlan,
    MovementReason,
)

# Fixed unit-class allowlist matching docs/specs/checkpoint-state.md.
# Never dynamically import classes from serialized snapshot discriminators.
ALLOWED_AGGREGATION_UNIT_CLASSES: Mapping[str, type[Unit]] = MappingProxyType({
    "Unit": Unit,
    "GroundUnit": GroundUnit,
    "AerialUnit": AerialUnit,
    "NavalUnit": NavalUnit,
    "AirDefenseUnit": AirDefenseUnit,
    "SupportUnit": SupportUnit,
})

_BASE_UNIT_STATE_KEYS = frozenset({
    "entity_id",
    "position",
    "unit_class",
    "name",
    "unit_type",
    "side",
    "domain",
    "status",
    "heading",
    "speed",
    "max_speed",
    "training_level",
    "weight_tons",
    "personnel",
    "equipment",
})
_UNIT_CLASS_STATE_KEYS: Mapping[str, frozenset[str]] = MappingProxyType({
    "Unit": _BASE_UNIT_STATE_KEYS,
    "GroundUnit": _BASE_UNIT_STATE_KEYS | frozenset({
        "ground_type",
        "posture",
        "mounted",
        "dug_in_time",
        "armor_front",
        "armor_side",
        "armor_type",
        "fuel_remaining",
    }),
    "AerialUnit": _BASE_UNIT_STATE_KEYS | frozenset({
        "aerial_type",
        "flight_state",
        "air_posture",
        "altitude",
        "fuel_remaining",
        "service_ceiling",
        "data_link_range",
        "data_link_active",
        "loiter_time_remaining",
    }),
    "NavalUnit": _BASE_UNIT_STATE_KEYS | frozenset({
        "naval_type",
        "hull_integrity",
        "draft",
        "displacement",
        "fuel_capacity",
        "fuel_remaining",
        "naval_posture",
        "depth",
        "max_depth",
        "noise_signature_base",
        "is_submarine",
    }),
    "AirDefenseUnit": _BASE_UNIT_STATE_KEYS | frozenset({
        "ad_type",
        "radar_state",
        "min_engagement_altitude",
        "max_engagement_altitude",
        "max_engagement_range",
        "ready_missiles",
        "reload_time",
    }),
    "SupportUnit": _BASE_UNIT_STATE_KEYS | frozenset({
        "support_type",
        "cargo_capacity_tons",
        "cargo_current_tons",
    }),
})

_PERSONNEL_STATE_KEYS = frozenset({
    "member_id",
    "role",
    "skill",
    "experience",
    "injury",
    "fatigue",
})
_EQUIPMENT_STATE_KEYS = frozenset({
    "equipment_id",
    "name",
    "category",
    "condition",
    "reliability",
    "operational",
    "weight_kg",
    "temperature_range",
})
_WEAPON_STATE_KEYS = frozenset({
    "weapon_id",
    "ammo_state",
    "rounds_since_maintenance",
    "equipment_condition",
    "equipment_operational",
    "last_fire_time_s",
})
_AMMO_STATE_KEYS = frozenset({
    "rounds_by_type",
    "missiles",
    "total_rounds_fired",
})
_MISSILE_STATE_KEYS = frozenset({
    "missile_id",
    "ammo_id",
    "status",
    "ready_time",
})
_ALLOWED_MISSILE_STATUSES = frozenset({"ready", "launched", "expended"})
_SENSOR_STATE_KEYS = frozenset({
    "sensor_id",
    "equipment_condition",
    "equipment_operational",
})
_SUPPLY_BASE_KEYS = frozenset({"items", "max_supplies"})
_SUPPLY_LOGISTICS_KEYS = frozenset({
    "eligible_from_seconds",
    "last_accounted_seconds",
    "interval_activity_seconds",
    "interval_inactive_seconds",
    "last_observed_position",
    "last_boundary_position",
    "route_conditions",
})
_ATTRITION_STATE_KEYS = frozenset({
    "personnel_loss_fraction",
    "equipment_degradation_fraction",
    "ammo_expenditure_fraction",
    "supply_loss_fraction",
})
_SUPPLY_STATE_WEIGHTS: Mapping[int, float] = MappingProxyType({
    int(SupplyClass.CLASS_I): 1.0,
    int(SupplyClass.CLASS_III): 2.0,
    int(SupplyClass.CLASS_IIIA): 2.0,
    int(SupplyClass.CLASS_V): 3.0,
    int(SupplyClass.CLASS_VIII): 1.0,
    int(SupplyClass.CLASS_IX): 1.0,
})

# Owners explicitly coordinated by the REM-016 aggregation transaction.
COORDINATED_AGGREGATION_OWNER_NAMES = frozenset({
    "aggregation_engine",
    "rout_engine",
    "tactical_targeting",
    "loadout_builder",
    "force_builder",
    "stockpile_manager",
    "supply_network_engine",
    "logistics_runtime",
    "maintenance_engine",
    "movement_diagnostics",
    "fog_of_war",
    "detection_engine",
})

# Global / environment / stateless combat resolvers that hold no per-unit
# roster ownership keyed by aggregated constituent IDs.
GLOBAL_AGGREGATION_COMPATIBLE_OWNER_NAMES = frozenset({
    "weather_engine",
    "time_of_day_engine",
    "seasons_engine",
    "sea_state_engine",
    "obscurants_engine",
    "underwater_acoustics_engine",
    "conditions_engine",
    "los_engine",
    "movement_engine",
    "engagement_engine",
    "suppression_engine",
    "air_combat_engine",
    "air_ground_engine",
    "air_defense_engine",
    "missile_engine",
    "missile_defense_engine",
    "naval_surface_engine",
    "naval_subsurface_engine",
    "naval_gunfire_support_engine",
    "mine_warfare_engine",
    "consumption_engine",
    "assessor",
    "decision_engine",
    "disruption_engine",
    "engineering_engine",
    "stratagem_engine",
    "iads_engine",
    "collateral_engine",
    "trench_engine",
    "barrage_engine",
    "gas_warfare_engine",
    "volley_fire_engine",
    "melee_engine",
    "cavalry_engine",
    "formation_napoleonic_engine",
    "courier_engine",
    "foraging_engine",
    "archery_engine",
    "siege_engine",
    "formation_ancient_engine",
    "naval_oar_engine",
    "visual_signals_engine",
    "naval_gunnery_engine",
    "convoy_engine",
    "strategic_bombing_engine",
    "escalation_engine",
    "political_engine",
    "consequence_engine",
    "insurgency_engine",
    "sof_engine",
    "war_termination_engine",
    "incendiary_engine",
    "uxo_engine",
    "dew_engine",
    "population_manager",
})

# Optional suites that remain explicitly unsupported with aggregation.
ALWAYS_UNSUPPORTED_AGGREGATION_OWNER_NAMES = frozenset({
    "commander_engine",
    "school_registry",
    "cbrn_engine",
    "space_engine",
    "ew_engine",
    "eccm_engine",
    "sigint_engine",
    "ew_decoy_engine",
    "command_engine",
})

# Production-instantiated per-unit C2/optional owners that are safe only while
# empty of per-unit state; populated state rejects atomically before mutation.
EMPTY_ONLY_AGGREGATION_OWNER_NAMES = frozenset({
    "ato_engine",
    "roe_engine",
    "order_execution",
    "order_propagation",
    "ooda_engine",
    "planning_engine",
    "comms_engine",
    "medical_engine",
    "prisoner_engine",
    "adaptation_engine",
    "indirect_fire_engine",
    "carrier_ops_engine",
    "unconventional_engine",
})

_KNOWN_AGGREGATION_OWNER_NAMES = (
    COORDINATED_AGGREGATION_OWNER_NAMES
    | GLOBAL_AGGREGATION_COMPATIBLE_OWNER_NAMES
    | ALWAYS_UNSUPPORTED_AGGREGATION_OWNER_NAMES
    | EMPTY_ONLY_AGGREGATION_OWNER_NAMES
)


# ---------------------------------------------------------------------------
# Strict value / numeric helpers
# ---------------------------------------------------------------------------


def state_values_equal(left: Any, right: Any) -> bool:
    """Compare state strictly while accepting JSON list/tuple representation."""
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            state_values_equal(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            state_values_equal(left[key], right[key])
            for key in left
        )
    return bool(left == right)


def reject_nonfinite_state(value: Any, *, path: str) -> None:
    """Reject non-finite numbers anywhere in an aggregation checkpoint."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain only finite numbers")
        return
    if isinstance(value, dict):
        for key, nested in value.items():
            reject_nonfinite_state(nested, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            reject_nonfinite_state(nested, path=f"{path}[{index}]")


def strict_non_negative_int(value: Any, *, label: str) -> int:
    """Return one strict non-negative integer or reject the checkpoint."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative strict integer")
    return value


def strict_enum_int(value: Any, enum_cls: type[Any], *, label: str) -> int:
    """Validate a strict integer enum value without accepting booleans."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a strict integer")
    try:
        enum_cls(value)
    except ValueError as exc:
        raise ValueError(f"{label} has unknown enum value {value!r}") from exc
    return value


def strict_bool(value: Any, *, label: str) -> bool:
    """Validate a strict boolean without accepting integers."""
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict boolean")
    return value


def strict_finite_number(
    value: Any,
    *,
    label: str,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    """Return one finite number satisfying the declared closed bounds."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
    ):
        raise ValueError(f"{label} must be a finite number")
    parsed = float(value)
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{label} must be at least {minimum:g}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{label} must be at most {maximum:g}")
    return parsed


def unit_side_str(unit: Unit) -> str:
    """Return one canonical plain-str side identifier for a runtime unit."""
    side = unit.side
    return str(side.value) if hasattr(side, "value") else str(side)


# ---------------------------------------------------------------------------
# Attrition state & deterministic allocation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AggregationAttrition:
    """Cumulative deterministic attrition fractions applied while aggregated."""

    personnel_loss_fraction: float = 0.0
    equipment_degradation_fraction: float = 0.0
    ammo_expenditure_fraction: float = 0.0
    supply_loss_fraction: float = 0.0

    def __post_init__(self) -> None:
        for field_name in _ATTRITION_STATE_KEYS:
            value = strict_finite_number(
                getattr(self, field_name),
                label=f"aggregation attrition {field_name}",
                minimum=0.0,
                maximum=1.0,
            )
            object.__setattr__(self, field_name, value)

    def is_zero(self) -> bool:
        return (
            self.personnel_loss_fraction == 0.0
            and self.equipment_degradation_fraction == 0.0
            and self.ammo_expenditure_fraction == 0.0
            and self.supply_loss_fraction == 0.0
        )

    def compose(
        self,
        *,
        personnel_loss_fraction: float = 0.0,
        equipment_degradation_fraction: float = 0.0,
        ammo_expenditure_fraction: float = 0.0,
        supply_loss_fraction: float = 0.0,
    ) -> AggregationAttrition:
        """Return multiplicative composition of prior and incremental losses."""
        step = AggregationAttrition(
            personnel_loss_fraction=personnel_loss_fraction,
            equipment_degradation_fraction=equipment_degradation_fraction,
            ammo_expenditure_fraction=ammo_expenditure_fraction,
            supply_loss_fraction=supply_loss_fraction,
        )
        return AggregationAttrition(
            personnel_loss_fraction=(
                1.0
                - (1.0 - self.personnel_loss_fraction)
                * (1.0 - step.personnel_loss_fraction)
            ),
            equipment_degradation_fraction=(
                1.0
                - (1.0 - self.equipment_degradation_fraction)
                * (1.0 - step.equipment_degradation_fraction)
            ),
            ammo_expenditure_fraction=(
                1.0
                - (1.0 - self.ammo_expenditure_fraction)
                * (1.0 - step.ammo_expenditure_fraction)
            ),
            supply_loss_fraction=(
                1.0
                - (1.0 - self.supply_loss_fraction)
                * (1.0 - step.supply_loss_fraction)
            ),
        )

    def to_state(self) -> dict[str, float]:
        return {
            "personnel_loss_fraction": self.personnel_loss_fraction,
            "equipment_degradation_fraction": (
                self.equipment_degradation_fraction
            ),
            "ammo_expenditure_fraction": self.ammo_expenditure_fraction,
            "supply_loss_fraction": self.supply_loss_fraction,
        }

    @classmethod
    def from_state(cls, raw: Any) -> AggregationAttrition:
        if not isinstance(raw, dict) or set(raw) != _ATTRITION_STATE_KEYS:
            raise ValueError("Aggregate attrition has invalid key topology")
        return cls(
            personnel_loss_fraction=raw["personnel_loss_fraction"],
            equipment_degradation_fraction=raw["equipment_degradation_fraction"],
            ammo_expenditure_fraction=raw["ammo_expenditure_fraction"],
            supply_loss_fraction=raw["supply_loss_fraction"],
        )


def allocate_proportional_losses(
    capacities: Sequence[tuple[str, int]],
    loss_fraction: float,
) -> dict[str, int]:
    """Deterministically allocate integer losses via largest-remainder method.

    Total allocated losses equal ``round(sum(capacities) * loss_fraction)``,
    bounded by each unit's effective capacity, with ties broken by sorted
    ``entity_id``. Consumes zero RNG.
    """
    strict_finite_number(
        loss_fraction,
        label="proportional loss fraction",
        minimum=0.0,
        maximum=1.0,
    )
    ordered = sorted(capacities, key=lambda item: item[0])
    total_capacity = sum(cap for _, cap in ordered)
    if total_capacity <= 0 or loss_fraction == 0.0:
        return {unit_id: 0 for unit_id, _ in ordered}
    if loss_fraction == 1.0:
        return {unit_id: cap for unit_id, cap in ordered}

    target_total = min(total_capacity, int(round(total_capacity * loss_fraction)))
    floors: dict[str, int] = {}
    remainders: dict[str, float] = {}
    cap_by_id: dict[str, int] = {}
    for unit_id, cap in ordered:
        cap_by_id[unit_id] = cap
        quota = (target_total * cap) / total_capacity
        base = min(cap, int(math.floor(quota)))
        floors[unit_id] = base
        remainders[unit_id] = quota - base

    remaining = target_total - sum(floors.values())
    if remaining > 0:
        tie_order = sorted(
            (unit_id for unit_id, _ in ordered if floors[unit_id] < cap_by_id[unit_id]),
            key=lambda uid: (-remainders[uid], uid),
        )
        for unit_id in tie_order[:remaining]:
            floors[unit_id] += 1
    return floors


# ---------------------------------------------------------------------------
# Concrete unit snapshot staging & reconstruction
# ---------------------------------------------------------------------------


def _stage_personnel_list(raw_personnel: Any, *, unit_id: str) -> None:
    if not isinstance(raw_personnel, list):
        raise ValueError(
            f"Aggregate constituent {unit_id!r} personnel must be a list",
        )
    seen_members: set[str] = set()
    for index, member in enumerate(raw_personnel):
        if not isinstance(member, dict) or set(member) != _PERSONNEL_STATE_KEYS:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} personnel[{index}] has "
                "invalid key topology",
            )
        member_id = member["member_id"]
        if not isinstance(member_id, str) or not member_id:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} personnel[{index}] has "
                "an invalid member_id",
            )
        if member_id in seen_members:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} has duplicate personnel "
                f"member_id {member_id!r}",
            )
        seen_members.add(member_id)
        strict_enum_int(
            member["role"],
            CrewRole,
            label=f"aggregate constituent {unit_id!r} personnel[{index}].role",
        )
        strict_enum_int(
            member["skill"],
            SkillLevel,
            label=f"aggregate constituent {unit_id!r} personnel[{index}].skill",
        )
        strict_enum_int(
            member["injury"],
            InjuryState,
            label=f"aggregate constituent {unit_id!r} personnel[{index}].injury",
        )
        for numeric_field in ("experience", "fatigue"):
            strict_finite_number(
                member[numeric_field],
                label=(
                    f"aggregate constituent {unit_id!r} personnel[{index}] "
                    f"{numeric_field}"
                ),
                minimum=0.0,
                maximum=1.0,
            )


def _stage_equipment_list(raw_equipment: Any, *, unit_id: str) -> None:
    if not isinstance(raw_equipment, list):
        raise ValueError(
            f"Aggregate constituent {unit_id!r} equipment must be a list",
        )
    seen_equipment: set[str] = set()
    for index, item in enumerate(raw_equipment):
        if not isinstance(item, dict) or set(item) != _EQUIPMENT_STATE_KEYS:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} equipment[{index}] has "
                "invalid key topology",
            )
        eq_id = item["equipment_id"]
        if not isinstance(eq_id, str) or not eq_id or not eq_id.strip():
            raise ValueError(
                f"Aggregate constituent {unit_id!r} equipment[{index}] has "
                "an invalid equipment_id",
            )
        if eq_id in seen_equipment:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} has duplicate equipment_id "
                f"{eq_id!r}",
            )
        seen_equipment.add(eq_id)
        if not isinstance(item["name"], str):
            raise ValueError(
                f"Aggregate constituent {unit_id!r} equipment[{index}].name "
                "must be a string",
            )
        strict_enum_int(
            item["category"],
            EquipmentCategory,
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}].category"
            ),
        )
        strict_finite_number(
            item["condition"],
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}].condition"
            ),
            minimum=0.0,
            maximum=1.0,
        )
        strict_finite_number(
            item["reliability"],
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}].reliability"
            ),
            minimum=0.0,
            maximum=1.0,
        )
        strict_bool(
            item["operational"],
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}].operational"
            ),
        )
        strict_finite_number(
            item["weight_kg"],
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}].weight_kg"
            ),
            minimum=0.0,
        )
        temp_range = item["temperature_range"]
        if not isinstance(temp_range, (list, tuple)) or len(temp_range) != 2:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} equipment[{index}] "
                "temperature_range must have length 2",
            )
        t_min = strict_finite_number(
            temp_range[0],
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}] "
                "temperature_range[0]"
            ),
        )
        t_max = strict_finite_number(
            temp_range[1],
            label=(
                f"aggregate constituent {unit_id!r} equipment[{index}] "
                "temperature_range[1]"
            ),
        )
        if t_min > t_max:
            raise ValueError(
                f"Aggregate constituent {unit_id!r} equipment[{index}] "
                "temperature_range min exceeds max",
            )


def _validate_subclass_fields(
    raw_unit: Mapping[str, Any],
    *,
    unit_class_name: str,
    unit_id: str,
) -> None:
    prefix = f"aggregate constituent {unit_id!r}"
    if unit_class_name == "Unit":
        return
    if unit_class_name == "GroundUnit":
        strict_enum_int(
            raw_unit["ground_type"],
            GroundUnitType,
            label=f"{prefix}.ground_type",
        )
        strict_enum_int(
            raw_unit["posture"],
            Posture,
            label=f"{prefix}.posture",
        )
        strict_bool(raw_unit["mounted"], label=f"{prefix}.mounted")
        for field_name in ("dug_in_time", "armor_front", "armor_side"):
            strict_finite_number(
                raw_unit[field_name],
                label=f"{prefix}.{field_name}",
                minimum=0.0,
            )
        if not isinstance(raw_unit["armor_type"], str):
            raise ValueError(f"{prefix}.armor_type must be a string")
        strict_finite_number(
            raw_unit["fuel_remaining"],
            label=f"{prefix}.fuel_remaining",
            minimum=0.0,
            maximum=1.0,
        )
        return
    if unit_class_name == "AerialUnit":
        strict_enum_int(
            raw_unit["aerial_type"],
            AerialUnitType,
            label=f"{prefix}.aerial_type",
        )
        strict_enum_int(
            raw_unit["flight_state"],
            FlightState,
            label=f"{prefix}.flight_state",
        )
        strict_enum_int(
            raw_unit["air_posture"],
            AirPosture,
            label=f"{prefix}.air_posture",
        )
        for field_name in ("altitude", "service_ceiling", "loiter_time_remaining"):
            strict_finite_number(
                raw_unit[field_name],
                label=f"{prefix}.{field_name}",
                minimum=0.0,
            )
        strict_finite_number(
            raw_unit["fuel_remaining"],
            label=f"{prefix}.fuel_remaining",
            minimum=0.0,
            maximum=1.0,
        )
        if raw_unit["data_link_range"] is not None:
            strict_finite_number(
                raw_unit["data_link_range"],
                label=f"{prefix}.data_link_range",
                minimum=0.0,
            )
        strict_bool(
            raw_unit["data_link_active"],
            label=f"{prefix}.data_link_active",
        )
        return
    if unit_class_name == "NavalUnit":
        strict_enum_int(
            raw_unit["naval_type"],
            NavalUnitType,
            label=f"{prefix}.naval_type",
        )
        strict_enum_int(
            raw_unit["naval_posture"],
            NavalPosture,
            label=f"{prefix}.naval_posture",
        )
        for field_name in ("hull_integrity", "fuel_remaining"):
            strict_finite_number(
                raw_unit[field_name],
                label=f"{prefix}.{field_name}",
                minimum=0.0,
                maximum=1.0,
            )
        for field_name in (
            "draft",
            "displacement",
            "fuel_capacity",
            "depth",
            "max_depth",
            "noise_signature_base",
        ):
            strict_finite_number(
                raw_unit[field_name],
                label=f"{prefix}.{field_name}",
                minimum=0.0,
            )
        strict_bool(raw_unit["is_submarine"], label=f"{prefix}.is_submarine")
        return
    if unit_class_name == "AirDefenseUnit":
        strict_enum_int(
            raw_unit["ad_type"],
            ADUnitType,
            label=f"{prefix}.ad_type",
        )
        strict_enum_int(
            raw_unit["radar_state"],
            RadarState,
            label=f"{prefix}.radar_state",
        )
        for field_name in (
            "min_engagement_altitude",
            "max_engagement_altitude",
            "max_engagement_range",
            "reload_time",
        ):
            strict_finite_number(
                raw_unit[field_name],
                label=f"{prefix}.{field_name}",
                minimum=0.0,
            )
        strict_non_negative_int(
            raw_unit["ready_missiles"],
            label=f"{prefix}.ready_missiles",
        )
        return
    if unit_class_name == "SupportUnit":
        strict_enum_int(
            raw_unit["support_type"],
            SupportUnitType,
            label=f"{prefix}.support_type",
        )
        for field_name in ("cargo_capacity_tons", "cargo_current_tons"):
            strict_finite_number(
                raw_unit[field_name],
                label=f"{prefix}.{field_name}",
                minimum=0.0,
            )
        return
    raise ValueError(f"Unknown aggregation unit_class {unit_class_name!r}")


def stage_constituent_unit_state(
    raw_unit: Any,
    *,
    side: str,
) -> tuple[dict[str, Any], Unit]:
    """Strictly validate and stage one allowlisted concrete constituent unit."""
    if not isinstance(raw_unit, dict):
        raise ValueError("Aggregate constituent unit_state must be a mapping")
    reject_nonfinite_state(raw_unit, path="aggregation constituent")
    unit_id = raw_unit.get("entity_id")
    if not isinstance(unit_id, str) or not unit_id or not unit_id.strip():
        raise ValueError("Aggregate constituent ID must be a non-empty string")
    unit_class_name = raw_unit.get("unit_class")
    if (
        not isinstance(unit_class_name, str)
        or unit_class_name not in ALLOWED_AGGREGATION_UNIT_CLASSES
    ):
        raise ValueError(
            f"Unknown aggregation unit_class {unit_class_name!r} for "
            f"constituent {unit_id!r}",
        )
    expected_keys = _UNIT_CLASS_STATE_KEYS[unit_class_name]
    if set(raw_unit) != expected_keys:
        raise ValueError(
            f"Aggregate constituent {unit_id!r} ({unit_class_name}) has "
            "invalid key topology: "
            f"missing={sorted(expected_keys - set(raw_unit))!r}, "
            f"extra={sorted(set(raw_unit) - expected_keys)!r}",
        )
    declared_side = raw_unit.get("side")
    if not isinstance(declared_side, str) or declared_side != side:
        raise ValueError(
            f"Aggregate constituent {unit_id!r} side {declared_side!r} "
            f"disagrees with archive side {side!r}",
        )
    raw_position = raw_unit.get("position")
    if not isinstance(raw_position, (list, tuple)) or len(raw_position) != 3:
        raise ValueError(
            f"Aggregate constituent {unit_id!r} position is malformed",
        )
    for index, coordinate in enumerate(raw_position):
        strict_finite_number(
            coordinate,
            label=f"aggregate constituent {unit_id!r} position[{index}]",
        )
    for field_name in ("name", "unit_type", "side"):
        field_value = raw_unit.get(field_name)
        if not isinstance(field_value, str) or (
            field_name in {"unit_type", "side"} and not field_value
        ):
            raise ValueError(
                f"Aggregate constituent {unit_id!r} {field_name} must be a "
                "string",
            )
    strict_enum_int(
        raw_unit["domain"],
        Domain,
        label=f"aggregate constituent {unit_id!r}.domain",
    )
    strict_enum_int(
        raw_unit["status"],
        UnitStatus,
        label=f"aggregate constituent {unit_id!r}.status",
    )
    for field_name in (
        "heading",
        "speed",
        "max_speed",
        "training_level",
        "weight_tons",
    ):
        lower = 0.0 if field_name != "heading" else None
        upper = 1.0 if field_name == "training_level" else None
        strict_finite_number(
            raw_unit.get(field_name),
            label=f"aggregate constituent {unit_id!r} {field_name}",
            minimum=lower,
            maximum=upper,
        )
    _stage_personnel_list(raw_unit["personnel"], unit_id=unit_id)
    _stage_equipment_list(raw_unit["equipment"], unit_id=unit_id)
    _validate_subclass_fields(
        raw_unit,
        unit_class_name=unit_class_name,
        unit_id=unit_id,
    )

    normalized_raw = copy.deepcopy(raw_unit)
    normalized_raw["side"] = str(declared_side)
    unit_cls = ALLOWED_AGGREGATION_UNIT_CLASSES[unit_class_name]
    try:
        staged = unit_cls(entity_id=unit_id, position=Position(0.0, 0.0, 0.0))
        staged.set_state(copy.deepcopy(normalized_raw))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid aggregate constituent {unit_id!r}: {exc}",
        ) from exc
    canonical_state = staged.get_state()
    if not state_values_equal(normalized_raw, canonical_state):
        raise ValueError(
            f"Aggregate constituent {unit_id!r} does not round-trip canonically",
        )
    canonical_state["side"] = str(declared_side)
    return canonical_state, staged


def reconstruct_constituent_unit(unit_state: Mapping[str, Any]) -> Unit:
    """Reconstruct one concrete unit subclass via the fixed allowlist."""
    unit_class_name = unit_state.get("unit_class")
    if (
        not isinstance(unit_class_name, str)
        or unit_class_name not in ALLOWED_AGGREGATION_UNIT_CLASSES
    ):
        raise ValueError(
            f"Unknown aggregation unit_class {unit_class_name!r}",
        )
    unit_cls = ALLOWED_AGGREGATION_UNIT_CLASSES[unit_class_name]
    unit = unit_cls(
        entity_id=unit_state["entity_id"],
        position=Position(*unit_state["position"]),
    )
    unit.set_state(copy.deepcopy(dict(unit_state)))
    return unit


# ---------------------------------------------------------------------------
# Weapon, sensor, and supply snapshot staging
# ---------------------------------------------------------------------------


def stage_weapon_states(
    raw_weapon_states: Any,
    *,
    unit_id: str,
    equipment: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Strictly validate captured per-unit weapon instance states."""
    if not isinstance(raw_weapon_states, list):
        raise ValueError(
            f"Aggregate constituent {unit_id!r} weapon_states must be a list",
        )
    if raw_weapon_states and not equipment:
        raise ValueError(
            f"Aggregate constituent {unit_id!r} declares weapon_states "
            "without any equipment",
        )
    staged: list[dict[str, Any]] = []
    for index, raw_weapon in enumerate(raw_weapon_states):
        label = f"aggregate constituent {unit_id!r} weapon_states[{index}]"
        if not isinstance(raw_weapon, dict) or set(raw_weapon) != _WEAPON_STATE_KEYS:
            raise ValueError(f"{label} has invalid key topology")
        reject_nonfinite_state(raw_weapon, path=label)
        weapon_id = raw_weapon["weapon_id"]
        if not isinstance(weapon_id, str) or not weapon_id or not weapon_id.strip():
            raise ValueError(f"{label}.weapon_id must be a non-empty string")
        raw_ammo = raw_weapon["ammo_state"]
        if not isinstance(raw_ammo, dict) or set(raw_ammo) != _AMMO_STATE_KEYS:
            raise ValueError(f"{label}.ammo_state has invalid key topology")
        raw_rounds = raw_ammo["rounds_by_type"]
        if not isinstance(raw_rounds, dict):
            raise ValueError(f"{label}.ammo_state.rounds_by_type must be a mapping")
        for ammo_id, rounds in raw_rounds.items():
            if not isinstance(ammo_id, str) or not ammo_id or not ammo_id.strip():
                raise ValueError(
                    f"{label}.ammo_state.rounds_by_type has invalid ammo_id",
                )
            strict_non_negative_int(
                rounds,
                label=f"{label}.ammo_state.rounds_by_type[{ammo_id!r}]",
            )
        strict_non_negative_int(
            raw_ammo["total_rounds_fired"],
            label=f"{label}.ammo_state.total_rounds_fired",
        )
        raw_missiles = raw_ammo["missiles"]
        if not isinstance(raw_missiles, list):
            raise ValueError(f"{label}.ammo_state.missiles must be a list")
        seen_missiles: set[str] = set()
        for m_idx, raw_missile in enumerate(raw_missiles):
            m_label = f"{label}.ammo_state.missiles[{m_idx}]"
            if (
                not isinstance(raw_missile, dict)
                or set(raw_missile) != _MISSILE_STATE_KEYS
            ):
                raise ValueError(f"{m_label} has invalid key topology")
            missile_id = raw_missile["missile_id"]
            if (
                not isinstance(missile_id, str)
                or not missile_id
                or not missile_id.strip()
            ):
                raise ValueError(f"{m_label}.missile_id must be a non-empty string")
            if missile_id in seen_missiles:
                raise ValueError(f"{m_label} duplicates missile_id {missile_id!r}")
            seen_missiles.add(missile_id)
            m_ammo = raw_missile["ammo_id"]
            if not isinstance(m_ammo, str) or not m_ammo or not m_ammo.strip():
                raise ValueError(f"{m_label}.ammo_id must be a non-empty string")
            if raw_missile["status"] not in _ALLOWED_MISSILE_STATUSES:
                raise ValueError(
                    f"{m_label}.status {raw_missile['status']!r} is invalid",
                )
            strict_finite_number(
                raw_missile["ready_time"],
                label=f"{m_label}.ready_time",
                minimum=0.0,
            )
        strict_non_negative_int(
            raw_weapon["rounds_since_maintenance"],
            label=f"{label}.rounds_since_maintenance",
        )
        strict_finite_number(
            raw_weapon["equipment_condition"],
            label=f"{label}.equipment_condition",
            minimum=0.0,
            maximum=1.0,
        )
        strict_bool(
            raw_weapon["equipment_operational"],
            label=f"{label}.equipment_operational",
        )
        last_fire = raw_weapon["last_fire_time_s"]
        if last_fire is not None:
            strict_finite_number(
                last_fire,
                label=f"{label}.last_fire_time_s",
                minimum=0.0,
            )
        staged.append(copy.deepcopy(raw_weapon))
    return staged


def stage_sensor_states(
    raw_sensor_states: Any,
    *,
    unit_id: str,
    equipment: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Strictly validate captured per-unit sensor instance states."""
    if not isinstance(raw_sensor_states, list):
        raise ValueError(
            f"Aggregate constituent {unit_id!r} sensor_states must be a list",
        )
    if raw_sensor_states and not equipment:
        raise ValueError(
            f"Aggregate constituent {unit_id!r} declares sensor_states "
            "without any equipment",
        )
    staged: list[dict[str, Any]] = []
    for index, raw_sensor in enumerate(raw_sensor_states):
        label = f"aggregate constituent {unit_id!r} sensor_states[{index}]"
        if not isinstance(raw_sensor, dict) or set(raw_sensor) != _SENSOR_STATE_KEYS:
            raise ValueError(f"{label} has invalid key topology")
        reject_nonfinite_state(raw_sensor, path=label)
        sensor_id = raw_sensor["sensor_id"]
        if not isinstance(sensor_id, str) or not sensor_id or not sensor_id.strip():
            raise ValueError(f"{label}.sensor_id must be a non-empty string")
        strict_finite_number(
            raw_sensor["equipment_condition"],
            label=f"{label}.equipment_condition",
            minimum=0.0,
            maximum=1.0,
        )
        strict_bool(
            raw_sensor["equipment_operational"],
            label=f"{label}.equipment_operational",
        )
        staged.append(copy.deepcopy(raw_sensor))
    return staged


def _stage_supply_map(
    raw_map: Any,
    *,
    label: str,
    strictly_positive: bool,
) -> dict[str, dict[str, float]]:
    if not isinstance(raw_map, dict):
        raise ValueError(f"{label} must be a mapping")
    normalized: dict[str, dict[str, float]] = {}
    for raw_class, raw_items in raw_map.items():
        if not isinstance(raw_class, str):
            raise ValueError(f"{label} supply class keys must be strings")
        try:
            supply_class = int(raw_class)
            SupplyClass(supply_class)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{label} has invalid supply class {raw_class!r}",
            ) from exc
        if str(supply_class) != raw_class:
            raise ValueError(
                f"{label} supply class key {raw_class!r} is not canonical",
            )
        if not isinstance(raw_items, dict):
            raise ValueError(f"{label}[{raw_class!r}] must be a mapping")
        items: dict[str, float] = {}
        for item_id, raw_qty in raw_items.items():
            if not isinstance(item_id, str) or not item_id or not item_id.strip():
                raise ValueError(f"{label}[{raw_class!r}] has invalid item_id")
            qty = strict_finite_number(
                raw_qty,
                label=f"{label}[{raw_class!r}][{item_id!r}]",
                minimum=0.0,
            )
            if strictly_positive and qty <= 0.0:
                raise ValueError(
                    f"{label}[{raw_class!r}][{item_id!r}] must be strictly positive",
                )
            items[item_id] = qty
        normalized[raw_class] = {
            item_id: items[item_id] for item_id in sorted(items)
        }
    return {
        cls_key: normalized[cls_key]
        for cls_key in sorted(normalized, key=int)
    }


def stage_supply_inventory(
    raw_supply: Any,
    *,
    unit_id: str,
    unit_state: Mapping[str, Any] | None = None,
    weapon_states: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Strictly validate captured per-unit supply inventory + maxima."""
    if raw_supply is None:
        return None
    label = f"aggregate constituent {unit_id!r} supply_inventory"
    if not isinstance(raw_supply, dict):
        raise ValueError(f"{label} must be a mapping or null")
    keys = set(raw_supply)
    if keys not in (_SUPPLY_BASE_KEYS, _SUPPLY_BASE_KEYS | {"logistics_runtime"}):
        raise ValueError(f"{label} has invalid key topology")
    reject_nonfinite_state(raw_supply, path=label)
    items = _stage_supply_map(
        raw_supply["items"],
        label=f"{label}.items",
        strictly_positive=False,
    )
    max_supplies = _stage_supply_map(
        raw_supply["max_supplies"],
        label=f"{label}.max_supplies",
        strictly_positive=True,
    )
    if max_supplies:
        for cls_key, bucket in items.items():
            max_bucket = max_supplies.get(cls_key, {})
            for item_id, qty in bucket.items():
                maximum = max_bucket.get(item_id)
                if maximum is None:
                    if qty > 0.0:
                        raise ValueError(
                            f"{label} item {cls_key}/{item_id} exceeds missing maximum",
                        )
                    continue
                if qty > maximum:
                    raise ValueError(
                        f"{label} item {cls_key}/{item_id} quantity {qty} "
                        f"exceeds maximum {maximum}",
                    )
    result: dict[str, Any] = {
        "items": items,
        "max_supplies": max_supplies,
    }
    if "logistics_runtime" in raw_supply:
        raw_lr = raw_supply["logistics_runtime"]
        lr_label = f"{label}.logistics_runtime"
        if not isinstance(raw_lr, dict) or set(raw_lr) != _SUPPLY_LOGISTICS_KEYS:
            raise ValueError(f"{lr_label} has invalid key topology")
        eligible = strict_finite_number(
            raw_lr["eligible_from_seconds"],
            label=f"{lr_label}.eligible_from_seconds",
            minimum=0.0,
        )
        accounted = strict_finite_number(
            raw_lr["last_accounted_seconds"],
            label=f"{lr_label}.last_accounted_seconds",
            minimum=0.0,
        )
        if accounted + 1e-9 < eligible:
            raise ValueError(
                f"{lr_label}.last_accounted_seconds ({accounted}) precedes "
                f"eligible_from_seconds ({eligible})",
            )
        raw_activity = raw_lr["interval_activity_seconds"]
        if not isinstance(raw_activity, dict):
            raise ValueError(
                f"{lr_label}.interval_activity_seconds must be a mapping",
            )
        interval_activity: dict[str, float] = {}
        for regime_key, raw_duration in sorted(raw_activity.items()):
            parse_demand_regime_key(regime_key)
            duration = strict_finite_number(
                raw_duration,
                label=f"{lr_label}.interval_activity_seconds[{regime_key!r}]",
                minimum=0.0,
            )
            if duration <= 0.0:
                raise ValueError(
                    f"{lr_label}.interval_activity_seconds[{regime_key!r}] "
                    "must be strictly positive",
                )
            interval_activity[regime_key] = duration
        interval_inactive = strict_finite_number(
            raw_lr["interval_inactive_seconds"],
            label=f"{lr_label}.interval_inactive_seconds",
            minimum=0.0,
        )
        raw_observed = raw_lr["last_observed_position"]
        if not isinstance(raw_observed, (list, tuple)) or len(raw_observed) != 3:
            raise ValueError(f"{lr_label}.last_observed_position must have length 3")
        observed_pos = [
            strict_finite_number(
                coord,
                label=f"{lr_label}.last_observed_position[{i}]",
            )
            for i, coord in enumerate(raw_observed)
        ]
        raw_pos = raw_lr["last_boundary_position"]
        if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
            raise ValueError(f"{lr_label}.last_boundary_position must have length 3")
        pos = [
            strict_finite_number(
                coord,
                label=f"{lr_label}.last_boundary_position[{i}]",
            )
            for i, coord in enumerate(raw_pos)
        ]
        raw_routes = raw_lr["route_conditions"]
        if not isinstance(raw_routes, dict):
            raise ValueError(f"{lr_label}.route_conditions must be a mapping")
        route_conditions: dict[str, float] = {}
        for template_id, cond in sorted(raw_routes.items()):
            if (
                not isinstance(template_id, str)
                or not template_id
                or not template_id.strip()
            ):
                raise ValueError(
                    f"{lr_label}.route_conditions has invalid template_id",
                )
            route_conditions[template_id] = strict_finite_number(
                cond,
                label=f"{lr_label}.route_conditions[{template_id!r}]",
                minimum=0.0,
                maximum=1.0,
            )
        result["logistics_runtime"] = {
            "eligible_from_seconds": eligible,
            "last_accounted_seconds": accounted,
            "interval_activity_seconds": interval_activity,
            "interval_inactive_seconds": interval_inactive,
            "last_observed_position": observed_pos,
            "last_boundary_position": pos,
            "route_conditions": route_conditions,
        }
        # Cross-validate archived constituent live fuel & weapon magazines
        # against StockpileManager Class III/V when captured under enabled
        # LogisticsRuntime.
        fuel_classes = (
            str(int(SupplyClass.CLASS_III)),
            str(int(SupplyClass.CLASS_IIIA)),
        )
        if unit_state is not None and "fuel_remaining" in unit_state:
            max_fuel = sum(
                float(qty)
                for cls_key in fuel_classes
                for qty in max_supplies.get(cls_key, {}).values()
            )
            if max_fuel > 0.0:
                cur_fuel = sum(
                    float(items.get(cls_key, {}).get(item_id, 0.0))
                    for cls_key in fuel_classes
                    for item_id in max_supplies.get(cls_key, {})
                )
                expected_fuel = min(1.0, max(0.0, cur_fuel / max_fuel))
                actual_fuel = float(unit_state["fuel_remaining"])
                fuel_tol = max(
                    1e-9,
                    math.ulp(expected_fuel) * 16.0,
                    math.ulp(actual_fuel) * 16.0,
                )
                if not math.isclose(
                    actual_fuel,
                    expected_fuel,
                    rel_tol=0.0,
                    abs_tol=fuel_tol,
                ):
                    raise ValueError(
                        f"{label} live fuel_remaining ({actual_fuel}) "
                        "disagrees with StockpileManager Class III/IIIA "
                        f"fraction ({expected_fuel})",
                    )
        class_v_key = str(int(SupplyClass.CLASS_V))
        class_v_max = max_supplies.get(class_v_key, {})
        if class_v_max:
            class_v_items = items.get(class_v_key, {})
            for aid, max_qty in sorted(class_v_max.items()):
                if float(int(max_qty)) != float(max_qty):
                    raise ValueError(
                        f"{label} Class V maximum for {aid!r} must be an "
                        f"integer; got {max_qty!r}",
                    )
                inv_qty = float(class_v_items.get(aid, 0.0))
                if float(int(inv_qty)) != inv_qty:
                    raise ValueError(
                        f"{label} Class V inventory for {aid!r} must be an "
                        f"integer; got {inv_qty!r}",
                    )
            if weapon_states is not None:
                live_rounds: dict[str, int] = {}
                for ws in weapon_states:
                    for aid, rounds in ws["ammo_state"]["rounds_by_type"].items():
                        live_rounds[aid] = live_rounds.get(aid, 0) + int(rounds)
                for aid in sorted(class_v_max):
                    inv_rounds = int(class_v_items.get(aid, 0.0))
                    if live_rounds.get(aid, 0) != inv_rounds:
                        raise ValueError(
                            f"{label} live weapon magazine {aid!r} "
                            f"({live_rounds.get(aid, 0)}) disagrees with "
                            f"StockpileManager Class V ({inv_rounds})",
                        )
    return result


# ---------------------------------------------------------------------------
# Summary & proportional attrition application
# ---------------------------------------------------------------------------


def _supply_fraction_from_snapshot(
    supply_inventory: Mapping[str, Any],
    *,
    supply_scale: float = 1.0,
) -> float:
    """Compute composite supply fraction matching StockpileManager.get_supply_state."""
    max_supplies = supply_inventory.get("max_supplies", {})
    if not max_supplies:
        return 1.0 * supply_scale
    items = supply_inventory.get("items", {})
    total_weight = 0.0
    weighted_sum = 0.0
    for cls_key in sorted(max_supplies, key=int):
        weight = _SUPPLY_STATE_WEIGHTS.get(int(cls_key), 1.0)
        bucket = items.get(cls_key, {})
        for item_id, max_qty in sorted(max_supplies[cls_key].items()):
            qty = bucket.get(item_id, 0.0) * supply_scale
            fraction = min(qty / max_qty, 1.0) if max_qty > 0.0 else 0.0
            weighted_sum += fraction * weight
            total_weight += weight
    if total_weight == 0.0:
        return 1.0 * supply_scale
    return weighted_sum / total_weight


def _effective_personnel_count(unit_state: Mapping[str, Any]) -> int:
    personnel = unit_state["personnel"]
    if not personnel:
        return 4
    return sum(
        1 for member in personnel if member["injury"] <= int(InjuryState.MINOR_WOUND)
    )


def compute_aggregate_summary(
    snapshots: Sequence[Any],
    attrition: AggregationAttrition,
) -> tuple[int, float, float]:
    """Deterministically compute (personnel, combat_power, supply_state)."""
    capacities = [
        (snap.unit_state["entity_id"], _effective_personnel_count(snap.unit_state))
        for snap in snapshots
    ]
    personnel_losses = allocate_proportional_losses(
        capacities,
        attrition.personnel_loss_fraction,
    )
    eq_survival = 1.0 - attrition.equipment_degradation_fraction
    supply_survival = 1.0 - attrition.supply_loss_fraction

    total_personnel = 0
    total_power = 0.0
    total_supply = 0.0
    supply_count = 0
    for snap in snapshots:
        unit_id = snap.unit_state["entity_id"]
        eff_pers = _effective_personnel_count(snap.unit_state)
        surviving_pers = max(0, eff_pers - personnel_losses[unit_id])
        total_personnel += surviving_pers

        equipment = snap.unit_state["equipment"]
        if equipment:
            if attrition.equipment_degradation_fraction == 0.0:
                eff_equip = float(
                    sum(1 for eq in equipment if eq["operational"]),
                )
            else:
                eff_equip = float(
                    sum(
                        max(0.0, eq["condition"] * eq_survival)
                        for eq in equipment
                        if eq["operational"] and eq["condition"] * eq_survival > 0.0
                    ),
                )
        else:
            eff_equip = 1.0 * eq_survival
        total_power += surviving_pers + eff_equip * 2.0

        if snap.supply_inventory is not None:
            total_supply += _supply_fraction_from_snapshot(
                snap.supply_inventory,
                supply_scale=supply_survival,
            )
            supply_count += 1

    avg_supply = total_supply / max(supply_count, 1)
    return total_personnel, float(total_power), float(avg_supply)


def snapshot_initial_centroid(snapshots: Sequence[Any]) -> Position:
    """Return the exact initial centroid of constituent snapshots."""
    count = len(snapshots)
    return Position(
        sum(float(snap.unit_state["position"][0]) for snap in snapshots) / count,
        sum(float(snap.unit_state["position"][1]) for snap in snapshots) / count,
        sum(float(snap.unit_state["position"][2]) for snap in snapshots) / count,
    )


def apply_attrition_and_displacement_to_unit(
    unit: Unit,
    *,
    personnel_loss_count: int,
    attrition: AggregationAttrition,
    position_delta: tuple[float, float, float],
) -> tuple[bool, bool]:
    """Apply deterministic movement delta and proportional attrition in-place.

    Returns ``(all_personnel_lost, all_equipment_destroyed)`` so callers can
    apply terminal unit status after morale disaggregation commits.
    """
    de, dn, da = position_delta
    if de != 0.0 or dn != 0.0 or da != 0.0:
        unit.position = Position(
            unit.position.easting + de,
            unit.position.northing + dn,
            unit.position.altitude + da,
        )

    all_personnel_lost = False
    if personnel_loss_count > 0 and unit.personnel:
        effective_indices = [
            idx
            for idx, member in enumerate(unit.personnel)
            if member.is_effective()
        ]
        # Deterministic reverse-index attrition (preserves crew commander at index 0
        # until total crew loss; zero RNG).
        for idx in reversed(effective_indices[-personnel_loss_count:]):
            unit.personnel[idx].injury = InjuryState.KIA
        all_personnel_lost = not any(m.is_effective() for m in unit.personnel)

    all_equipment_destroyed = False
    if attrition.equipment_degradation_fraction > 0.0:
        eq_survival = 1.0 - attrition.equipment_degradation_fraction
        for item in unit.equipment:
            item.condition = max(0.0, item.condition * eq_survival)
            if item.condition <= 0.0:
                item.operational = False
        if isinstance(unit, NavalUnit):
            unit.hull_integrity = max(0.0, unit.hull_integrity * eq_survival)
        if unit.equipment:
            all_equipment_destroyed = not any(
                item.operational and item.condition > 0.0
                for item in unit.equipment
            )

    if attrition.ammo_expenditure_fraction > 0.0 and isinstance(
        unit,
        AirDefenseUnit,
    ):
        expended = int(
            math.floor(unit.ready_missiles * attrition.ammo_expenditure_fraction),
        )
        unit.ready_missiles = max(0, unit.ready_missiles - expended)

    return all_personnel_lost, all_equipment_destroyed


def _apply_attrition_to_weapon_state(
    weapon_state: Mapping[str, Any],
    *,
    source_equipment: Any,
    attrition: AggregationAttrition,
) -> dict[str, Any]:
    adjusted = copy.deepcopy(dict(weapon_state))
    if attrition.ammo_expenditure_fraction > 0.0:
        frac = attrition.ammo_expenditure_fraction
        rounds_by_type = adjusted["ammo_state"]["rounds_by_type"]
        total_expended = 0
        for ammo_id in sorted(rounds_by_type):
            available = rounds_by_type[ammo_id]
            expended = int(math.floor(available * frac))
            rounds_by_type[ammo_id] = available - expended
            total_expended += expended
        adjusted["ammo_state"]["total_rounds_fired"] += total_expended
        adjusted["rounds_since_maintenance"] += total_expended
    if source_equipment is not None:
        adjusted["equipment_condition"] = source_equipment.condition
        adjusted["equipment_operational"] = source_equipment.operational
    return adjusted


def _apply_attrition_to_sensor_state(
    sensor_state: Mapping[str, Any],
    *,
    source_equipment: Any,
) -> dict[str, Any]:
    adjusted = copy.deepcopy(dict(sensor_state))
    if source_equipment is not None:
        adjusted["equipment_condition"] = source_equipment.condition
        adjusted["equipment_operational"] = source_equipment.operational
    return adjusted


def _scale_supply_inventory(
    supply_inventory: Mapping[str, Any],
    *,
    supply_scale: float,
    per_item_ratios: Mapping[tuple[str, str], float] | None = None,
) -> dict[str, Any]:
    scaled = copy.deepcopy(dict(supply_inventory))
    max_supplies = scaled.get("max_supplies", {})
    for cls_key, bucket in scaled["items"].items():
        max_bucket = max_supplies.get(cls_key, {})
        for item_id in sorted(bucket):
            ratio = supply_scale
            if per_item_ratios is not None and (cls_key, item_id) in per_item_ratios:
                ratio = per_item_ratios[(cls_key, item_id)]
            new_qty = max(0.0, bucket[item_id] * ratio)
            maximum = max_bucket.get(item_id)
            if maximum is not None:
                new_qty = min(new_qty, maximum)
            bucket[item_id] = new_qty
    return scaled


# ---------------------------------------------------------------------------
# RuntimeLoadoutBuilder restoration & checkpoint preflight
# ---------------------------------------------------------------------------


def build_and_apply_constituent_loadouts(
    *,
    units_by_id: Mapping[str, Unit],
    snapshots_by_id: Mapping[str, Any],
    loadout_builder: Any,
    attrition: AggregationAttrition = AggregationAttrition(),
) -> tuple[
    dict[str, tuple[WeaponAttachment, ...]],
    dict[str, tuple[SensorAttachment, ...]],
    dict[str, tuple[Any, ...]],
    dict[str, tuple[EquipmentResolution, ...]],
]:
    """Deterministically rebuild and hydrate weapons/sensors without RNG."""
    ordered_ids = sorted(units_by_id)
    if loadout_builder is None:
        for unit_id in ordered_ids:
            unit = units_by_id[unit_id]
            snap = snapshots_by_id[unit_id]
            has_mapped_equipment = any(
                item.category
                in {EquipmentCategory.WEAPON, EquipmentCategory.SENSOR}
                for item in unit.equipment
            )
            if has_mapped_equipment or snap.weapon_states or snap.sensor_states:
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} carries weapons or "
                    "sensors, which require an exact RuntimeLoadoutBuilder",
                )
        return (
            {uid: () for uid in ordered_ids},
            {uid: () for uid in ordered_ids},
            {uid: () for uid in ordered_ids},
            {uid: () for uid in ordered_ids},
        )

    if type(loadout_builder) is not RuntimeLoadoutBuilder:
        raise ValueError(
            "Aggregation loadout restoration requires an exact "
            "RuntimeLoadoutBuilder owner",
        )

    ordered_units = [units_by_id[uid] for uid in ordered_ids]
    rebuilt: RuntimeLoadouts = loadout_builder.build(ordered_units)

    for unit_id in ordered_ids:
        snap = snapshots_by_id[unit_id]
        pre_equipment_by_id = {
            eq["equipment_id"]: eq for eq in snap.unit_state["equipment"]
        }
        weapon_attachments = rebuilt.unit_weapons[unit_id]
        if len(weapon_attachments) != len(snap.weapon_states):
            raise ValueError(
                f"Aggregate constituent {unit_id!r} weapon_states count "
                f"({len(snap.weapon_states)}) disagrees with RuntimeLoadoutBuilder "
                f"({len(weapon_attachments)})",
            )
        for index, (attachment, saved_weapon) in enumerate(
            zip(weapon_attachments, snap.weapon_states, strict=True),
        ):
            if saved_weapon["weapon_id"] != attachment.weapon.weapon_id:
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} weapon[{index}] ID "
                    f"{saved_weapon['weapon_id']!r} disagrees with "
                    f"{attachment.weapon.weapon_id!r}",
                )
            expected_ammo = set(attachment.weapon.definition.compatible_ammo)
            saved_ammo = set(saved_weapon["ammo_state"]["rounds_by_type"])
            if saved_ammo != expected_ammo:
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} weapon[{index}] "
                    "ammunition topology disagrees with definition: "
                    f"missing={sorted(expected_ammo - saved_ammo)!r}, "
                    f"extra={sorted(saved_ammo - expected_ammo)!r}",
                )
            source_eq = attachment.source_equipment
            pre_eq = pre_equipment_by_id.get(source_eq.equipment_id)
            if pre_eq is None:
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} weapon[{index}] "
                    f"references missing equipment {source_eq.equipment_id!r}",
                )
            if (
                saved_weapon["equipment_condition"] != pre_eq["condition"]
                or saved_weapon["equipment_operational"] != pre_eq["operational"]
            ):
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} weapon[{index}] "
                    "equipment condition disagrees with unit snapshot",
                )
            effective_state = _apply_attrition_to_weapon_state(
                saved_weapon,
                source_equipment=source_eq,
                attrition=attrition,
            )
            attachment.weapon.set_state(effective_state)

        sensor_attachments = rebuilt.unit_sensor_attachments[unit_id]
        if len(sensor_attachments) != len(snap.sensor_states):
            raise ValueError(
                f"Aggregate constituent {unit_id!r} sensor_states count "
                f"({len(snap.sensor_states)}) disagrees with RuntimeLoadoutBuilder "
                f"({len(sensor_attachments)})",
            )
        for index, (attachment, saved_sensor) in enumerate(
            zip(sensor_attachments, snap.sensor_states, strict=True),
        ):
            if saved_sensor["sensor_id"] != attachment.sensor.sensor_id:
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} sensor[{index}] ID "
                    f"{saved_sensor['sensor_id']!r} disagrees with "
                    f"{attachment.sensor.sensor_id!r}",
                )
            source_eq = attachment.source_equipment
            pre_eq = pre_equipment_by_id.get(source_eq.equipment_id)
            if pre_eq is None:
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} sensor[{index}] "
                    f"references missing equipment {source_eq.equipment_id!r}",
                )
            if (
                saved_sensor["equipment_condition"] != pre_eq["condition"]
                or saved_sensor["equipment_operational"] != pre_eq["operational"]
            ):
                raise ValueError(
                    f"Aggregate constituent {unit_id!r} sensor[{index}] "
                    "equipment condition disagrees with unit snapshot",
                )
            effective_state = _apply_attrition_to_sensor_state(
                saved_sensor,
                source_equipment=source_eq,
            )
            attachment.sensor.set_state(effective_state)

    return (
        dict(rebuilt.unit_weapons),
        dict(rebuilt.unit_sensor_attachments),
        dict(rebuilt.unit_sensors),
        dict(rebuilt.equipment_resolutions),
    )


def validate_archived_constituent_loadouts(
    *,
    snapshots: Sequence[Any],
    loadout_builder: Any,
    attrition: AggregationAttrition = AggregationAttrition(),
) -> None:
    """Preflight archived constituent snapshots against RuntimeLoadoutBuilder."""
    units_by_id: dict[str, Unit] = {}
    snapshots_by_id: dict[str, Any] = {}
    for snap in snapshots:
        unit = reconstruct_constituent_unit(snap.unit_state)
        units_by_id[unit.entity_id] = unit
        snapshots_by_id[unit.entity_id] = snap
    build_and_apply_constituent_loadouts(
        units_by_id=units_by_id,
        snapshots_by_id=snapshots_by_id,
        loadout_builder=loadout_builder,
        attrition=attrition,
    )


# ---------------------------------------------------------------------------
# MovementDiagnostics atomic coordination
# ---------------------------------------------------------------------------


def _empty_movement_unit_state(side: str) -> dict[str, Any]:
    return {
        "side": side,
        "reason_counts": {reason.value: 0 for reason in MovementReason},
        "decision_count": 0,
        "total_attempted_m": 0.0,
        "total_achieved_m": 0.0,
        "expected_progress_count": 0,
        "zero_progress_count": 0,
        "positive_progress_count": 0,
        "final_reason": None,
        "final_order": None,
        "recent_observations": [],
        "dropped_observation_count": 0,
    }


def stage_movement_diagnostics_replacement(
    diagnostics: MovementDiagnostics,
    *,
    removed_unit_ids: Collection[str],
    added_unit_sides: Mapping[str, str],
    expected_unit_sides: Mapping[str, str],
) -> tuple[MovementDiagnosticsRestorePlan, MovementDiagnosticsRestorePlan]:
    """Stage rollback and replacement plans for MovementDiagnostics.

    Removes outgoing unit accumulators, inserts zeroed accumulators for
    incoming IDs, rejects if any surviving targeting membership references
    a removed ID, and deterministically renumbers surviving per-tick ordinals
    so complete tick histories retain contiguous zero-based ordinals.
    """
    removed_set = set(removed_unit_ids)
    current_state = diagnostics.get_state()
    current_unit_sides = {
        uid: udata["side"] for uid, udata in current_state["units"].items()
    }
    rollback_plan = diagnostics.stage_state(
        current_state,
        expected_unit_sides=current_unit_sides,
    )

    next_state = copy.deepcopy(current_state)
    units_map: dict[str, dict[str, Any]] = next_state["units"]
    for uid in sorted(removed_set):
        units_map.pop(uid, None)
    for uid, side in sorted(added_unit_sides.items()):
        units_map[uid] = _empty_movement_unit_state(side)

    # Reject if any surviving unit's targeting membership references a removed ID,
    # and compact the v120 targeting_memberships table to only referenced entries.
    membership_table: dict[str, dict[str, Any]] = next_state["targeting_memberships"]
    surviving_refs: set[str] = set()
    for uid, udata in units_map.items():
        for obs in udata["recent_observations"]:
            ref = obs.get("targeting_membership_ref")
            if ref is None:
                continue
            membership = membership_table[ref]
            if set(membership.get("unit_ids", ())) & removed_set:
                raise ValueError(
                    f"Movement diagnostics unit {uid!r} retains targeting "
                    "membership referencing an aggregated unit",
                )
            surviving_refs.add(ref)
    if len(surviving_refs) != len(membership_table):
        ordered_refs = sorted(
            surviving_refs,
            key=lambda key: (
                membership_table[key]["battle_id"],
                tuple(membership_table[key]["unit_ids"]),
            ),
        )
        remapped_keys = {
            old_key: str(index) for index, old_key in enumerate(ordered_refs)
        }
        next_state["targeting_memberships"] = {
            remapped_keys[old_key]: membership_table[old_key]
            for old_key in ordered_refs
        }
        for udata in units_map.values():
            for obs in udata["recent_observations"]:
                ref = obs.get("targeting_membership_ref")
                if ref is not None:
                    obs["targeting_membership_ref"] = remapped_keys[ref]

    # Renumber surviving observations per tick in canonical order.
    by_tick: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for udata in units_map.values():
        for obs in udata["recent_observations"]:
            tick = obs["engine_tick"]
            by_tick.setdefault(tick, []).append((udata, obs))

    for tick in sorted(by_tick):
        tick_entries = sorted(
            by_tick[tick],
            key=lambda item: item[1]["ordinal"],
        )
        for new_ordinal, (_udata, obs) in enumerate(tick_entries):
            obs["ordinal"] = new_ordinal

    # Recompute final_order, total_observation_count, last_order, next_ordinal.
    total_obs = 0
    final_orders: list[tuple[tuple[int, int, str, str, str, int], dict[str, Any]]] = []
    stage_order = {"STRATEGIC": 0, "OPERATIONAL": 1, "TACTICAL": 2}
    for udata in units_map.values():
        total_obs += udata["decision_count"]
        recent = udata["recent_observations"]
        if recent:
            last_obs = recent[-1]
            final_order = {
                "engine_tick": last_obs["engine_tick"],
                "stage": last_obs["stage"],
                "battle_id": last_obs["battle_id"],
                "side": last_obs["side"],
                "unit_id": last_obs["unit_id"],
                "ordinal": last_obs["ordinal"],
            }
            udata["final_order"] = final_order
            sort_key = (
                final_order["engine_tick"],
                stage_order[final_order["stage"]],
                final_order["battle_id"],
                final_order["side"],
                final_order["unit_id"],
                final_order["ordinal"],
            )
            final_orders.append((sort_key, final_order))
        else:
            udata["final_order"] = None

    next_state["total_observation_count"] = total_obs
    if final_orders:
        last_order = max(final_orders, key=lambda item: item[0])[1]
        next_state["last_order"] = copy.deepcopy(last_order)
        next_state["next_ordinal"] = last_order["ordinal"] + 1
    else:
        next_state["last_order"] = None
        next_state["next_ordinal"] = 0

    replacement_plan = diagnostics.stage_state(
        next_state,
        expected_unit_sides=expected_unit_sides,
    )
    return rollback_plan, replacement_plan


# ---------------------------------------------------------------------------
# Supply / LogisticsRuntime coordination
# ---------------------------------------------------------------------------


def capture_unit_supply_snapshot(
    unit_id: str,
    ctx: Any,
    *,
    failure_handler: Any = None,
) -> dict[str, Any] | None:
    """Capture complete per-unit supply inventory, maxima, and logistics metadata."""
    stockpile = getattr(ctx, "stockpile_manager", None)
    if stockpile is None:
        return None
    try:
        if not stockpile.has_unit_inventory(unit_id):
            return None
        inv = stockpile.get_unit_inventory(unit_id)
        inv_state = inv.get_state()
        max_supplies_raw = (
            stockpile.get_unit_max_supplies(unit_id)
            if hasattr(stockpile, "get_unit_max_supplies")
            else {}
        )
    except Exception as exc:
        if failure_handler is None or not failure_handler(
            "logistics.stockpile",
            "snapshot_supply_inventory",
            exc,
        ):
            raise
        return None

    max_supplies = {
        str(cls): {item_id: float(qty) for item_id, qty in sorted(items.items())}
        for cls, items in sorted(max_supplies_raw.items())
    }
    items = {
        str(int(cls_key)): {
            item_id: float(qty) for item_id, qty in sorted(bucket.items())
        }
        for cls_key, bucket in sorted(
            inv_state.get("items", {}).items(),
            key=lambda kv: int(kv[0]),
        )
    }
    snapshot: dict[str, Any] = {
        "items": items,
        "max_supplies": max_supplies,
    }

    logistics_runtime = getattr(ctx, "logistics_runtime", None)
    if logistics_runtime is not None and getattr(logistics_runtime, "enabled", False):
        lr_state = logistics_runtime.get_state()
        if unit_id in lr_state["unit_eligible_from_seconds"]:
            route_conditions: dict[str, float] = {}
            unit_node_id = f"unit:{unit_id}"
            suffix = f":{unit_id}"
            for route_id, route in sorted(
                lr_state["supply_network"]["routes"].items(),
            ):
                if route["to_node"] == unit_node_id and route_id.endswith(suffix):
                    template_id = route_id[: -len(suffix)]
                    route_conditions[template_id] = float(route["condition"])
            snapshot["logistics_runtime"] = {
                "eligible_from_seconds": float(
                    lr_state["unit_eligible_from_seconds"][unit_id],
                ),
                "last_accounted_seconds": float(
                    lr_state["unit_last_accounted_seconds"][unit_id],
                ),
                "interval_activity_seconds": {
                    regime_key: float(duration)
                    for regime_key, duration in sorted(
                        lr_state["unit_interval_activity_seconds"][unit_id].items(),
                    )
                },
                "interval_inactive_seconds": float(
                    lr_state["unit_interval_inactive_seconds"][unit_id],
                ),
                "last_observed_position": list(
                    lr_state["last_observed_positions"][unit_id],
                ),
                "last_boundary_position": list(
                    lr_state["last_boundary_positions"][unit_id],
                ),
                "route_conditions": route_conditions,
            }
    return snapshot


def _current_elapsed_seconds(ctx: Any) -> float:
    clock = getattr(ctx, "clock", None)
    if clock is None:
        return 0.0
    return float(clock.elapsed.total_seconds())


def logistics_runtime_stage_elapsed_seconds(
    lr_state: Mapping[str, Any],
    clock_elapsed_seconds: float,
) -> float:
    """Return LogisticsRuntime cadence elapsed seconds validated against clock.

    Between ticks, ``lr_elapsed == clock_elapsed_seconds``.  Mid-tick between
    strategic/operational movement and Step 5a ``logistics_runtime.update()``,
    ``lr_elapsed`` equals the tick start (``<= clock_elapsed_seconds``).
    """
    lr_elapsed = (
        float(lr_state["last_boundary_elapsed_seconds"])
        + float(lr_state["elapsed_accumulator_seconds"])
    )
    tol = max(
        1e-9,
        math.ulp(clock_elapsed_seconds) * 8.0,
        math.ulp(lr_elapsed) * 8.0,
    )
    if lr_elapsed > clock_elapsed_seconds + tol:
        raise ValueError(
            "LogisticsRuntime cadence elapsed time "
            f"({lr_elapsed}) exceeds simulation clock ({clock_elapsed_seconds})",
        )
    return lr_elapsed


def _combine_constituent_supply_for_proxy(
    snapshots: Sequence[Any],
    *,
    average: bool,
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Build combined (sum or average) inventory and maxima for an aggregate proxy."""
    supplied = [
        snap.supply_inventory
        for snap in snapshots
        if snap.supply_inventory is not None
    ]
    if not supplied:
        return {}, {}
    divisor = float(len(supplied)) if average else 1.0
    combined_items: dict[str, dict[str, float]] = {}
    combined_max: dict[str, dict[str, float]] = {}
    for sup in supplied:
        for cls_key, bucket in sup["items"].items():
            target = combined_items.setdefault(cls_key, {})
            for item_id, qty in bucket.items():
                target[item_id] = target.get(item_id, 0.0) + qty / divisor
        for cls_key, bucket in sup["max_supplies"].items():
            target = combined_max.setdefault(cls_key, {})
            for item_id, qty in bucket.items():
                target[item_id] = target.get(item_id, 0.0) + qty / divisor
    for cls_key, bucket in combined_items.items():
        max_bucket = combined_max.get(cls_key, {})
        for item_id in list(bucket):
            maximum = max_bucket.get(item_id)
            if maximum is not None:
                bucket[item_id] = min(bucket[item_id], maximum)
    return (
        {
            cls_key: {k: v for k, v in sorted(bucket.items())}
            for cls_key, bucket in sorted(combined_items.items(), key=lambda kv: int(kv[0]))
        },
        {
            cls_key: {k: v for k, v in sorted(bucket.items())}
            for cls_key, bucket in sorted(combined_max.items(), key=lambda kv: int(kv[0]))
        },
    )


def _stage_logistics_runtime_aggregation(
    logistics_runtime: Any,
    *,
    agg_id: str,
    proxy: Unit,
    constituent_ids: Sequence[str],
    snapshots: Sequence[Any],
    post_roster: Mapping[str, Unit],
    post_weapons: Mapping[str, Sequence[WeaponAttachment]] | None = None,
    elapsed_seconds: float,
) -> tuple[Any, Any]:
    """Stage rollback and replacement plans on enabled LogisticsRuntime."""
    current_state = logistics_runtime.get_state()
    lr_elapsed = logistics_runtime_stage_elapsed_seconds(
        current_state,
        elapsed_seconds,
    )
    rollback_plan = logistics_runtime.stage_state(
        current_state,
        expected_units=None,
        expected_elapsed_seconds=lr_elapsed,
    )

    next_state = copy.deepcopy(current_state)
    stockpile_state = next_state["stockpile"]
    network_state = next_state["supply_network"]
    removed_nodes = {f"unit:{uid}" for uid in constituent_ids}

    for uid in constituent_ids:
        next_state["unit_eligible_from_seconds"].pop(uid, None)
        next_state["unit_last_accounted_seconds"].pop(uid, None)
        next_state["unit_interval_activity_seconds"].pop(uid, None)
        next_state["unit_interval_inactive_seconds"].pop(uid, None)
        next_state["last_observed_positions"].pop(uid, None)
        next_state["last_boundary_positions"].pop(uid, None)
        stockpile_state["unit_inventories"].pop(uid, None)
        stockpile_state["unit_max_supplies"].pop(uid, None)
        network_state["nodes"].pop(f"unit:{uid}", None)
    for route_id in list(network_state["routes"]):
        if network_state["routes"][route_id]["to_node"] in removed_nodes:
            network_state["routes"].pop(route_id)

    proxy_side = unit_side_str(proxy)
    profile = logistics_runtime._profiles.get((proxy_side, proxy.unit_type))
    if profile is not None:
        avg_items, _ = _combine_constituent_supply_for_proxy(
            snapshots,
            average=True,
        )
        profile_max = {
            str(entry.supply_class_value): {}
            for entry in profile.maximum_inventory
        }
        for entry in profile.maximum_inventory:
            profile_max[str(entry.supply_class_value)][entry.item_id] = float(
                entry.quantity,
            )
        proxy_items: dict[str, dict[str, float]] = {}
        class_v_key = str(int(SupplyClass.CLASS_V))
        for cls_key, max_bucket in sorted(profile_max.items(), key=lambda kv: int(kv[0])):
            proxy_items[cls_key] = {}
            for item_id, max_qty in sorted(max_bucket.items()):
                qty = avg_items.get(cls_key, {}).get(item_id, 0.0)
                if cls_key == class_v_key:
                    qty = float(math.floor(max(0.0, qty) + 1e-12))
                proxy_items[cls_key][item_id] = min(max(0.0, qty), max_qty)
        stockpile_state["unit_inventories"][agg_id] = {"items": proxy_items}
        stockpile_state["unit_max_supplies"][agg_id] = {
            cls_key: dict(sorted(bucket.items()))
            for cls_key, bucket in sorted(profile_max.items(), key=lambda kv: int(kv[0]))
        }
        proxy_pos = [
            float(proxy.position.easting),
            float(proxy.position.northing),
            float(proxy.position.altitude),
        ]
        last_boundary = float(next_state["last_boundary_elapsed_seconds"])
        next_state["unit_eligible_from_seconds"][agg_id] = lr_elapsed
        next_state["unit_last_accounted_seconds"][agg_id] = max(
            last_boundary,
            lr_elapsed,
        )
        next_state["unit_interval_activity_seconds"][agg_id] = {}
        next_state["unit_interval_inactive_seconds"][agg_id] = 0.0
        next_state["last_observed_positions"][agg_id] = list(proxy_pos)
        next_state["last_boundary_positions"][agg_id] = list(proxy_pos)
        unit_node_id = f"unit:{agg_id}"
        network_state["nodes"][unit_node_id] = {
            "node_id": unit_node_id,
            "position": list(proxy_pos),
            "node_type": "UNIT",
            "linked_id": agg_id,
            "echelon_level": 0,
            "infrastructure_id": None,
            "throughput_tons_per_hour": 100.0,
            "side": proxy_side,
        }
        for template in logistics_runtime._matching_templates(profile):
            depot = logistics_runtime.stockpile_manager.get_depot(template.depot_id)
            distance_m = math.dist(proxy_pos, depot.position)
            route_id = f"{template.route_id}:{agg_id}"
            network_state["routes"][route_id] = {
                "route_id": route_id,
                "from_node": f"depot:{template.depot_id}",
                "to_node": unit_node_id,
                "transport_mode": int(template.transport_mode_value),
                "distance_m": distance_m,
                "capacity_tons_per_hour": float(template.capacity_tons_per_hour),
                "base_transit_time_hours": (
                    distance_m / (template.transport_speed_kph * 1000.0)
                ),
                "condition": float(template.condition),
                "current_flow_tons_per_hour": 0.0,
                "infrastructure_ids": [],
                "transport_speed_kph": float(template.transport_speed_kph),
            }

    expected_weapon_states: (
        dict[str, tuple[tuple[Any, Mapping[str, Any]], ...]] | None
    ) = None
    if post_weapons is not None:
        expected_weapon_states = {
            uid: tuple(
                (att, att.weapon.get_state())
                for att in post_weapons.get(uid, ())
            )
            for uid in post_roster
        }
    replacement_plan = logistics_runtime.stage_state(
        next_state,
        expected_units=post_roster,
        expected_weapon_states=expected_weapon_states,
        expected_elapsed_seconds=lr_elapsed,
        allow_unaccounted_position_drift=True,
    )
    return rollback_plan, replacement_plan


def _distribute_conservative_delivery(
    constituent_items: dict[str, dict[str, dict[str, float]]],
    constituent_maxima: Mapping[str, Mapping[str, Mapping[str, float]]],
    *,
    cls_key: str,
    item_id: str,
    delta: float,
    integer_only: bool,
) -> None:
    """Distribute exact net depot-delivered *delta* across constituents without fabrication."""
    ordered_uids = sorted(constituent_items)
    if not ordered_uids or delta <= 0.0:
        return
    if integer_only:
        remaining_int = int(round(delta))
        if remaining_int <= 0:
            return
        while remaining_int > 0:
            eligible = [
                uid
                for uid in ordered_uids
                if (
                    int(
                        constituent_maxima[uid].get(cls_key, {}).get(item_id, 0.0),
                    )
                    - int(
                        constituent_items[uid].get(cls_key, {}).get(item_id, 0.0),
                    )
                )
                > 0
            ]
            if not eligible:
                break
            share = max(1, remaining_int // len(eligible))
            progressed = 0
            for uid in eligible:
                if remaining_int <= 0:
                    break
                cur = int(constituent_items[uid][cls_key][item_id])
                cap = int(constituent_maxima[uid][cls_key][item_id])
                add = min(remaining_int, share, cap - cur)
                if add > 0:
                    constituent_items[uid][cls_key][item_id] = float(cur + add)
                    remaining_int -= add
                    progressed += add
            if progressed == 0:
                break
        return

    remaining = float(delta)
    while remaining > 1e-12:
        eligible = [
            uid
            for uid in ordered_uids
            if (
                float(constituent_maxima[uid].get(cls_key, {}).get(item_id, 0.0))
                - float(constituent_items[uid].get(cls_key, {}).get(item_id, 0.0))
            )
            > 1e-12
        ]
        if not eligible:
            break
        share = remaining / len(eligible)
        progressed = 0.0
        for uid in eligible:
            cur = float(constituent_items[uid][cls_key][item_id])
            cap = float(constituent_maxima[uid][cls_key][item_id])
            add = min(remaining, share, cap - cur)
            if add > 0.0:
                constituent_items[uid][cls_key][item_id] = min(cap, cur + add)
                remaining -= add
                progressed += add
        if progressed <= 1e-15:
            break


def _sync_restored_constituent_weapons_to_class_v(
    uid: str,
    attachments: Sequence[WeaponAttachment],
    class_v_items: Mapping[str, float],
    class_v_max: Mapping[str, float],
) -> None:
    """Synchronize restored constituent live weapon magazines to exact Class V counts."""
    if not class_v_max or not attachments:
        return
    for entry in attachments:
        weapon = entry.weapon
        for ammo_def in entry.ammunition:
            if (
                ammo_def.parsed_ammo_type().name == "DIRECTED_ENERGY"
                or float(ammo_def.mass_kg) <= 0.0
            ):
                continue
            if ammo_def.ammo_id not in class_v_max:
                weapon.ammo_state.rounds_by_type[ammo_def.ammo_id] = 0
    for ammo_id in sorted(class_v_max):
        remaining = int(round(class_v_items.get(ammo_id, 0.0)))
        for entry in attachments:
            weapon = entry.weapon
            if any(
                ad.ammo_id == ammo_id
                and ad.parsed_ammo_type().name != "DIRECTED_ENERGY"
                and float(ad.mass_kg) > 0.0
                for ad in entry.ammunition
            ):
                cap = max(0, int(weapon.definition.magazine_capacity))
                alloc = min(remaining, cap)
                weapon.ammo_state.rounds_by_type[ammo_id] = alloc
                remaining -= alloc
        if remaining != 0:
            raise ValueError(
                f"Disaggregated constituent {uid!r} Class V {ammo_id!r} "
                f"exceeded live weapon magazine capacity by {remaining} rounds",
            )


def _stage_logistics_runtime_disaggregation(
    logistics_runtime: Any,
    *,
    agg_id: str,
    proxy: Unit,
    snapshots: Sequence[Any],
    restored_units: Mapping[str, Unit],
    restored_weapons: Mapping[str, tuple[WeaponAttachment, ...]] | None = None,
    post_roster: Mapping[str, Unit],
    post_weapons: Mapping[str, Sequence[WeaponAttachment]] | None = None,
    attrition: AggregationAttrition,
    elapsed_seconds: float,
) -> tuple[Any, Any]:
    """Stage rollback and restoration plans on enabled LogisticsRuntime."""
    current_state = logistics_runtime.get_state()
    lr_elapsed = logistics_runtime_stage_elapsed_seconds(
        current_state,
        elapsed_seconds,
    )
    rollback_plan = logistics_runtime.stage_state(
        current_state,
        expected_units=None,
        expected_elapsed_seconds=lr_elapsed,
    )

    next_state = copy.deepcopy(current_state)
    stockpile_state = next_state["stockpile"]
    network_state = next_state["supply_network"]

    # If the proxy participated in logistics cadence while aggregated:
    # - Net decreases (live < baseline_avg) propagate via ratio so each
    #   constituent pays formation consumption/attrition.
    # - Net increases (live > baseline_avg, i.e. depot deliveries) distribute
    #   the EXACT net delivered quantity conservatively across constituents so
    #   depot_before + sum(units_before) == depot_after + sum(units_after)
    #   with zero resource fabrication or loss.
    per_item_ratios: dict[tuple[str, str], float] | None = None
    net_deliveries: dict[tuple[str, str], float] = {}
    class_v_key = str(int(SupplyClass.CLASS_V))
    if agg_id in stockpile_state["unit_inventories"]:
        live_proxy_items = stockpile_state["unit_inventories"][agg_id]["items"]
        live_proxy_max = stockpile_state["unit_max_supplies"].get(agg_id, {})
        baseline_avg, _ = _combine_constituent_supply_for_proxy(
            snapshots,
            average=True,
        )
        per_item_ratios = {}
        for cls_key, max_bucket in live_proxy_max.items():
            for item_id, max_qty in max_bucket.items():
                raw_base = baseline_avg.get(cls_key, {}).get(item_id, 0.0)
                if cls_key == class_v_key:
                    raw_base = float(math.floor(max(0.0, raw_base) + 1e-12))
                base_qty = min(max(0.0, raw_base), float(max_qty))
                live_qty = live_proxy_items.get(cls_key, {}).get(item_id, 0.0)
                if live_qty > base_qty + 1e-12:
                    per_item_ratios[(cls_key, item_id)] = 1.0
                    net_deliveries[(cls_key, item_id)] = live_qty - base_qty
                elif base_qty > 0.0:
                    per_item_ratios[(cls_key, item_id)] = live_qty / base_qty
                else:
                    per_item_ratios[(cls_key, item_id)] = 1.0

    # Preserve proxy open-interval activity before removing proxy entries so
    # mid-interval disaggregation never drops accrued partial-quantum demand.
    proxy_had_lr = agg_id in next_state["unit_eligible_from_seconds"]
    proxy_eligible = (
        float(next_state["unit_eligible_from_seconds"][agg_id])
        if proxy_had_lr
        else lr_elapsed
    )
    proxy_activity = (
        copy.deepcopy(next_state["unit_interval_activity_seconds"][agg_id])
        if proxy_had_lr
        else {}
    )
    proxy_inactive = (
        float(next_state["unit_interval_inactive_seconds"][agg_id])
        if proxy_had_lr
        else 0.0
    )

    # Remove proxy entries.
    next_state["unit_eligible_from_seconds"].pop(agg_id, None)
    next_state["unit_last_accounted_seconds"].pop(agg_id, None)
    next_state["unit_interval_activity_seconds"].pop(agg_id, None)
    next_state["unit_interval_inactive_seconds"].pop(agg_id, None)
    next_state["last_observed_positions"].pop(agg_id, None)
    next_state["last_boundary_positions"].pop(agg_id, None)
    stockpile_state["unit_inventories"].pop(agg_id, None)
    stockpile_state["unit_max_supplies"].pop(agg_id, None)
    agg_node_id = f"unit:{agg_id}"
    network_state["nodes"].pop(agg_node_id, None)
    for route_id in list(network_state["routes"]):
        if network_state["routes"][route_id]["to_node"] == agg_node_id:
            network_state["routes"].pop(route_id)

    supply_survival = 1.0 - attrition.supply_loss_fraction
    last_boundary = float(next_state["last_boundary_elapsed_seconds"])
    accumulator = float(next_state["elapsed_accumulator_seconds"])
    fuel_class_keys = (
        str(int(SupplyClass.CLASS_III)),
        str(int(SupplyClass.CLASS_IIIA)),
    )

    profiled_snaps: list[tuple[str, Unit, Any, Any]] = []
    constituent_items_by_uid: dict[str, dict[str, dict[str, float]]] = {}
    constituent_max_by_uid: dict[str, dict[str, dict[str, float]]] = {}
    for snap in snapshots:
        uid = snap.unit_state["entity_id"]
        unit = restored_units[uid]
        side = unit_side_str(unit)
        profile = logistics_runtime._profiles.get((side, unit.unit_type))
        if profile is None:
            continue
        if snap.supply_inventory is None:
            raise ValueError(
                f"Enabled LogisticsRuntime constituent {uid!r} is missing "
                "captured supply_inventory",
            )
        scaled = _scale_supply_inventory(
            snap.supply_inventory,
            supply_scale=supply_survival,
            per_item_ratios=per_item_ratios,
        )
        # Keep Class V integer-exact and aligned with post-attrition live
        # magazines before distributing any net proxy Class V deliveries.
        if class_v_key in scaled["max_supplies"]:
            live_atts = (
                restored_weapons.get(uid, ())
                if restored_weapons is not None
                else ()
            )
            live_by_aid: dict[str, int] = {}
            for att in live_atts:
                for ad in att.ammunition:
                    if (
                        ad.parsed_ammo_type().name != "DIRECTED_ENERGY"
                        and float(ad.mass_kg) > 0.0
                    ):
                        live_by_aid[ad.ammo_id] = live_by_aid.get(
                            ad.ammo_id,
                            0,
                        ) + int(att.weapon.ammo_state.available(ad.ammo_id))
            for aid in sorted(scaled["max_supplies"][class_v_key]):
                max_int = int(scaled["max_supplies"][class_v_key][aid])
                supply_rounds = min(
                    max_int,
                    max(
                        0,
                        int(math.floor(scaled["items"][class_v_key][aid] + 1e-9)),
                    ),
                )
                if live_atts and attrition.ammo_expenditure_fraction > 0.0:
                    ammo_rounds = min(max_int, max(0, live_by_aid.get(aid, 0)))
                    target_rounds = min(supply_rounds, ammo_rounds)
                else:
                    target_rounds = supply_rounds
                scaled["items"][class_v_key][aid] = float(target_rounds)
        constituent_items_by_uid[uid] = scaled["items"]
        constituent_max_by_uid[uid] = scaled["max_supplies"]
        profiled_snaps.append((uid, unit, snap, profile))

    for (cls_key, item_id), delta in sorted(
        net_deliveries.items(),
        key=lambda kv: (int(kv[0][0]), kv[0][1]),
    ):
        _distribute_conservative_delivery(
            constituent_items_by_uid,
            constituent_max_by_uid,
            cls_key=cls_key,
            item_id=item_id,
            delta=delta,
            integer_only=(cls_key == class_v_key),
        )

    for uid, unit, snap, profile in profiled_snaps:
        side = unit_side_str(unit)
        items_for_uid = constituent_items_by_uid[uid]
        max_for_uid = constituent_max_by_uid[uid]
        stockpile_state["unit_inventories"][uid] = {"items": items_for_uid}
        stockpile_state["unit_max_supplies"][uid] = max_for_uid
        if hasattr(unit, "fuel_remaining"):
            max_fuel = sum(
                float(qty)
                for cls_key in fuel_class_keys
                for qty in max_for_uid.get(cls_key, {}).values()
            )
            if max_fuel > 0.0:
                cur_fuel = sum(
                    float(items_for_uid.get(cls_key, {}).get(item_id, 0.0))
                    for cls_key in fuel_class_keys
                    for item_id in max_for_uid.get(cls_key, {})
                )
                fuel_frac = min(1.0, max(0.0, cur_fuel / max_fuel))
                object.__setattr__(unit, "fuel_remaining", fuel_frac)
                if fuel_frac <= 0.0:
                    object.__setattr__(unit, "speed", 0.0)
        if restored_weapons is not None and class_v_key in max_for_uid:
            _sync_restored_constituent_weapons_to_class_v(
                uid,
                restored_weapons.get(uid, ()),
                items_for_uid.get(class_v_key, {}),
                max_for_uid[class_v_key],
            )
        lr_meta = snap.supply_inventory.get("logistics_runtime")
        unit_pos = [
            float(unit.position.easting),
            float(unit.position.northing),
            float(unit.position.altitude),
        ]
        can_restore_lr_meta = False
        if lr_meta is not None:
            saved_eligible = float(lr_meta["eligible_from_seconds"])
            saved_accounted = float(lr_meta["last_accounted_seconds"])
            saved_activity = lr_meta["interval_activity_seconds"]
            saved_inactive = float(lr_meta["interval_inactive_seconds"])
            saved_observed = list(lr_meta["last_observed_position"])
            saved_boundary = list(lr_meta["last_boundary_position"])
            expected_accounted = max(last_boundary, saved_eligible)
            expected_open = max(0.0, lr_elapsed - expected_accounted)
            recorded_open = sum(saved_activity.values()) + saved_inactive
            unit_had_open_window = accumulator == 0.0 or saved_eligible < lr_elapsed
            has_move_or_combat = any(
                parse_demand_regime_key(key)[0]
                in (ActivityLevel.MARCH, ActivityLevel.COMBAT)
                for key in saved_activity
            )
            stationary_consistent = (
                not unit_had_open_window
                or saved_inactive > 0.0
                or has_move_or_combat
                or saved_boundary == unit_pos
            )
            can_restore_lr_meta = (
                saved_eligible <= lr_elapsed
                and last_boundary <= lr_elapsed
                and math.isclose(saved_accounted, expected_accounted)
                and math.isclose(
                    recorded_open,
                    expected_open,
                    rel_tol=0.0,
                    abs_tol=1e-9,
                )
                and unit_pos == saved_observed
                and (accumulator > 0.0 or saved_observed == saved_boundary)
                and stationary_consistent
            )

        if can_restore_lr_meta and lr_meta is not None:
            next_state["unit_eligible_from_seconds"][uid] = float(
                lr_meta["eligible_from_seconds"],
            )
            next_state["unit_last_accounted_seconds"][uid] = float(
                lr_meta["last_accounted_seconds"],
            )
            next_state["unit_interval_activity_seconds"][uid] = copy.deepcopy(
                lr_meta["interval_activity_seconds"],
            )
            next_state["unit_interval_inactive_seconds"][uid] = float(
                lr_meta["interval_inactive_seconds"],
            )
            next_state["last_observed_positions"][uid] = list(
                lr_meta["last_observed_position"],
            )
            next_state["last_boundary_positions"][uid] = list(
                lr_meta["last_boundary_position"],
            )
        elif proxy_had_lr and (proxy_activity or proxy_inactive > 0.0):
            inherited_eligible = max(last_boundary, proxy_eligible)
            next_state["unit_eligible_from_seconds"][uid] = inherited_eligible
            next_state["unit_last_accounted_seconds"][uid] = inherited_eligible
            next_state["unit_interval_activity_seconds"][uid] = copy.deepcopy(
                proxy_activity,
            )
            next_state["unit_interval_inactive_seconds"][uid] = proxy_inactive
            next_state["last_observed_positions"][uid] = list(unit_pos)
            next_state["last_boundary_positions"][uid] = list(unit_pos)
        else:
            next_state["unit_eligible_from_seconds"][uid] = lr_elapsed
            next_state["unit_last_accounted_seconds"][uid] = max(
                last_boundary,
                lr_elapsed,
            )
            next_state["unit_interval_activity_seconds"][uid] = {}
            next_state["unit_interval_inactive_seconds"][uid] = 0.0
            next_state["last_observed_positions"][uid] = list(unit_pos)
            next_state["last_boundary_positions"][uid] = list(unit_pos)

        node_pos = list(next_state["last_boundary_positions"][uid])
        unit_node_id = f"unit:{uid}"
        network_state["nodes"][unit_node_id] = {
            "node_id": unit_node_id,
            "position": list(node_pos),
            "node_type": "UNIT",
            "linked_id": uid,
            "echelon_level": 0,
            "infrastructure_id": None,
            "throughput_tons_per_hour": 100.0,
            "side": side,
        }
        saved_route_conditions = (
            lr_meta["route_conditions"] if lr_meta is not None else {}
        )
        for template in logistics_runtime._matching_templates(profile):
            depot = logistics_runtime.stockpile_manager.get_depot(template.depot_id)
            distance_m = math.dist(node_pos, depot.position)
            route_id = f"{template.route_id}:{uid}"
            condition = saved_route_conditions.get(
                template.route_id,
                float(template.condition),
            )
            network_state["routes"][route_id] = {
                "route_id": route_id,
                "from_node": f"depot:{template.depot_id}",
                "to_node": unit_node_id,
                "transport_mode": int(template.transport_mode_value),
                "distance_m": distance_m,
                "capacity_tons_per_hour": float(template.capacity_tons_per_hour),
                "base_transit_time_hours": (
                    distance_m / (template.transport_speed_kph * 1000.0)
                ),
                "condition": float(condition),
                "current_flow_tons_per_hour": 0.0,
                "infrastructure_ids": [],
                "transport_speed_kph": float(template.transport_speed_kph),
            }

    expected_weapon_states: dict[str, tuple[tuple[Any, Mapping[str, Any]], ...]] | None = None
    if post_weapons is not None:
        expected_weapon_states = {
            uid: tuple(
                (att, att.weapon.get_state())
                for att in post_weapons.get(uid, ())
            )
            for uid in post_roster
        }
    elif restored_weapons is not None:
        expected_weapon_states = {
            uid: tuple(
                (att, att.weapon.get_state())
                for att in restored_weapons.get(uid, ())
            )
            for uid in restored_units
        }
    replacement_plan = logistics_runtime.stage_state(
        next_state,
        expected_units=post_roster,
        expected_weapon_states=expected_weapon_states,
        expected_elapsed_seconds=lr_elapsed,
        allow_unaccounted_position_drift=True,
    )
    return rollback_plan, replacement_plan


@dataclass(frozen=True, slots=True)
class _CoordinatedSupplyMaintenancePlan:
    """Atomic combined supply + runtime-owned MaintenanceEngine commit plan."""

    supply_mode: str
    supply_plan: Any
    maintenance_plan: MaintenanceRestorePlan | None
    maintenance_live_units: Mapping[str, Unit] | None


def _active_aggregates_for_ctx(ctx: Any) -> dict[str, Any]:
    agg_eng = getattr(ctx, "aggregation_engine", None)
    raw_aggs = getattr(agg_eng, "_aggregates", None)
    return dict(raw_aggs) if isinstance(raw_aggs, Mapping) else {}


def _aggregate_constituent_maps(
    active_aggregates: Mapping[str, Any],
) -> tuple[
    dict[str, tuple[str, ...]],
    dict[str, dict[str, dict[str, dict[str, Any]]]],
]:
    constituents: dict[str, tuple[str, ...]] = {}
    archived_eq: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for aid, agg in sorted(active_aggregates.items()):
        c_ids: list[str] = []
        eq_by_uid: dict[str, dict[str, dict[str, Any]]] = {}
        for snap in getattr(agg, "constituent_snapshots", ()):
            u_state = snap.unit_state
            uid = u_state["entity_id"]
            c_ids.append(uid)
            eq_by_uid[uid] = {
                eq["equipment_id"]: eq for eq in u_state["equipment"]
            }
        constituents[aid] = tuple(c_ids)
        archived_eq[aid] = eq_by_uid
    return constituents, archived_eq


def _stage_maintenance_aggregation(
    ctx: Any,
    *,
    agg_id: str,
    constituent_ids: Sequence[str],
    snapshots: Sequence[Any],
    post_roster: Mapping[str, Unit],
    post_stockpile_state: Mapping[str, Any] | None,
) -> tuple[
    tuple[MaintenanceRestorePlan, Mapping[str, Unit]] | None,
    tuple[MaintenanceRestorePlan, Mapping[str, Unit]] | None,
]:
    """Stage rollback and replacement MaintenanceEngine plans for aggregation."""
    maint = getattr(ctx, "maintenance_engine", None)
    if maint is None or not getattr(maint, "runtime_owned", False):
        return None, None
    if type(maint) is not MaintenanceEngine:
        raise ValueError(
            "Aggregation requires an exact MaintenanceEngine owner",
        )

    current_state = maint.get_state()
    pre_roster = {
        unit.entity_id: unit
        for side_units in ctx.units_by_side.values()
        for unit in side_units
    }
    pre_aggs = _active_aggregates_for_ctx(ctx)
    pre_agg_constituents, pre_archived_eq = _aggregate_constituent_maps(pre_aggs)
    pre_live_units = {
        uid: unit
        for uid, unit in pre_roster.items()
        if uid not in pre_agg_constituents
    }
    rollback_plan = maint.stage_state(
        current_state,
        expected_units=pre_roster,
        expected_aggregate_constituents=pre_agg_constituents,
        expected_archived_equipment_states=pre_archived_eq,
    )

    next_state = copy.deepcopy(current_state)
    if (
        agg_id in next_state["suspended_archives"]
        or agg_id in next_state["records"]
    ):
        raise ValueError(
            f"MaintenanceEngine already contains aggregate {agg_id!r}",
        )
    archived_records: dict[str, dict[str, Any]] = {}
    archived_speeds: dict[str, float] = {}
    for uid in sorted(constituent_ids):
        if (
            uid not in next_state["records"]
            or uid not in next_state["unit_base_max_speeds"]
        ):
            raise ValueError(
                "Runtime-owned MaintenanceEngine is missing active "
                f"constituent {uid!r}",
            )
        archived_records[uid] = next_state["records"].pop(uid)
        archived_speeds[uid] = next_state["unit_base_max_speeds"].pop(uid)
    next_state["suspended_archives"][agg_id] = {
        "records": archived_records,
        "unit_base_max_speeds": archived_speeds,
    }

    post_agg_constituents = dict(pre_agg_constituents)
    post_agg_constituents[agg_id] = tuple(sorted(constituent_ids))
    post_archived_eq = dict(pre_archived_eq)
    post_archived_eq[agg_id] = {
        snap.unit_state["entity_id"]: {
            eq["equipment_id"]: eq for eq in snap.unit_state["equipment"]
        }
        for snap in snapshots
    }

    removed = set(constituent_ids)
    ctx_weapons = getattr(ctx, "unit_weapons", None)
    post_weapon_states: (
        dict[str, tuple[tuple[Any, Mapping[str, Any]], ...]] | None
    ) = None
    if isinstance(ctx_weapons, Mapping):
        post_weapon_states = {
            uid: tuple(
                (att, att.weapon.get_state())
                for att in ctx_weapons.get(uid, ())
            )
            for uid in post_roster
            if uid not in removed and uid not in post_agg_constituents
        }
    ctx_sensors = getattr(ctx, "unit_sensors", None)
    post_sensor_states: (
        dict[str, tuple[tuple[Any, Mapping[str, Any]], ...]] | None
    ) = None
    if isinstance(ctx_sensors, Mapping):
        post_sensor_states = {
            uid: tuple(
                (sensor, sensor.get_state())
                for sensor in ctx_sensors.get(uid, ())
            )
            for uid in post_roster
            if uid not in removed and uid not in post_agg_constituents
        }

    replacement_plan = maint.stage_state(
        next_state,
        expected_units=post_roster,
        expected_weapon_states=post_weapon_states,
        expected_sensor_states=post_sensor_states,
        expected_stockpile_state=post_stockpile_state,
        expected_aggregate_constituents=post_agg_constituents,
        expected_archived_equipment_states=post_archived_eq,
    )
    post_live_units = {
        uid: unit
        for uid, unit in post_roster.items()
        if uid not in post_agg_constituents
    }
    return (rollback_plan, pre_live_units), (replacement_plan, post_live_units)


def _stage_maintenance_disaggregation(
    ctx: Any,
    *,
    agg_id: str,
    restored_units: Mapping[str, Unit],
    restored_weapons: Mapping[str, tuple[WeaponAttachment, ...]] | None,
    post_roster: Mapping[str, Unit],
    post_stockpile_state: Mapping[str, Any] | None,
) -> tuple[
    tuple[MaintenanceRestorePlan, Mapping[str, Unit]] | None,
    tuple[MaintenanceRestorePlan, Mapping[str, Unit]] | None,
]:
    """Stage rollback and restoration MaintenanceEngine plans for disaggregation."""
    maint = getattr(ctx, "maintenance_engine", None)
    if maint is None or not getattr(maint, "runtime_owned", False):
        return None, None
    if type(maint) is not MaintenanceEngine:
        raise ValueError(
            "Disaggregation requires an exact MaintenanceEngine owner",
        )

    current_state = maint.get_state()
    pre_roster = {
        unit.entity_id: unit
        for side_units in ctx.units_by_side.values()
        for unit in side_units
    }
    pre_aggs = _active_aggregates_for_ctx(ctx)
    pre_agg_constituents, pre_archived_eq = _aggregate_constituent_maps(pre_aggs)
    pre_live_units = {
        uid: unit
        for uid, unit in pre_roster.items()
        if uid not in pre_agg_constituents
    }
    rollback_plan = maint.stage_state(
        current_state,
        expected_units=pre_roster,
        expected_aggregate_constituents=pre_agg_constituents,
        expected_archived_equipment_states=pre_archived_eq,
    )

    next_state = copy.deepcopy(current_state)
    archive = next_state["suspended_archives"].pop(agg_id, None)
    if archive is None:
        raise ValueError(
            f"MaintenanceEngine is missing suspended archive for {agg_id!r}",
        )
    if set(archive["records"]) != set(restored_units):
        raise ValueError(
            f"MaintenanceEngine suspended archive {agg_id!r} constituents "
            "disagree with disaggregated units",
        )

    threshold = maint.config.deadline_condition_threshold
    sim_time = float(maint.sim_time)
    for uid in sorted(restored_units):
        unit = restored_units[uid]
        unit_recs = archive["records"][uid]
        base_speed = float(archive["unit_base_max_speeds"][uid])
        eq_by_id = {eq.equipment_id: eq for eq in unit.equipment}
        if set(unit_recs) != set(eq_by_id):
            raise ValueError(
                f"Archived maintenance equipment for {uid!r} disagrees with "
                "disaggregated Unit.equipment",
            )
        for eq_id, rec in sorted(unit_recs.items()):
            eq = eq_by_id[eq_id]
            rec["condition"] = float(eq.condition)
            if not eq.operational or eq.condition <= threshold:
                eq.operational = False
                rec["operational"] = False
                prev_status = MaintenanceStatus(int(rec["status"]))
                if prev_status in (
                    MaintenanceStatus.OPERATIONAL,
                    MaintenanceStatus.MAINTENANCE_DUE,
                ):
                    rec["status"] = int(MaintenanceStatus.AWAITING_PARTS)
                    rec["fault_detected_time_hours"] = sim_time
                    rec["priority"] = int(
                        maintenance_priority_for(
                            MaintenanceStatus.AWAITING_PARTS,
                            eq.category,
                        ),
                    )
                    rec["parts_shortage_reported"] = False
                    rec["last_failure_reason"] = None
            else:
                rec["operational"] = True

        propulsion_recs = [
            r
            for r in unit_recs.values()
            if r["equipment_category"] == int(EquipmentCategory.PROPULSION)
        ]
        if propulsion_recs:
            has_working_propulsion = any(
                int(r["status"])
                in (
                    int(MaintenanceStatus.OPERATIONAL),
                    int(MaintenanceStatus.MAINTENANCE_DUE),
                )
                and bool(r["operational"])
                for r in propulsion_recs
            )
            if not has_working_propulsion:
                unit.max_speed = 0.0
                unit.speed = 0.0
            else:
                unit.max_speed = base_speed

        next_state["records"][uid] = unit_recs
        next_state["unit_base_max_speeds"][uid] = base_speed

    post_agg_constituents = {
        aid: c_ids
        for aid, c_ids in pre_agg_constituents.items()
        if aid != agg_id
    }
    post_archived_eq = {
        aid: eq_map
        for aid, eq_map in pre_archived_eq.items()
        if aid != agg_id
    }
    ctx_weapons = getattr(ctx, "unit_weapons", None)
    post_weapon_states: (
        dict[str, tuple[tuple[Any, Mapping[str, Any]], ...]] | None
    ) = None
    if isinstance(ctx_weapons, Mapping):
        merged_weapons = {
            uid: atts for uid, atts in ctx_weapons.items() if uid != agg_id
        }
        if restored_weapons is not None:
            merged_weapons.update(restored_weapons)
        post_weapon_states = {
            uid: tuple(
                (att, att.weapon.get_state())
                for att in merged_weapons.get(uid, ())
            )
            for uid in post_roster
            if uid not in post_agg_constituents
        }

    replacement_plan = maint.stage_state(
        next_state,
        expected_units=post_roster,
        expected_weapon_states=post_weapon_states,
        expected_stockpile_state=post_stockpile_state,
        expected_aggregate_constituents=post_agg_constituents,
        expected_archived_equipment_states=post_archived_eq,
    )
    post_live_units = {
        uid: unit
        for uid, unit in post_roster.items()
        if uid not in post_agg_constituents
    }
    return (rollback_plan, pre_live_units), (replacement_plan, post_live_units)


def _stage_raw_supply_aggregation(
    ctx: Any,
    *,
    agg_id: str,
    proxy: Unit,
    constituent_ids: Sequence[str],
    snapshots: Sequence[Any],
    post_roster: Mapping[str, Unit],
) -> tuple[str, Any, Any]:
    """Stage rollback and replacement supply state for aggregation."""
    logistics_runtime = getattr(ctx, "logistics_runtime", None)
    if logistics_runtime is not None and getattr(logistics_runtime, "enabled", False):
        ctx_weapons = getattr(ctx, "unit_weapons", None)
        post_weapons: dict[str, Sequence[WeaponAttachment]] | None = None
        if isinstance(ctx_weapons, Mapping):
            removed = set(constituent_ids)
            post_weapons = {
                uid: atts
                for uid, atts in ctx_weapons.items()
                if uid not in removed
            }
        rollback_plan, replacement_plan = _stage_logistics_runtime_aggregation(
            logistics_runtime,
            agg_id=agg_id,
            proxy=proxy,
            constituent_ids=constituent_ids,
            snapshots=snapshots,
            post_roster=post_roster,
            post_weapons=post_weapons,
            elapsed_seconds=_current_elapsed_seconds(ctx),
        )
        return "logistics_runtime", rollback_plan, replacement_plan

    stockpile = getattr(ctx, "stockpile_manager", None)
    if stockpile is None:
        if any(snap.supply_inventory is not None for snap in snapshots):
            raise ValueError(
                "Constituent supply snapshots require a StockpileManager owner",
            )
        return "none", None, None

    if not any(snap.supply_inventory is not None for snap in snapshots):
        return "none", None, None

    before_state = stockpile.get_state()
    next_state = copy.deepcopy(before_state)
    for uid in constituent_ids:
        next_state["unit_inventories"].pop(uid, None)
        next_state["unit_max_supplies"].pop(uid, None)
    combined_items, combined_max = _combine_constituent_supply_for_proxy(
        snapshots,
        average=False,
    )
    if combined_items:
        next_state["unit_inventories"][agg_id] = {"items": combined_items}
        if combined_max:
            next_state["unit_max_supplies"][agg_id] = combined_max
    # Preflight on an isolated copy before returning.
    staged = copy.copy(stockpile)
    staged.set_state(copy.deepcopy(next_state))
    return "stockpile", before_state, next_state


def stage_supply_aggregation(
    ctx: Any,
    *,
    agg_id: str,
    proxy: Unit,
    constituent_ids: Sequence[str],
    snapshots: Sequence[Any],
    post_roster: Mapping[str, Unit],
) -> tuple[str, Any, Any]:
    """Stage rollback and replacement supply + maintenance state for aggregation.

    Returns ``(mode, before_plan_or_state, after_plan_or_state)`` where
    ``mode`` is ``"none"``, ``"logistics_runtime"``, ``"stockpile"``, or
    ``"coordinated_supply_maintenance"``.
    """
    supply_mode, supply_before, supply_after = _stage_raw_supply_aggregation(
        ctx,
        agg_id=agg_id,
        proxy=proxy,
        constituent_ids=constituent_ids,
        snapshots=snapshots,
        post_roster=post_roster,
    )
    post_stockpile_state: Mapping[str, Any] | None = None
    if supply_mode == "logistics_runtime":
        post_stockpile_state = supply_after.stockpile_state
    elif supply_mode == "stockpile":
        post_stockpile_state = supply_after
    else:
        sp = getattr(ctx, "stockpile_manager", None)
        if sp is not None and callable(getattr(sp, "get_state", None)):
            post_stockpile_state = sp.get_state()

    maint_before, maint_after = _stage_maintenance_aggregation(
        ctx,
        agg_id=agg_id,
        constituent_ids=constituent_ids,
        snapshots=snapshots,
        post_roster=post_roster,
        post_stockpile_state=post_stockpile_state,
    )
    if maint_before is None or maint_after is None:
        return supply_mode, supply_before, supply_after
    return (
        "coordinated_supply_maintenance",
        _CoordinatedSupplyMaintenancePlan(
            supply_mode=supply_mode,
            supply_plan=supply_before,
            maintenance_plan=maint_before[0],
            maintenance_live_units=maint_before[1],
        ),
        _CoordinatedSupplyMaintenancePlan(
            supply_mode=supply_mode,
            supply_plan=supply_after,
            maintenance_plan=maint_after[0],
            maintenance_live_units=maint_after[1],
        ),
    )


def _stage_raw_supply_disaggregation(
    ctx: Any,
    *,
    agg_id: str,
    proxy: Unit,
    snapshots: Sequence[Any],
    restored_units: Mapping[str, Unit],
    restored_weapons: Mapping[str, tuple[WeaponAttachment, ...]] | None = None,
    post_roster: Mapping[str, Unit],
    attrition: AggregationAttrition,
) -> tuple[str, Any, Any]:
    """Stage rollback and restoration supply state for disaggregation."""
    logistics_runtime = getattr(ctx, "logistics_runtime", None)
    if logistics_runtime is not None and getattr(logistics_runtime, "enabled", False):
        ctx_weapons = getattr(ctx, "unit_weapons", None)
        post_weapons: dict[str, Sequence[WeaponAttachment]] | None = None
        if isinstance(ctx_weapons, Mapping):
            post_weapons = {
                uid: atts
                for uid, atts in ctx_weapons.items()
                if uid != agg_id
            }
            if restored_weapons is not None:
                post_weapons.update(restored_weapons)
        rollback_plan, replacement_plan = _stage_logistics_runtime_disaggregation(
            logistics_runtime,
            agg_id=agg_id,
            proxy=proxy,
            snapshots=snapshots,
            restored_units=restored_units,
            restored_weapons=restored_weapons,
            post_roster=post_roster,
            post_weapons=post_weapons,
            attrition=attrition,
            elapsed_seconds=_current_elapsed_seconds(ctx),
        )
        return "logistics_runtime", rollback_plan, replacement_plan

    stockpile = getattr(ctx, "stockpile_manager", None)
    has_supply_snapshots = any(
        snap.supply_inventory is not None for snap in snapshots
    )
    if stockpile is None:
        if has_supply_snapshots:
            raise ValueError(
                "Restoring constituent supply snapshots requires StockpileManager",
            )
        return "none", None, None

    if not has_supply_snapshots and not stockpile.has_unit_inventory(agg_id):
        return "none", None, None

    before_state = stockpile.get_state()
    next_state = copy.deepcopy(before_state)

    # Propagate any direct consumption on the standalone proxy inventory.
    per_item_ratios: dict[tuple[str, str], float] | None = None
    if agg_id in next_state["unit_inventories"]:
        live_proxy_items = next_state["unit_inventories"][agg_id]["items"]
        baseline_sum, _ = _combine_constituent_supply_for_proxy(
            snapshots,
            average=False,
        )
        per_item_ratios = {}
        for cls_key, bucket in baseline_sum.items():
            for item_id, base_qty in bucket.items():
                live_qty = live_proxy_items.get(cls_key, {}).get(item_id, 0.0)
                if base_qty > 0.0:
                    per_item_ratios[(cls_key, item_id)] = live_qty / base_qty
                else:
                    per_item_ratios[(cls_key, item_id)] = 1.0
    next_state["unit_inventories"].pop(agg_id, None)
    next_state["unit_max_supplies"].pop(agg_id, None)

    supply_survival = 1.0 - attrition.supply_loss_fraction
    for snap in snapshots:
        if snap.supply_inventory is None:
            continue
        uid = snap.unit_state["entity_id"]
        scaled = _scale_supply_inventory(
            snap.supply_inventory,
            supply_scale=supply_survival,
            per_item_ratios=per_item_ratios,
        )
        next_state["unit_inventories"][uid] = {"items": scaled["items"]}
        if scaled["max_supplies"]:
            next_state["unit_max_supplies"][uid] = scaled["max_supplies"]
    staged = copy.copy(stockpile)
    staged.set_state(copy.deepcopy(next_state))
    return "stockpile", before_state, next_state


def stage_supply_disaggregation(
    ctx: Any,
    *,
    agg_id: str,
    proxy: Unit,
    snapshots: Sequence[Any],
    restored_units: Mapping[str, Unit],
    restored_weapons: Mapping[str, tuple[WeaponAttachment, ...]] | None = None,
    post_roster: Mapping[str, Unit],
    attrition: AggregationAttrition,
) -> tuple[str, Any, Any]:
    """Stage rollback and restoration supply + maintenance state for disaggregation."""
    supply_mode, supply_before, supply_after = _stage_raw_supply_disaggregation(
        ctx,
        agg_id=agg_id,
        proxy=proxy,
        snapshots=snapshots,
        restored_units=restored_units,
        restored_weapons=restored_weapons,
        post_roster=post_roster,
        attrition=attrition,
    )
    post_stockpile_state: Mapping[str, Any] | None = None
    if supply_mode == "logistics_runtime":
        post_stockpile_state = supply_after.stockpile_state
    elif supply_mode == "stockpile":
        post_stockpile_state = supply_after
    else:
        sp = getattr(ctx, "stockpile_manager", None)
        if sp is not None and callable(getattr(sp, "get_state", None)):
            post_stockpile_state = sp.get_state()

    maint_before, maint_after = _stage_maintenance_disaggregation(
        ctx,
        agg_id=agg_id,
        restored_units=restored_units,
        restored_weapons=restored_weapons,
        post_roster=post_roster,
        post_stockpile_state=post_stockpile_state,
    )
    if maint_before is None or maint_after is None:
        return supply_mode, supply_before, supply_after
    return (
        "coordinated_supply_maintenance",
        _CoordinatedSupplyMaintenancePlan(
            supply_mode=supply_mode,
            supply_plan=supply_before,
            maintenance_plan=maint_before[0],
            maintenance_live_units=maint_before[1],
        ),
        _CoordinatedSupplyMaintenancePlan(
            supply_mode=supply_mode,
            supply_plan=supply_after,
            maintenance_plan=maint_after[0],
            maintenance_live_units=maint_after[1],
        ),
    )


def commit_supply_plan(ctx: Any, mode: str, plan_or_state: Any) -> None:
    """Commit a previously staged supply/maintenance aggregation plan."""
    if mode == "none":
        return
    if mode == "coordinated_supply_maintenance":
        if not isinstance(plan_or_state, _CoordinatedSupplyMaintenancePlan):
            raise TypeError(
                "Expected _CoordinatedSupplyMaintenancePlan for coordinated commit",
            )
        if plan_or_state.supply_mode != "none":
            commit_supply_plan(
                ctx,
                plan_or_state.supply_mode,
                plan_or_state.supply_plan,
            )
        if plan_or_state.maintenance_plan is not None:
            ctx.maintenance_engine.commit_state(
                plan_or_state.maintenance_plan,
                live_units=plan_or_state.maintenance_live_units,
            )
        return
    if mode == "logistics_runtime":
        ctx.logistics_runtime.commit_state(plan_or_state)
        return
    if mode == "stockpile":
        ctx.stockpile_manager.set_state(copy.deepcopy(plan_or_state))
        return
    raise ValueError(f"Unknown supply coordination mode {mode!r}")


# ---------------------------------------------------------------------------
# Populated / uncoordinated owner validation (fail closed)
# ---------------------------------------------------------------------------


def _owner_state_dict(owner: Any, checkpoint_entry: Any) -> dict[str, Any] | None:
    if isinstance(checkpoint_entry, dict):
        return checkpoint_entry
    if owner is not None and callable(getattr(owner, "get_state", None)):
        state = owner.get_state()
        if isinstance(state, dict):
            return state
    return None


def _is_populated_empty_only_owner(
    name: str,
    owner: Any,
    checkpoint_entry: Any,
) -> bool:
    """Return True if an empty-only owner holds live or serialized per-unit state."""
    # Check both live owner and incoming checkpoint payload if both exist.
    states_to_check: list[dict[str, Any]] = []
    if owner is not None:
        if callable(getattr(owner, "get_state", None)):
            live_state = owner.get_state()
            if isinstance(live_state, dict):
                states_to_check.append(live_state)
            else:
                return True
        elif name == "order_execution":
            # Compatibility mocks without get_state() (e.g. Phase 85 tests).
            return bool(getattr(owner, "_records", True))
        else:
            return True
    if isinstance(checkpoint_entry, dict):
        states_to_check.append(checkpoint_entry)
    elif checkpoint_entry is not None:
        return True

    if name == "indirect_fire_engine":
        if owner is not None and getattr(
            owner,
            "has_declared_time_on_target_missions",
            False,
        ):
            return True
        for st in states_to_check:
            if st.get("time_on_target_missions") or st.get("missions") or st.get("plans"):
                return True
        return False

    if name == "medical_engine":
        if owner is not None and getattr(owner, "runtime_owned", False):
            return True
        for st in states_to_check:
            if st.get("runtime_owned") is True:
                return True
            for key in (
                "casualties",
                "facilities",
                "evacuation_assets",
                "evacuation_routes",
                "archived_casualties",
            ):
                if st.get(key):
                    return True
        return False

    if name == "unconventional_engine":
        if owner is not None and (
            getattr(owner, "concealment_enabled", False)
            or (
                callable(getattr(owner, "has_concealment_records", None))
                and owner.has_concealment_records()
            )
        ):
            return True
        for st in states_to_check:
            raw_conceal = st.get("concealment")
            if isinstance(raw_conceal, Mapping):
                if raw_conceal.get("enabled") is True or raw_conceal.get("records"):
                    return True
            elif raw_conceal is not None:
                return True
        return False

    populated_keys_by_owner: dict[str, tuple[str, ...]] = {
        "ato_engine": ("aircraft",),
        "roe_engine": ("unit_levels",),
        "order_execution": ("records",),
        "order_propagation": ("orders",),
        "ooda_engine": ("commanders",),
        "planning_engine": ("states",),
        "comms_engine": ("units", "links", "nets", "jamming_zones"),
        "medical_engine": ("casualties", "facilities"),
        "prisoner_engine": ("groups", "surrender_records"),
        "adaptation_engine": ("previous_assessments",),
        "carrier_ops_engine": ("aircraft_turnaround",),
    }
    keys = populated_keys_by_owner[name]
    for st in states_to_check:
        if name == "carrier_ops_engine" and st.get("sorties_launched", 0) != 0:
            return True
        for key in keys:
            if st.get(key):
                return True
    return False


def _fow_references_units(
    fow_state: Mapping[str, Any],
    unit_ids: Collection[str],
) -> bool:
    targets = set(unit_ids)
    if not targets:
        return False
    world_views = fow_state.get("world_views", {})
    if isinstance(world_views, Mapping):
        for view in world_views.values():
            if not isinstance(view, Mapping):
                continue
            contacts = view.get("contacts", {})
            if isinstance(contacts, Mapping) and (set(contacts) & targets):
                return True
    witnesses = fow_state.get("current_detection_witnesses", {})
    if isinstance(witnesses, Mapping):
        for side_witnesses in witnesses.values():
            if not isinstance(side_witnesses, list):
                continue
            for witness in side_witnesses:
                if isinstance(witness, Mapping) and (
                    witness.get("observer_unit_id") in targets
                    or witness.get("target_id") in targets
                ):
                    return True
    supports = fow_state.get("observer_track_supports", [])
    if isinstance(supports, list):
        for support in supports:
            if isinstance(support, Mapping):
                if (
                    support.get("observer_unit_id") in targets
                    or support.get("target_id") in targets
                ):
                    return True
    cadence = fow_state.get("cadence", {})
    if isinstance(cadence, Mapping):
        for key in ("attachments", "records", "phases", "last_observed"):
            bucket = cadence.get(key)
            if isinstance(bucket, Mapping):
                for entry_key in bucket:
                    if any(uid in str(entry_key) for uid in targets):
                        return True
            elif isinstance(bucket, list):
                for entry in bucket:
                    if isinstance(entry, Mapping) and (
                        entry.get("unit_id") in targets
                        or entry.get("observer_unit_id") in targets
                    ):
                        return True
    return False


def _detection_references_units(
    det_state: Mapping[str, Any],
    unit_ids: Collection[str],
) -> bool:
    targets = set(unit_ids)
    if not targets:
        return False
    scan_counts = det_state.get("scan_counts", {})
    if isinstance(scan_counts, Mapping):
        for key in scan_counts:
            if isinstance(key, str):
                parts = key.split("|")
                if any(part in targets for part in parts):
                    return True
            elif isinstance(key, (tuple, list)):
                if any(part in targets for part in key):
                    return True
    return False


def unsupported_aggregation_owner_names(
    ctx: Any,
    *,
    checkpoint_state: Mapping[str, Any] | None = None,
    referenced_unit_ids: Collection[str] = (),
) -> tuple[str, ...]:
    """Return every live or checkpoint owner incompatible with aggregation.

    Validates the context's checkpoint registry bindings, allows coordinated
    and global/stateless owners, allows empty per-unit C2/optional owners, and
    fails closed on any populated uncoordinated owner, forged loadout_builder,
    always-unsupported optional suite, or unrecognized ``*_engine`` attribute.
    """
    checkpoint_engines = getattr(ctx, "_checkpoint_engines", None)
    candidate_owners: dict[str, Any] = {}
    if callable(checkpoint_engines):
        owner_items = checkpoint_engines()
        if not isinstance(owner_items, tuple) or any(
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not item[0]
            for item in owner_items
        ):
            raise ValueError(
                "REM-016: context state-owner registry is malformed",
            )
        registry_names = tuple(name for name, _owner in owner_items)
        if len(registry_names) != len(set(registry_names)):
            raise ValueError(
                "REM-016: context state-owner registry contains duplicate names",
            )
        for name, owner in owner_items:
            if not hasattr(ctx, name) or getattr(ctx, name) is not owner:
                raise ValueError(
                    "REM-016: context state-owner registry binding disagrees "
                    f"with attribute {name!r}",
                )
        candidate_owners.update(owner_items)

    try:
        context_names = vars(ctx)
    except TypeError as exc:
        if not callable(checkpoint_engines):
            raise ValueError(
                "REM-016: context does not expose a state-owner registry",
            ) from exc
        context_names = {}

    candidate_names = set(_KNOWN_AGGREGATION_OWNER_NAMES)
    candidate_names.update(
        name for name in context_names if name.endswith("_engine")
    )
    if checkpoint_state is not None:
        candidate_names.update(
            name
            for name in checkpoint_state
            if isinstance(name, str)
            and (
                name in ALWAYS_UNSUPPORTED_AGGREGATION_OWNER_NAMES
                or name in EMPTY_ONLY_AGGREGATION_OWNER_NAMES
                or name.endswith("_engine")
            )
        )
    for name in candidate_names:
        candidate_owners.setdefault(name, getattr(ctx, name, None))

    unsupported: list[str] = []
    for name, owner in sorted(candidate_owners.items()):
        cp_entry = (
            checkpoint_state.get(name) if checkpoint_state is not None else None
        )
        if name == "loadout_builder":
            if owner is not None and type(owner) is not RuntimeLoadoutBuilder:
                unsupported.append(name)
            continue
        if name == "movement_diagnostics":
            if owner is not None and type(owner) is not MovementDiagnostics:
                unsupported.append(name)
            continue
        if name == "maintenance_engine":
            if owner is not None:
                if type(owner) is not MaintenanceEngine:
                    unsupported.append(name)
                    continue
                if not owner.runtime_owned and owner.get_state().get("records"):
                    unsupported.append(name)
                    continue
            if isinstance(cp_entry, Mapping):
                if (
                    not cp_entry.get("runtime_owned", False)
                    and cp_entry.get("records")
                ):
                    unsupported.append(name)
            elif cp_entry is not None:
                unsupported.append(name)
            continue
        if name == "fog_of_war":
            if referenced_unit_ids:
                for st in (
                    owner.get_state()
                    if owner is not None and callable(getattr(owner, "get_state", None))
                    else None,
                    cp_entry if isinstance(cp_entry, Mapping) else None,
                ):
                    if isinstance(st, Mapping) and _fow_references_units(
                        st,
                        referenced_unit_ids,
                    ):
                        unsupported.append(name)
                        break
            continue
        if name == "detection_engine":
            if referenced_unit_ids:
                for st in (
                    owner.get_state()
                    if owner is not None and callable(getattr(owner, "get_state", None))
                    else None,
                    cp_entry if isinstance(cp_entry, Mapping) else None,
                ):
                    if isinstance(st, Mapping) and _detection_references_units(
                        st,
                        referenced_unit_ids,
                    ):
                        unsupported.append(name)
                        break
            continue
        if name in COORDINATED_AGGREGATION_OWNER_NAMES:
            continue
        if name in GLOBAL_AGGREGATION_COMPATIBLE_OWNER_NAMES:
            continue
        if name in ALWAYS_UNSUPPORTED_AGGREGATION_OWNER_NAMES:
            if owner is not None or cp_entry is not None:
                unsupported.append(name)
            continue
        if name in EMPTY_ONLY_AGGREGATION_OWNER_NAMES:
            if _is_populated_empty_only_owner(name, owner, cp_entry):
                unsupported.append(name)
            continue
        # Fail closed for any unrecognized *_engine attribute.
        if owner is not None or cp_entry is not None:
            unsupported.append(name)

    return tuple(unsupported)
