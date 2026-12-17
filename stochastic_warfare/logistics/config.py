"""Strict scenario configuration for the production logistics runtime."""

from __future__ import annotations

import enum
import math
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from stochastic_warfare.logistics.consumption import ConsumptionConfig
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.logistics.supply_network import TransportMode


def _require_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be finite")
    return normalized


def _require_nonempty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be non-empty")
    if value != value.strip():
        raise ValueError(f"{field_name} must not contain surrounding whitespace")
    return value


class SupplyQuantityConfig(BaseModel):
    """One catalog-backed, item-native supply quantity."""

    model_config = ConfigDict(extra="forbid")

    supply_class: str
    item_id: str
    quantity: float

    @field_validator("supply_class")
    @classmethod
    def _known_supply_class(cls, value: str) -> str:
        value = _require_nonempty(value, "supply_class")
        if value not in SupplyClass.__members__:
            raise ValueError(
                "supply_class must be an exact SupplyClass name; "
                f"got {value!r}",
            )
        return value

    @field_validator("item_id")
    @classmethod
    def _nonempty_item_id(cls, value: str) -> str:
        return _require_nonempty(value, "item_id")

    @field_validator("quantity", mode="before")
    @classmethod
    def _positive_quantity(cls, value: Any) -> float:
        normalized = _require_number(value, "quantity")
        if normalized <= 0.0:
            raise ValueError("quantity must be positive")
        return normalized

    @model_validator(mode="after")
    def _validate_class_v_integer_rounds(self) -> SupplyQuantityConfig:
        if (
            self.supply_class == "CLASS_V"
            and float(int(self.quantity)) != self.quantity
        ):
            raise ValueError(
                "CLASS_V supply quantity must be a whole integer number of "
                f"rounds; got {self.quantity!r}",
            )
        return self

    @property
    def supply_class_value(self) -> int:
        """Return the integer ``SupplyClass`` value."""
        return int(SupplyClass[self.supply_class])


def _quantity_map(
    entries: list[SupplyQuantityConfig],
    field_name: str,
) -> dict[tuple[int, str], float]:
    result: dict[tuple[int, str], float] = {}
    for entry in entries:
        key = (entry.supply_class_value, entry.item_id)
        if key in result:
            raise ValueError(
                f"{field_name} contains duplicate supply item "
                f"{entry.supply_class}/{entry.item_id}",
            )
        result[key] = entry.quantity
    return result


class UnitLogisticsProfileConfig(BaseModel):
    """Initial, maximum, and activity supply quantities for one unit type."""

    model_config = ConfigDict(extra="forbid")

    side: str
    unit_type: str
    initial_inventory: list[SupplyQuantityConfig]
    maximum_inventory: list[SupplyQuantityConfig]
    idle_consumption_per_hour: list[SupplyQuantityConfig]
    defense_consumption_per_hour: list[SupplyQuantityConfig] | None = None
    march_consumption_per_hour: list[SupplyQuantityConfig] | None = None
    combat_consumption_per_hour: list[SupplyQuantityConfig] | None = None

    @field_validator("side", "unit_type")
    @classmethod
    def _nonempty_identifiers(cls, value: str, info: Any) -> str:
        return _require_nonempty(value, info.field_name)

    @model_validator(mode="after")
    def _validate_inventory_contract(self) -> UnitLogisticsProfileConfig:
        initial = _quantity_map(self.initial_inventory, "initial_inventory")
        maximum = _quantity_map(self.maximum_inventory, "maximum_inventory")
        idle = _quantity_map(
            self.idle_consumption_per_hour,
            "idle_consumption_per_hour",
        )
        if not maximum:
            raise ValueError("maximum_inventory must contain at least one item")
        for key, quantity in initial.items():
            if key not in maximum:
                raise ValueError(
                    "initial_inventory items must also appear in "
                    "maximum_inventory",
                )
            if quantity > maximum[key]:
                raise ValueError(
                    "initial_inventory quantity must not exceed "
                    "maximum_inventory",
                )
        missing_idle = sorted(set(idle) - set(maximum))
        if missing_idle:
            raise ValueError(
                "idle_consumption_per_hour items must also appear in "
                f"maximum_inventory: {missing_idle!r}",
            )
        for field_name in (
            "defense_consumption_per_hour",
            "march_consumption_per_hour",
            "combat_consumption_per_hour",
        ):
            entries = getattr(self, field_name)
            if entries is None:
                continue
            rate_map = _quantity_map(entries, field_name)
            missing = sorted(set(rate_map) - set(maximum))
            if missing:
                raise ValueError(
                    f"{field_name} items must also appear in "
                    f"maximum_inventory: {missing!r}",
                )
        return self


