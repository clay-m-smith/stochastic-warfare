"""Supply consumption modeling — doctrinally sourced, environment-coupled demand.

Activity and environmental demand multipliers are sourced from authoritative
Tier 1 military logistics doctrine and engineering standards:

- **Class I (Rations)**: US Army ATP 4-90 (*Brigade Support Battalion*,
  Appendix C) and AR 40-25 (*Nutrition and Menu Standards for Human Performance
  Optimization*) — standard packaged operational ration allocation of 3 MREs
  per person per day (``0.125 MRE/person/hr``, ~5.50 lb / 2.50 kg/day;
  USARIEM-documented operational anorexia keeps voluntary field ration draw
  constant across tactical activity states).
- **Class I (Potable Water)**: US Army ATP 4-44 / MCRP 3-17.7Q (*Water Support
  Operations*, Appendix A) — temperate drinking baseline 1.5 gal/person/day
  (``5.7 L/day = 0.2375 L/person/hr``) vs arid drinking 3.0 gal/person/day
  (exact ``2.0x`` hot-weather multiplier); TB MED 507 / AFPAM 48-152 (*Heat
  Stress Control and Heat Casualty Management*, Fluid Replacement & Work/Rest
  Guidelines) — work-intensity hydration ratios of easy work ``0.5 qt/hr``
  (``1.0x`` IDLE/DEFENSE), moderate work ``0.75 qt/hr`` (``1.5x`` MARCH), hard
  work ``1.0 qt/hr`` (``2.0x`` COMBAT), and extreme-heat daytime threshold
  ``35.0 C`` (95 F).
- **Class III / IIIA (Bulk Fuel)**: US Army FM 101-10-1/2 (*Staff Officers'
  Field Manual: Organizational, Technical, and Logistical Data Planning
  Factors*, Oct 1987, Ch. 2, Table 2-12 *Combat Consumption Rates for Bulk
  Fuels* & Table 2-14 *Daily Equipment Usage Rates*) — anchored to M1 tracked
  combat vehicle ratios relative to static idle (``10.8 gal/hr`` = ``1.0x``):
  static defense with intermittent turret/APU/repositioning (``1.5x``),
  secondary-road tactical march (``44.64 / 10.8 = 4.13x``, conservative
  ``4.0x``), cross-country combat/offense (``56.6 / 10.8 = 5.24x``, rounded to
  ``5.25x``), wet surface rolling resistance (``1.15x``), and mud/soft-soil
  cross-country drag (``1.8x``). Cold-region fuel penalties follow ATTP
  3-97.11 / MCRP 3-35.1D (*Cold Region Operations*) and FM 9-207 (*Operation
  and Maintenance of Ordnance Materiel in Cold Weather*): ``+25%`` (``1.25x``)
  for lower-gear snow-covered ground movement, ``1.10x`` frozen/icy ground
  traction overhead, and ``+25%`` (``1.25x``) cold-weather space heating,
  pre-heating, and cold-soak prevention idling at or below ``-10.0 C`` (14 F).
  Ground-surface drag modifiers apply only during mobile activities
  (``MARCH``, ``COMBAT``); cold heating applies across all activities.
- **Class VIII (Medical)**: FM 101-10-1/2 Ch. 2 theater planning baseline
  (~1.9 lb/man/day) and ATP 4-90 / ATP 4-02 combat trauma vs non-combat DNBI
  surge (``1.0x`` idle/march, ``2.0x`` defense, ``5.0x`` combat — explicit
  aggregate planning surrogate until REM-038 casualty-driven Class VIII).
- **Class IX (Spare Parts)**: FM 101-10-1/2 Ch. 2 and ATP 4-90 OPTEMPO wear
  scaling (``1.0x`` idle, ``1.25x`` defense, ``1.5x`` march, ``2.5x`` combat —
  explicit aggregate surrogate until REM-039 repair-driven Class IX).
- **Class V (Ammunition)**: Deliberately excluded from abstract consumption
  defaults; no uncataloged ``ammo_generic`` item is ever emitted. Live weapon
  expenditure belongs to unit weapon magazines and REM-021 synchronization.
- **Naval Propulsion**: Admiralty marine propeller cube law ``(v / v_max)^3``
  (Lewis, *Principles of Naval Architecture*, SNAME).
"""

