"""Strict scenario configuration for the production logistics runtime."""

from __future__ import annotations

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
        return self


__all__ = [
    "ConsumptionConfig",
    "LogisticsConfig",
    "MaintenanceLogisticsConfig",
    "RouteTemplateConfig",
    "SupplyQuantityConfig",
    "UnitLogisticsProfileConfig",
]