class RouteTemplateConfig(BaseModel):
    """One explicit same-side direct depot-to-unit route template."""

    model_config = ConfigDict(extra="forbid")

    route_id: str
    side: str
    depot_id: str
    unit_types: list[str]
    transport_mode: str
    transport_speed_kph: float
    capacity_tons_per_hour: float
    condition: float = 1.0

    @field_validator("route_id", "side", "depot_id")
    @classmethod
    def _nonempty_identifiers(cls, value: str, info: Any) -> str:
        return _require_nonempty(value, info.field_name)

    @field_validator("unit_types")
    @classmethod
    def _valid_unit_types(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("unit_types must contain at least one unit type")
        normalized = [
            _require_nonempty(unit_type, "unit_types entry")
            for unit_type in value
        ]
        if len(normalized) != len(set(normalized)):
            raise ValueError("unit_types must not contain duplicates")
        return normalized

    @field_validator("transport_mode")
    @classmethod
    def _known_transport_mode(cls, value: str) -> str:
        value = _require_nonempty(value, "transport_mode")
        if value not in TransportMode.__members__:
            raise ValueError(
                "transport_mode must be an exact TransportMode name; "
                f"got {value!r}",
            )
        return value

    @field_validator(
        "transport_speed_kph",
        "capacity_tons_per_hour",
        mode="before",
    )
    @classmethod
    def _positive_rates(cls, value: Any, info: Any) -> float:
        normalized = _require_number(value, info.field_name)
        if normalized <= 0.0:
            raise ValueError(f"{info.field_name} must be positive")
        return normalized

    @field_validator("condition", mode="before")
    @classmethod
    def _valid_condition(cls, value: Any) -> float:
        normalized = _require_number(value, "condition")
        if not 0.0 <= normalized <= 1.0:
            raise ValueError("condition must be in [0, 1]")
        return normalized

    @property
    def transport_mode_value(self) -> TransportMode:
        """Return the configured transport mode enum."""
        return TransportMode[self.transport_mode]


class MaintenanceLogisticsConfig(BaseModel):
    """Opt-in automatic maintenance and Class IX spares lifecycle settings.

    Note: ``repair_time_hours`` remains owned exclusively by
    ``EraRuntimeContract`` and cannot be overridden here.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    auto_repair: bool = True
    base_mtbf_hours: float | None = None
    deferred_maintenance_multiplier: float | None = None
    spare_parts_per_repair: float | None = None
    environmental_stress_multiplier: float | None = None
    environmental_stress_threshold_c: float | None = None
    cold_stress_threshold_c: float | None = None
    maintenance_due_fraction: float | None = None
    condition_restored_after_repair: float | None = None
    deadline_condition_threshold: float = 0.0
    parts_wait_deadline_hours: float = 24.0
    max_concurrent_repairs_per_unit: int = 1
    use_weibull: bool | None = None
    weibull_shape_k: float | None = None

    @field_validator("enabled", "auto_repair", mode="before")
    @classmethod
    def _strict_required_bool(cls, value: Any, info: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be boolean")
        return value

    @field_validator("use_weibull", mode="before")
    @classmethod
    def _strict_optional_bool(cls, value: Any) -> bool | None:
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("use_weibull must be boolean")
        return value

    @field_validator(
        "base_mtbf_hours",
        "spare_parts_per_repair",
        "weibull_shape_k",
        mode="before",
    )
    @classmethod
    def _optional_positive_finite(cls, value: Any, info: Any) -> float | None:
        if value is None:
            return None
        normalized = _require_number(value, info.field_name)
        if normalized <= 0.0:
            raise ValueError(f"{info.field_name} must be positive")
        return normalized

    @field_validator(
        "deferred_maintenance_multiplier",
        "environmental_stress_multiplier",
        mode="before",
    )
    @classmethod
    def _optional_multiplier_ge_one(
        cls,
        value: Any,
        info: Any,
    ) -> float | None:
        if value is None:
            return None
        normalized = _require_number(value, info.field_name)
        if normalized < 1.0:
            raise ValueError(f"{info.field_name} must be >= 1.0")
        return normalized

    @field_validator(
        "environmental_stress_threshold_c",
        "cold_stress_threshold_c",
        mode="before",
    )
    @classmethod
    def _optional_temperature(cls, value: Any, info: Any) -> float | None:
        if value is None:
            return None
        return _require_number(value, info.field_name)

    @field_validator(
        "maintenance_due_fraction",
        "condition_restored_after_repair",
        mode="before",
    )
    @classmethod
    def _optional_unit_open_closed(cls, value: Any, info: Any) -> float | None:
        if value is None:
            return None
        normalized = _require_number(value, info.field_name)
        if not 0.0 < normalized <= 1.0:
            raise ValueError(f"{info.field_name} must be in (0, 1]")
        return normalized

    @field_validator("deadline_condition_threshold", mode="before")
    @classmethod
    def _valid_deadline_threshold(cls, value: Any) -> float:
        normalized = _require_number(value, "deadline_condition_threshold")
        if not 0.0 <= normalized < 1.0:
            raise ValueError("deadline_condition_threshold must be in [0, 1)")
        return normalized

    @field_validator("parts_wait_deadline_hours", mode="before")
    @classmethod
    def _valid_parts_wait_deadline(cls, value: Any) -> float:
        normalized = _require_number(value, "parts_wait_deadline_hours")
        if normalized <= 0.0:
            raise ValueError("parts_wait_deadline_hours must be positive")
        return normalized

    @field_validator("max_concurrent_repairs_per_unit", mode="before")
    @classmethod
    def _valid_max_concurrent_repairs(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(
                "max_concurrent_repairs_per_unit must be a positive integer",
            )
        return value

    @model_validator(mode="after")
    def _validate_temperature_ordering(self) -> MaintenanceLogisticsConfig:
        hot = (
            45.0
            if self.environmental_stress_threshold_c is None
            else self.environmental_stress_threshold_c
        )
        cold = (
            -20.0
            if self.cold_stress_threshold_c is None
            else self.cold_stress_threshold_c
        )
        if cold >= hot:
            raise ValueError(
                "cold_stress_threshold_c must be less than "
                "environmental_stress_threshold_c",
            )
        restored = (
            0.95
            if self.condition_restored_after_repair is None
            else self.condition_restored_after_repair
        )
        if restored <= self.deadline_condition_threshold:
            raise ValueError(
                "condition_restored_after_repair must exceed "
                "deadline_condition_threshold",
            )
        return self


def _require_strict_int(
    value: Any,
    field_name: str,
    *,
    min_value: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be a strict integer")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}")
    return value


def _require_strict_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be boolean")
    return value


def _require_bounded_number(
    value: Any,
    field_name: str,
    *,
    min_value: float | None = None,
    min_exclusive: bool = False,
    max_value: float | None = None,
) -> float:
    normalized = _require_number(value, field_name)
    if min_value is not None:
        if min_exclusive and normalized <= min_value:
            raise ValueError(f"{field_name} must be > {min_value:g}")
        if not min_exclusive and normalized < min_value:
            raise ValueError(f"{field_name} must be >= {min_value:g}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{field_name} must be <= {max_value:g}")
    return normalized


class TriagePolicy(str, enum.Enum):
    """Doctrinal triage scheduling discipline (ATP 4-02.2 / FM 4-02)."""

    STANDARD_NATO = "STANDARD_NATO"
    REVERSE_MASS_CASUALTY = "REVERSE_MASS_CASUALTY"


class EvacuationMode(str, enum.Enum):
    """Medical evacuation transport asset class (ATP 4-02.2)."""

    GROUND_AMBULANCE = "GROUND_AMBULANCE"
    AIR_MEDEVAC = "AIR_MEDEVAC"
    LITTER_CARRY = "LITTER_CARRY"


_MEDICAL_FACILITY_TYPE_NAMES: frozenset[str] = frozenset({
    "AID_STATION",
    "FIELD_HOSPITAL",
    "REAR_HOSPITAL",
})

_MEDICAL_FACILITY_ROLE_ORDER: dict[str, int] = {
    "AID_STATION": 1,
    "FIELD_HOSPITAL": 2,
    "REAR_HOSPITAL": 3,
}


class MedicalFacilityConfig(BaseModel):
    """Strict scenario declaration for one Role 1–3 medical treatment facility."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    facility_id: str
    side: str
    facility_type: str
    position: list[float]
    staff_count: int
    supply_depot_id: str
    capacity: int | None = None
    condition: float = 1.0

    @field_validator("facility_id", "side", "supply_depot_id")
    @classmethod
    def _nonempty_ids(cls, value: str, info: Any) -> str:
        return _require_nonempty(value, info.field_name)

    @field_validator("facility_type")
    @classmethod
    def _known_facility_type(cls, value: str) -> str:
        value = _require_nonempty(value, "facility_type")
        if value not in _MEDICAL_FACILITY_TYPE_NAMES:
            raise ValueError(
                "facility_type must be one of "
                f"{sorted(_MEDICAL_FACILITY_TYPE_NAMES)}; got {value!r}",
            )
        return value

    @field_validator("position", mode="before")
    @classmethod
    def _valid_enu_position(cls, value: Any) -> list[float]:
        if not isinstance(value, (list, tuple)) or len(value) not in (2, 3):
            raise ValueError(
                "position must contain [easting, northing] and optional altitude",
            )
        return [
            _require_number(coord, f"position[{idx}]")
            for idx, coord in enumerate(value)
        ]

    @field_validator("capacity", mode="before")
    @classmethod
    def _valid_capacity(cls, value: Any) -> int | None:
        if value is None:
            return None
        return _require_strict_int(value, "capacity", min_value=1)

    @field_validator("staff_count", mode="before")
    @classmethod
    def _valid_staff_count(cls, value: Any) -> int:
        return _require_strict_int(value, "staff_count", min_value=1)

    @field_validator("condition", mode="before")
    @classmethod
    def _valid_condition(cls, value: Any) -> float:
        return _require_bounded_number(
            value,
            "condition",
            min_value=0.0,
            max_value=1.0,
        )

    @model_validator(mode="after")
    def _staff_within_capacity(self) -> MedicalFacilityConfig:
        if self.capacity is not None and self.staff_count > self.capacity:
            raise ValueError(
                f"medical facility {self.facility_id!r} staff_count "
                f"({self.staff_count}) cannot exceed capacity ({self.capacity})",
            )
        return self


class EvacuationAssetConfig(BaseModel):
    """Strict scenario declaration for a medical evacuation asset pool."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    asset_id: str
    side: str
    mode: str
    speed_mps: float
    patient_capacity: int
    loading_delay_seconds: float = 300.0
    max_range_m: float | None = None

    @field_validator("asset_id", "side")
    @classmethod
    def _nonempty_ids(cls, value: str, info: Any) -> str:
        return _require_nonempty(value, info.field_name)

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, value: str) -> str:
        value = _require_nonempty(value, "mode")
        if value not in EvacuationMode.__members__:
            raise ValueError(
                "mode must be one of "
                f"{sorted(EvacuationMode.__members__)}; got {value!r}",
            )
        return value

    @field_validator("speed_mps", mode="before")
    @classmethod
    def _positive_speed(cls, value: Any) -> float:
        return _require_bounded_number(
            value,
            "speed_mps",
            min_value=0.0,
            min_exclusive=True,
        )

    @field_validator("patient_capacity", mode="before")
    @classmethod
    def _positive_patient_capacity(cls, value: Any) -> int:
        return _require_strict_int(value, "patient_capacity", min_value=1)

    @field_validator("loading_delay_seconds", mode="before")
    @classmethod
    def _nonnegative_delay(cls, value: Any) -> float:
        return _require_bounded_number(
            value,
            "loading_delay_seconds",
            min_value=0.0,
        )

    @field_validator("max_range_m", mode="before")
    @classmethod
    def _valid_max_range(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _require_bounded_number(
            value,
            "max_range_m",
            min_value=0.0,
            min_exclusive=True,
        )


class EvacuationRouteConfig(BaseModel):
    """Strict evacuation corridor from point of injury or lower-role MTF."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    route_id: str
    side: str
    asset_id: str
    to_facility_id: str
    from_facility_id: str | None = None
    unit_types: list[str] | None = None
    condition: float = 1.0

    @field_validator("route_id", "side", "asset_id", "to_facility_id")
    @classmethod
    def _nonempty_ids(cls, value: str, info: Any) -> str:
        return _require_nonempty(value, info.field_name)

    @field_validator("from_facility_id")
    @classmethod
    def _valid_from_facility(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _require_nonempty(value, "from_facility_id")

    @field_validator("unit_types")
    @classmethod
    def _valid_unit_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("unit_types must be non-empty when provided")
        normalized = [
            _require_nonempty(unit_type, "unit_types entry")
            for unit_type in value
        ]
        if len(normalized) != len(set(normalized)):
            raise ValueError("unit_types must not contain duplicates")
        return normalized

    @field_validator("condition", mode="before")
    @classmethod
    def _valid_condition(cls, value: Any) -> float:
        return _require_bounded_number(
            value,
            "condition",
            min_value=0.0,
            max_value=1.0,
        )

    @model_validator(mode="after")
    def _validate_endpoints(self) -> EvacuationRouteConfig:
        if self.from_facility_id is not None:
            if self.from_facility_id == self.to_facility_id:
                raise ValueError(
                    f"evacuation route {self.route_id!r} cannot loop to itself",
                )
            if self.unit_types is not None:
                raise ValueError(
                    f"evacuation route {self.route_id!r} cannot declare "
                    "unit_types on an inter-facility corridor",
                )
        return self


class ClassVIIIConsumptionProfileConfig(BaseModel):
    """Per-casualty Class VIII consumption requirements (JP 4-02 / ATP 4-02.1)."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    minor: dict[str, float] = Field(
        default_factory=lambda: {"medical_kit_basic": 1.0},
    )
    serious: dict[str, float] = Field(
        default_factory=lambda: {
            "medical_kit_basic": 1.0,
            "blood_unit": 2.0,
            "surgical_supplies": 0.5,
        },
    )
    critical: dict[str, float] = Field(
        default_factory=lambda: {
            "medical_kit_basic": 2.0,
            "blood_unit": 3.0,
            "surgical_supplies": 1.0,
        },
    )
    stabilization: dict[str, float] = Field(
        default_factory=lambda: {"medical_kit_basic": 1.0},
    )

    @field_validator("minor", "serious", "critical", "stabilization", mode="before")
    @classmethod
    def _valid_item_quantities(
        cls,
        value: Any,
        info: Any,
    ) -> dict[str, float]:
        if not isinstance(value, dict) or not value:
            raise ValueError(
                f"{info.field_name} must be a non-empty mapping of Class VIII item quantities",
            )
        normalized: dict[str, float] = {}
        for item_id, qty in value.items():
            clean_id = _require_nonempty(item_id, f"{info.field_name} item_id")
            normalized[clean_id] = _require_bounded_number(
                qty,
                f"{info.field_name}[{clean_id!r}]",
                min_value=0.0,
                min_exclusive=True,
            )
        return {key: normalized[key] for key in sorted(normalized)}


class MedicalLogisticsConfig(BaseModel):
    """Opt-in automatic battlefield medical lifecycle configuration (Phase 125).

    Treatment durations remain exclusively owned by ``EraRuntimeContract``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    enabled: bool = False
    triage_policy: str = TriagePolicy.STANDARD_NATO.value
    facilities: list[MedicalFacilityConfig] = Field(default_factory=list)
    evacuation_assets: list[EvacuationAssetConfig] = Field(default_factory=list)
    evacuation_routes: list[EvacuationRouteConfig] = Field(default_factory=list)
    class_viii_consumption: ClassVIIIConsumptionProfileConfig = Field(
        default_factory=ClassVIIIConsumptionProfileConfig,
    )

    # Doctrinal & empirical mortality / surge parameters (Bellamy 1984; Kotwal 2016; Gross et al.)
    golden_hour_hours: float = 1.0
    prehospital_dow_rate_minor_per_hour: float = 0.0
    prehospital_dow_rate_serious_per_hour: float = 0.08
    prehospital_dow_rate_critical_per_hour: float = 0.35
    post_golden_hour_hazard_multiplier: float = 2.0
    organic_medic_hazard_multiplier: float = 0.7
    holding_stabilization_multiplier: float = 0.5
    role1_non_surgical_rtd_multiplier: float = 0.5
    role1_non_surgical_dow_probability: float = 0.55
    overwhelm_threshold: float = 0.8
    overwhelm_time_multiplier: float = 2.0
    overwhelm_rtd_penalty: float = 0.5
    rtd_probability_minor: float = 0.9
    rtd_probability_serious: float = 0.4
    rtd_probability_critical: float = 0.1
    dow_probability_serious_treated: float = 0.08
    dow_probability_critical_treated: float = 0.3
    erlang_shape_k: int = 1
    triage_time_hours: float = 0.083

    @field_validator("enabled", mode="before")
    @classmethod
    def _strict_enabled(cls, value: Any) -> bool:
        return _require_strict_bool(value, "medical.enabled")

    @field_validator("triage_policy")
    @classmethod
    def _known_triage_policy(cls, value: str) -> str:
        value = _require_nonempty(value, "triage_policy")
        if value not in TriagePolicy.__members__:
            raise ValueError(
                "triage_policy must be one of "
                f"{sorted(TriagePolicy.__members__)}; got {value!r}",
            )
        return value

    @field_validator("golden_hour_hours", mode="before")
    @classmethod
    def _positive_golden_hour(cls, value: Any) -> float:
        return _require_bounded_number(
            value,
            "golden_hour_hours",
            min_value=0.0,
            min_exclusive=True,
        )

    @field_validator(
        "prehospital_dow_rate_minor_per_hour",
        "prehospital_dow_rate_serious_per_hour",
        "prehospital_dow_rate_critical_per_hour",
        mode="before",
    )
    @classmethod
    def _valid_hazard_rates(cls, value: Any, info: Any) -> float:
        return _require_bounded_number(
            value,
            info.field_name,
            min_value=0.0,
            max_value=10.0,
        )

    @field_validator(
        "post_golden_hour_hazard_multiplier",
        "overwhelm_time_multiplier",
        mode="before",
    )
    @classmethod
    def _valid_ge_one_multiplier(cls, value: Any, info: Any) -> float:
        return _require_bounded_number(value, info.field_name, min_value=1.0)

    @field_validator(
        "organic_medic_hazard_multiplier",
        "holding_stabilization_multiplier",
        "role1_non_surgical_rtd_multiplier",
        "overwhelm_threshold",
        "overwhelm_rtd_penalty",
        mode="before",
    )
    @classmethod
    def _valid_positive_unit_interval(cls, value: Any, info: Any) -> float:
        return _require_bounded_number(
            value,
            info.field_name,
            min_value=0.0,
            min_exclusive=True,
            max_value=1.0,
        )

    @field_validator(
        "role1_non_surgical_dow_probability",
        "rtd_probability_minor",
        "rtd_probability_serious",
        "rtd_probability_critical",
        "dow_probability_serious_treated",
        "dow_probability_critical_treated",
        mode="before",
    )
    @classmethod
    def _valid_probability(cls, value: Any, info: Any) -> float:
        return _require_bounded_number(
            value,
            info.field_name,
            min_value=0.0,
            max_value=1.0,
        )

    @field_validator("erlang_shape_k", mode="before")
    @classmethod
    def _valid_erlang_k(cls, value: Any) -> int:
        return _require_strict_int(value, "erlang_shape_k", min_value=1)

    @field_validator("triage_time_hours", mode="before")
    @classmethod
    def _valid_triage_time(cls, value: Any) -> float:
        return _require_bounded_number(value, "triage_time_hours", min_value=0.0)

    @model_validator(mode="after")
    def _validate_internal_topology(self) -> MedicalLogisticsConfig:
        facilities_by_id: dict[str, MedicalFacilityConfig] = {}
        for facility in self.facilities:
            if facility.facility_id in facilities_by_id:
                raise ValueError(
                    f"duplicate medical facility_id {facility.facility_id!r}",
                )
            facilities_by_id[facility.facility_id] = facility

        assets_by_id: dict[str, EvacuationAssetConfig] = {}
        for asset in self.evacuation_assets:
            if asset.asset_id in assets_by_id:
                raise ValueError(
                    f"duplicate evacuation asset_id {asset.asset_id!r}",
                )
            assets_by_id[asset.asset_id] = asset

        seen_route_ids: set[str] = set()
        seen_inter_edges: set[tuple[str, str, str]] = set()
        has_poi_route = False
        for route in self.evacuation_routes:
            if route.route_id in seen_route_ids:
                raise ValueError(
                    f"duplicate evacuation route_id {route.route_id!r}",
                )
            seen_route_ids.add(route.route_id)
            asset = assets_by_id.get(route.asset_id)
            if asset is None:
                raise ValueError(
                    f"evacuation route {route.route_id!r} references unknown "
                    f"asset {route.asset_id!r}",
                )
            if asset.side != route.side:
                raise ValueError(
                    f"evacuation route {route.route_id!r} crosses sides with "
                    f"asset {route.asset_id!r}",
                )
            dest = facilities_by_id.get(route.to_facility_id)
            if dest is None:
                raise ValueError(
                    f"evacuation route {route.route_id!r} references unknown "
                    f"destination facility {route.to_facility_id!r}",
                )
            if dest.side != route.side:
                raise ValueError(
                    f"evacuation route {route.route_id!r} crosses sides with "
                    f"destination facility {route.to_facility_id!r}",
                )
            if route.from_facility_id is None:
                has_poi_route = True
            else:
                origin = facilities_by_id.get(route.from_facility_id)
                if origin is None:
                    raise ValueError(
                        f"evacuation route {route.route_id!r} references unknown "
                        f"origin facility {route.from_facility_id!r}",
                    )
                if origin.side != route.side:
                    raise ValueError(
                        f"evacuation route {route.route_id!r} crosses sides with "
                        f"origin facility {route.from_facility_id!r}",
                    )
                if (
                    _MEDICAL_FACILITY_ROLE_ORDER[origin.facility_type]
                    >= _MEDICAL_FACILITY_ROLE_ORDER[dest.facility_type]
                ):
                    raise ValueError(
                        f"inter-facility evacuation route {route.route_id!r} "
                        f"must ascend in role ({origin.facility_type} -> "
                        f"{dest.facility_type})",
                    )
                edge_key = (
                    route.from_facility_id,
                    route.to_facility_id,
                    route.asset_id,
                )
                if edge_key in seen_inter_edges:
                    raise ValueError(
                        f"duplicate inter-facility evacuation corridor {edge_key!r}",
                    )
                seen_inter_edges.add(edge_key)

        if self.enabled:
            if not self.facilities:
                raise ValueError(
                    "enabled medical lifecycle requires at least one medical facility",
                )
            if not self.evacuation_assets:
                raise ValueError(
                    "enabled medical lifecycle requires at least one evacuation asset",
                )
            if not has_poi_route:
                raise ValueError(
                    "enabled medical lifecycle requires at least one point-of-injury evacuation route",
                )
        return self


class LogisticsConfig(BaseModel):
    """Opt-in logistics runtime configuration for a campaign."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    update_interval_seconds: float = 3600.0
    consumption: ConsumptionConfig = Field(default_factory=ConsumptionConfig)
    maintenance: MaintenanceLogisticsConfig = Field(
        default_factory=MaintenanceLogisticsConfig,
    )
    unit_profiles: list[UnitLogisticsProfileConfig] = Field(
        default_factory=list,
    )
    route_templates: list[RouteTemplateConfig] = Field(default_factory=list)
    medical: MedicalLogisticsConfig = Field(
        default_factory=MedicalLogisticsConfig,
    )

    @field_validator("enabled", mode="before")
    @classmethod
    def _strict_enabled(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("enabled must be boolean")
        return value

    @field_validator("update_interval_seconds", mode="before")
    @classmethod
    def _positive_interval(cls, value: Any) -> float:
        normalized = _require_number(value, "update_interval_seconds")
        if normalized <= 0.0:
            raise ValueError("update_interval_seconds must be positive")
        return normalized

    @model_validator(mode="after")
    def _unique_templates(self) -> LogisticsConfig:
        if self.maintenance.enabled and not self.enabled:
            raise ValueError(
                "logistics.maintenance.enabled requires logistics.enabled=True",
            )
        profile_keys = [
            (profile.side, profile.unit_type)
            for profile in self.unit_profiles
        ]
        if len(profile_keys) != len(set(profile_keys)):
            raise ValueError(
                "unit_profiles must be unique by (side, unit_type)",
            )
        route_ids = [route.route_id for route in self.route_templates]
        if len(route_ids) != len(set(route_ids)):
            raise ValueError("route_templates must have unique route_id values")
        if self.medical.enabled and not self.enabled:
            raise ValueError(
                "logistics.medical.enabled requires logistics.enabled=True "
                "so Class VIII depot stockpiles are active",
            )
        return self


__all__ = [
    "ClassVIIIConsumptionProfileConfig",
    "ConsumptionConfig",
    "EvacuationAssetConfig",
    "EvacuationMode",
    "EvacuationRouteConfig",
    "LogisticsConfig",
    "MaintenanceLogisticsConfig",
    "MedicalFacilityConfig",
    "MedicalLogisticsConfig",
    "RouteTemplateConfig",
    "SupplyQuantityConfig",
    "TriagePolicy",
    "UnitLogisticsProfileConfig",
]