from __future__ import annotations

import enum
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.logistics.supply_classes import (
    SupplyClass,
    SupplyItemLoader,
)

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Enums & strict validators
# ---------------------------------------------------------------------------


class ActivityLevel(enum.IntEnum):
    """Unit activity affecting catalog-backed supply demand."""

    IDLE = 0
    DEFENSE = 1
    MARCH = 2
    COMBAT = 3


class GroundState(enum.IntEnum):
    """Ground surface condition affecting mobile vehicle fuel demand."""

    DRY = 0
    WET = 1
    MUD = 2
    SNOW = 3
    ICE = 4


class TemperatureRegime(enum.IntEnum):
    """Discrete ambient temperature band governing thermal logistics demand."""

    COLD = 0
    TEMPERATE = 1
    HOT = 2


_FUEL_CLASSES = frozenset({int(SupplyClass.CLASS_III), int(SupplyClass.CLASS_IIIA)})
_MOBILE_ACTIVITIES = frozenset({ActivityLevel.MARCH, ActivityLevel.COMBAT})


def _require_finite_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be a finite number")
    return normalized


def _require_nonnegative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be a non-negative integer")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return value


def validate_activity_level(value: Any) -> ActivityLevel:
    """Validate an exact ``ActivityLevel`` enum or member integer."""
    if isinstance(value, bool) or not isinstance(value, (int, ActivityLevel)):
        raise ValueError(f"Unsupported logistics activity level {value!r}")
    try:
        return ActivityLevel(int(value))
    except ValueError as exc:
        raise ValueError(f"Unsupported logistics activity level {value!r}") from exc


def validate_ground_state(value: Any) -> GroundState:
    """Validate an exact logistics ``GroundState`` enum or member integer."""
    if isinstance(value, bool) or not isinstance(value, (int, GroundState)):
        raise ValueError(f"Unsupported logistics ground state {value!r}")
    try:
        return GroundState(int(value))
    except ValueError as exc:
        raise ValueError(f"Unsupported logistics ground state {value!r}") from exc


def classify_temperature_regime(
    temperature_c: float,
    config: ConsumptionConfig,
) -> TemperatureRegime:
    """Map a validated ambient Celsius temperature to its doctrinal regime."""
    temp = _require_finite_number(temperature_c, "temperature_c")
    if temp <= config.cold_weather_threshold_c:
        return TemperatureRegime.COLD
    if temp >= config.hot_weather_threshold_c:
        return TemperatureRegime.HOT
    return TemperatureRegime.TEMPERATE


def format_demand_regime_key(
    activity: ActivityLevel,
    temp_regime: TemperatureRegime,
    ground_state: GroundState,
) -> str:
    """Return canonical checkpoint key for one discrete demand regime."""
    act = validate_activity_level(activity)
    if not isinstance(temp_regime, TemperatureRegime):
        raise ValueError(f"Unsupported temperature regime {temp_regime!r}")
    ground = validate_ground_state(ground_state)
    return f"{act.name}:{temp_regime.name}:{ground.name}"


def parse_demand_regime_key(
    key: str,
) -> tuple[ActivityLevel, TemperatureRegime, GroundState]:
    """Strictly parse a canonical demand regime key."""
    if not isinstance(key, str) or key != key.strip():
        raise ValueError(f"Invalid logistics demand regime key {key!r}")
    parts = key.split(":")
    if len(parts) != 3:
        raise ValueError(f"Invalid logistics demand regime key {key!r}")
    act_name, temp_name, ground_name = parts
    if act_name not in ActivityLevel.__members__:
        raise ValueError(
            f"Unknown activity {act_name!r} in demand regime key {key!r}",
        )
    if temp_name not in TemperatureRegime.__members__:
        raise ValueError(
            f"Unknown temperature regime {temp_name!r} in demand regime key {key!r}",
        )
    if ground_name not in GroundState.__members__:
        raise ValueError(
            f"Unknown ground state {ground_name!r} in demand regime key {key!r}",
        )
    return (
        ActivityLevel[act_name],
        TemperatureRegime[temp_name],
        GroundState[ground_name],
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class ConsumptionConfig(BaseModel):
    """Doctrinally sourced consumption baselines, activity, and environment multipliers.

    All activity multipliers are anchored to ``IDLE = 1.0`` so explicit profile
    ``idle_consumption_per_hour`` rates scale transparently across ``DEFENSE``,
    ``MARCH``, and ``COMBAT`` when no per-activity profile override is authored.
    """

    model_config = ConfigDict(extra="forbid")

    # Class I — rations (ATP 4-90 App. C: 3 MRE/person/day = 0.125 MRE/hr;
    # AR 40-25 / USARIEM: voluntary field ration draw remains constant at 1.0x)
    base_food_per_person_per_hour: float = 0.125
    ration_idle_multiplier: float = 1.0
    ration_defense_multiplier: float = 1.0
    ration_march_multiplier: float = 1.0
    ration_combat_multiplier: float = 1.0

    # Class I — potable water (ATP 4-44 App. A: 1.5 gal/day = 5.7 L/day =
    # 0.2375 L/hr temperate, 3.0 gal/day = 2.0x arid; TB MED 507 work-intensity
    # hydration: easy 0.5 qt/hr = 1.0x, moderate 0.75 qt/hr = 1.5x,
    # hard 1.0 qt/hr = 2.0x; extreme-heat daytime threshold 35.0 C / 95 F)
    base_water_per_person_per_hour: float = 0.2375
    water_idle_multiplier: float = 1.0
    water_defense_multiplier: float = 1.0
    water_march_multiplier: float = 1.5
    water_combat_multiplier: float = 2.0
    hot_weather_water_multiplier: float = 2.0
    hot_weather_threshold_c: float = 35.0

    # Class III / IIIA — bulk fuel (FM 101-10-1/2 Table 2-12 M1 idle 10.8 gph =
    # 1.0x, defense 1.5x, secondary-road march 44.64/10.8 -> 4.0x, cross-country
    # combat 56.6/10.8 -> 5.25x; ATTP 3-97.11 / FM 9-207 cold-region heating &
    # idling +25% at <= -10.0 C, snow +25%, frozen/ice +10%; FM 101-10-1/2 wet
    # +15% and mud/soft-soil 1.8x)
    idle_fuel_multiplier: float = 1.0
    defense_fuel_multiplier: float = 1.5
    march_fuel_multiplier: float = 4.0
    combat_fuel_multiplier: float = 5.25
    cold_fuel_heating_multiplier: float = 1.25
    cold_weather_threshold_c: float = -10.0
    wet_fuel_multiplier: float = 1.15
    mud_fuel_multiplier: float = 1.8
    snow_fuel_multiplier: float = 1.25
    ice_fuel_multiplier: float = 1.1

    # Class VIII — medical (FM 101-10-1/2 Ch. 2 theater baseline & ATP 4-90 /
    # ATP 4-02 combat trauma surge surrogate until REM-038 casualty linkage)
    base_medical_per_person_per_hour: float = 0.002
    idle_medical_multiplier: float = 1.0
    defense_medical_multiplier: float = 2.0
    march_medical_multiplier: float = 1.0
    combat_medical_multiplier: float = 5.0

    # Class IX — spare parts (FM 101-10-1/2 Ch. 2 & ATP 4-90 OPTEMPO wear
    # surrogate until REM-039 repair-driven Class IX linkage)
    idle_spare_parts_multiplier: float = 1.0
    defense_spare_parts_multiplier: float = 1.25
    march_spare_parts_multiplier: float = 1.5
    combat_spare_parts_multiplier: float = 2.5

    # Naval propulsion — Admiralty marine propeller cube law (SNAME)
    naval_fuel_exponent: float = 3.0

    @field_validator(
        "base_food_per_person_per_hour",
        "ration_idle_multiplier",
        "ration_defense_multiplier",
        "ration_march_multiplier",
        "ration_combat_multiplier",
        "base_water_per_person_per_hour",
        "water_idle_multiplier",
        "water_defense_multiplier",
        "water_march_multiplier",
        "water_combat_multiplier",
        "hot_weather_water_multiplier",
        "idle_fuel_multiplier",
        "defense_fuel_multiplier",
        "march_fuel_multiplier",
        "combat_fuel_multiplier",
        "cold_fuel_heating_multiplier",
        "wet_fuel_multiplier",
        "mud_fuel_multiplier",
        "snow_fuel_multiplier",
        "ice_fuel_multiplier",
        "base_medical_per_person_per_hour",
        "idle_medical_multiplier",
        "defense_medical_multiplier",
        "march_medical_multiplier",
        "combat_medical_multiplier",
        "idle_spare_parts_multiplier",
        "defense_spare_parts_multiplier",
        "march_spare_parts_multiplier",
        "combat_spare_parts_multiplier",
        mode="before",
    )
    @classmethod
    def _nonnegative_finite(cls, value: Any, info: Any) -> float:
        normalized = _require_finite_number(value, info.field_name)
        if normalized < 0.0:
            raise ValueError(f"{info.field_name} must be non-negative")
        return normalized

    @field_validator(
        "hot_weather_threshold_c",
        "cold_weather_threshold_c",
        mode="before",
    )
    @classmethod
    def _finite_temperature(cls, value: Any, info: Any) -> float:
        return _require_finite_number(value, info.field_name)

    @field_validator("naval_fuel_exponent", mode="before")
    @classmethod
    def _positive_exponent(cls, value: Any) -> float:
        normalized = _require_finite_number(value, "naval_fuel_exponent")
        if normalized <= 0.0:
            raise ValueError("naval_fuel_exponent must be positive")
        return normalized

    @model_validator(mode="after")
    def _ordered_temperature_thresholds(self) -> ConsumptionConfig:
        if self.cold_weather_threshold_c >= self.hot_weather_threshold_c:
            raise ValueError(
                "cold_weather_threshold_c must be strictly less than "
                "hot_weather_threshold_c",
            )
        return self


# ---------------------------------------------------------------------------
# Environment conditions (passed as parameter — DI pattern)
# ---------------------------------------------------------------------------


@dataclass
class EnvironmentConditions:
    """Snapshot of environmental conditions affecting logistics."""

    temperature_c: float = 20.0
    ground_state: int = 0  # GroundState value
    sea_state: int = 2
    visibility_m: float = 10000.0
    wind_speed_mps: float = 5.0
    wind_direction_rad: float = 0.0


# ---------------------------------------------------------------------------
# Consumption result
# ---------------------------------------------------------------------------


@dataclass
class ConsumptionResult:
    """Catalog-backed itemized consumption for one unit over one time step.

    Every item emitted by :meth:`as_dict` exists in
    ``data/logistics/supply_items/``.  Class V ammunition is excluded here
    because live weapon expenditure is tracked on weapon magazines (REM-021).
    """

    ration_mre_units: float = 0.0
    water_liters: float = 0.0
    fuel_liters: float = 0.0
    medical_units: float = 0.0

    def as_dict(self) -> dict[int, dict[str, float]]:
        """Return catalog-backed consumption keyed by supply class and item ID."""
        result: dict[int, dict[str, float]] = {}
        if self.ration_mre_units > 0.0:
            result[int(SupplyClass.CLASS_I)] = {"ration_mre": self.ration_mre_units}
        if self.water_liters > 0.0:
            result.setdefault(int(SupplyClass.CLASS_I), {})["water_potable"] = (
                self.water_liters
            )
        if self.fuel_liters > 0.0:
            result[int(SupplyClass.CLASS_III)] = {"fuel_diesel": self.fuel_liters}
        if self.medical_units > 0.0:
            result[int(SupplyClass.CLASS_VIII)] = {
                "medical_kit_basic": self.medical_units,
            }
        return result


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class ConsumptionEngine:
    """Single typed owner for doctrinally sourced unit supply demand.

    Parameters
    ----------
    event_bus : EventBus
        Event bus retained for engine DI uniformity.
    rng : numpy.random.Generator
        Injected deterministic PRNG stream (demand calculation consumes 0 draws).
    config : ConsumptionConfig | None
        Doctrinally sourced consumption configuration.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: ConsumptionConfig | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        if config is None:
            self._config = ConsumptionConfig()
        elif isinstance(config, ConsumptionConfig):
            self._config = config
        else:
            raise TypeError("config must be a ConsumptionConfig or None")

    @property
    def config(self) -> ConsumptionConfig:
        """Return the active typed consumption configuration."""
        return self._config

    def activity_multiplier(
        self,
        supply_class: int,
        item_id: str,
        activity: ActivityLevel,
    ) -> float:
        """Return the doctrinal activity multiplier relative to IDLE baseline."""
        act = validate_activity_level(activity)
        cfg = self._config
        if supply_class == int(SupplyClass.CLASS_I):
            if item_id == "water_potable":
                return {
                    ActivityLevel.IDLE: cfg.water_idle_multiplier,
                    ActivityLevel.DEFENSE: cfg.water_defense_multiplier,
                    ActivityLevel.MARCH: cfg.water_march_multiplier,
                    ActivityLevel.COMBAT: cfg.water_combat_multiplier,
                }[act]
            return {
                ActivityLevel.IDLE: cfg.ration_idle_multiplier,
                ActivityLevel.DEFENSE: cfg.ration_defense_multiplier,
                ActivityLevel.MARCH: cfg.ration_march_multiplier,
                ActivityLevel.COMBAT: cfg.ration_combat_multiplier,
            }[act]
        if supply_class in _FUEL_CLASSES:
            return {
                ActivityLevel.IDLE: cfg.idle_fuel_multiplier,
                ActivityLevel.DEFENSE: cfg.defense_fuel_multiplier,
                ActivityLevel.MARCH: cfg.march_fuel_multiplier,
                ActivityLevel.COMBAT: cfg.combat_fuel_multiplier,
            }[act]
        if supply_class == int(SupplyClass.CLASS_VIII):
            return {
                ActivityLevel.IDLE: cfg.idle_medical_multiplier,
                ActivityLevel.DEFENSE: cfg.defense_medical_multiplier,
                ActivityLevel.MARCH: cfg.march_medical_multiplier,
                ActivityLevel.COMBAT: cfg.combat_medical_multiplier,
            }[act]
        if supply_class == int(SupplyClass.CLASS_IX):
            return {
                ActivityLevel.IDLE: cfg.idle_spare_parts_multiplier,
                ActivityLevel.DEFENSE: cfg.defense_spare_parts_multiplier,
                ActivityLevel.MARCH: cfg.march_spare_parts_multiplier,
                ActivityLevel.COMBAT: cfg.combat_spare_parts_multiplier,
            }[act]
        return 1.0

    def environment_multiplier(
        self,
        supply_class: int,
        item_id: str,
        activity: ActivityLevel,
        temp_regime: TemperatureRegime,
        ground_state: GroundState,
    ) -> float:
        """Return the doctrinal environmental modifier for one item and regime."""
        act = validate_activity_level(activity)
        if not isinstance(temp_regime, TemperatureRegime):
            raise ValueError(f"Unsupported temperature regime {temp_regime!r}")
        ground = validate_ground_state(ground_state)
        cfg = self._config

        if supply_class == int(SupplyClass.CLASS_I) and item_id == "water_potable":
            return (
                cfg.hot_weather_water_multiplier
                if temp_regime is TemperatureRegime.HOT
                else 1.0
            )
        if supply_class in _FUEL_CLASSES:
            cold_mult = (
                cfg.cold_fuel_heating_multiplier
                if temp_regime is TemperatureRegime.COLD
                else 1.0
            )
            if act in _MOBILE_ACTIVITIES:
                ground_mult = {
                    GroundState.DRY: 1.0,
                    GroundState.WET: cfg.wet_fuel_multiplier,
                    GroundState.MUD: cfg.mud_fuel_multiplier,
                    GroundState.SNOW: cfg.snow_fuel_multiplier,
                    GroundState.ICE: cfg.ice_fuel_multiplier,
                }[ground]
            else:
                ground_mult = 1.0
            return cold_mult * ground_mult
        return 1.0

    def compute_profile_demand(
        self,
        *,
        idle_rates_per_hour: Mapping[int, Mapping[str, float]],
        activity_rate_overrides: Mapping[
            ActivityLevel,
            Mapping[int, Mapping[str, float]],
        ] | None,
        activity_seconds_by_regime: Mapping[str, float],
        item_loader: SupplyItemLoader,
    ) -> dict[int, dict[str, float]]:
        """Compute exact catalog-backed demand across all accrued interval regimes.

        Each ``regime_key`` in *activity_seconds_by_regime* is parsed strictly.
        When *activity_rate_overrides* supplies an explicit catalog-backed rate
        table for an activity, those exact rates serve as the base before
        environmental modifiers; otherwise *idle_rates_per_hour* is scaled by
        the doctrinal activity and environmental multipliers.
        """
        overrides = activity_rate_overrides or {}
        demand: dict[int, dict[str, float]] = {}

        for regime_key in sorted(activity_seconds_by_regime):
            seconds = _require_finite_number(
                activity_seconds_by_regime[regime_key],
                f"activity seconds for {regime_key!r}",
            )
            if seconds < 0.0:
                raise ValueError(
                    f"Negative activity duration for regime {regime_key!r}",
                )
            if seconds == 0.0:
                continue
            activity, temp_regime, ground_state = parse_demand_regime_key(
                regime_key,
            )
            hours = seconds / 3600.0
            has_override = activity in overrides
            base_table = overrides[activity] if has_override else idle_rates_per_hour

            for supply_class in sorted(base_table):
                items = base_table[supply_class]
                for item_id in sorted(items):
                    try:
                        definition = item_loader.get_definition(item_id)
                    except KeyError as exc:
                        raise ValueError(
                            f"Demand references uncataloged supply item {item_id!r}",
                        ) from exc
                    if int(definition.supply_class_enum) != int(supply_class):
                        raise ValueError(
                            f"Demand supply class {supply_class} does not match "
                            f"catalog item {item_id!r} ({definition.supply_class})",
                        )
                    base_rate = _require_finite_number(
                        items[item_id],
                        f"consumption rate for {item_id!r}",
                    )
                    if base_rate < 0.0:
                        raise ValueError(
                            f"Consumption rate for {item_id!r} must be non-negative",
                        )
                    act_mult = (
                        1.0
                        if has_override
                        else self.activity_multiplier(
                            supply_class,
                            item_id,
                            activity,
                        )
                    )
                    env_mult = self.environment_multiplier(
                        supply_class,
                        item_id,
                        activity,
                        temp_regime,
                        ground_state,
                    )
                    qty = base_rate * act_mult * env_mult * hours
                    if qty > 0.0:
                        cls_bucket = demand.setdefault(int(supply_class), {})
                        cls_bucket[item_id] = cls_bucket.get(item_id, 0.0) + qty

        return {
            supply_class: {
                item_id: items[item_id]
                for item_id in sorted(items)
            }
            for supply_class, items in sorted(demand.items())
        }

    def compute_consumption(
        self,
        personnel_count: int,
        equipment_count: int,
        base_fuel_rate_per_hour: float,
        activity: int,
        dt_hours: float,
        env: EnvironmentConditions | None = None,
    ) -> ConsumptionResult:
        """Compute doctrinally sourced unit consumption over *dt_hours*.

        Parameters
        ----------
        personnel_count:
            Active personnel count (non-negative integer).
        equipment_count:
            Active major equipment count (non-negative integer; retained for
            caller compatibility — Class V ammunition expenditure is owned by
            weapon magazines / REM-021, never uncataloged ``ammo_generic``).
        base_fuel_rate_per_hour:
            Baseline **idle** fuel consumption in liters/hour for the unit.
        activity:
            Exact ``ActivityLevel`` value (unknown values fail closed).
        dt_hours:
            Elapsed duration in hours (finite, non-negative).
        env:
            Environmental conditions snapshot (validated strictly).
        """
        personnel = _require_nonnegative_int(personnel_count, "personnel_count")
        _require_nonnegative_int(equipment_count, "equipment_count")
        idle_fuel_rate = _require_finite_number(
            base_fuel_rate_per_hour,
            "base_fuel_rate_per_hour",
        )
        if idle_fuel_rate < 0.0:
            raise ValueError("base_fuel_rate_per_hour must be non-negative")
        act = validate_activity_level(activity)
        hours = _require_finite_number(dt_hours, "dt_hours")
        if hours < 0.0:
            raise ValueError("dt_hours must be non-negative")

        if env is None:
            env = EnvironmentConditions()
        elif not isinstance(env, EnvironmentConditions):
            raise TypeError("env must be an EnvironmentConditions or None")

        temp_regime = classify_temperature_regime(env.temperature_c, self._config)
        ground = validate_ground_state(env.ground_state)
        cfg = self._config

        ration_mult = self.activity_multiplier(
            int(SupplyClass.CLASS_I),
            "ration_mre",
            act,
        )
        rations = cfg.base_food_per_person_per_hour * personnel * ration_mult * hours

        water_act_mult = self.activity_multiplier(
            int(SupplyClass.CLASS_I),
            "water_potable",
            act,
        )
        water_env_mult = self.environment_multiplier(
            int(SupplyClass.CLASS_I),
            "water_potable",
            act,
            temp_regime,
            ground,
        )
        water = (
            cfg.base_water_per_person_per_hour
            * personnel
            * water_act_mult
            * water_env_mult
            * hours
        )

        fuel_act_mult = self.activity_multiplier(
            int(SupplyClass.CLASS_III),
            "fuel_diesel",
            act,
        )
        fuel_env_mult = self.environment_multiplier(
            int(SupplyClass.CLASS_III),
            "fuel_diesel",
            act,
            temp_regime,
            ground,
        )
        fuel = idle_fuel_rate * fuel_act_mult * fuel_env_mult * hours

        medical_act_mult = self.activity_multiplier(
            int(SupplyClass.CLASS_VIII),
            "medical_kit_basic",
            act,
        )
        medical = (
            cfg.base_medical_per_person_per_hour
            * personnel
            * medical_act_mult
            * hours
        )

        return ConsumptionResult(
            ration_mre_units=rations,
            water_liters=water,
            fuel_liters=fuel,
            medical_units=medical,
        )

    def fuel_consumption_naval(
        self,
        speed_mps: float,
        dt_hours: float,
        max_speed_mps: float,
        fuel_capacity_liters: float,
        design_endurance_hours: float,
    ) -> float:
        """Compute naval fuel consumption using the Admiralty cubic speed law.

        Fuel rate scales as ``(speed / max_speed)^naval_fuel_exponent``.
        Returns liters consumed in *dt_hours*.
        """
        speed = _require_finite_number(speed_mps, "speed_mps")
        hours = _require_finite_number(dt_hours, "dt_hours")
        max_speed = _require_finite_number(max_speed_mps, "max_speed_mps")
        capacity = _require_finite_number(
            fuel_capacity_liters,
            "fuel_capacity_liters",
        )
        endurance = _require_finite_number(
            design_endurance_hours,
            "design_endurance_hours",
        )
        if speed < 0.0 or hours < 0.0 or capacity < 0.0:
            raise ValueError(
                "speed_mps, dt_hours, and fuel_capacity_liters must be non-negative",
            )
        if max_speed <= 0.0 or endurance <= 0.0:
            return 0.0
        max_rate = capacity / endurance
        speed_fraction = min(speed / max_speed, 1.0)
        rate = max_rate * (speed_fraction ** self._config.naval_fuel_exponent)
        return rate * hours

    def get_state(self) -> dict[str, Any]:
        """Serialize for checkpoint (immutable config; no mutable state)."""
        return {}

    def set_state(self, state: dict[str, Any]) -> None:
        """Validate stateless checkpoint payload."""
        if not isinstance(state, dict) or state:
            raise ValueError("ConsumptionEngine checkpoint state must be an empty dict")
