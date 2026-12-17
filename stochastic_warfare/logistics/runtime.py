"""Deterministic production wiring for scenario logistics."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from stochastic_warfare.core.events import Event
from stochastic_warfare.core.types import Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.unit_classes.ground import Posture
from stochastic_warfare.logistics.config import (
    LogisticsConfig,
    RouteTemplateConfig,
    UnitLogisticsProfileConfig,
)
from stochastic_warfare.logistics.consumption import (
    ActivityLevel,
    ConsumptionConfig,
    ConsumptionEngine,
    GroundState,
    classify_temperature_regime,
    format_demand_regime_key,
    parse_demand_regime_key,
    validate_activity_level,
)
from stochastic_warfare.logistics.stockpile import (
    CLASS_IX_SUPPLY_CLASS,
    CLASS_VIII_SUPPLY_CLASS,
    FUEL_SUPPLY_CLASSES,
    DepotType,
    StockpileConfig,
    StockpileManager,
)
from stochastic_warfare.logistics.supply_classes import (
    SupplyClass,
    SupplyInventory,
    SupplyItemLoader,
)
from stochastic_warfare.logistics.supply_network import (
    SupplyNetworkConfig,
    SupplyNetworkEngine,
    SupplyNode,
    SupplyRoute,
    TransportMode,
)


_LOGISTICS_RUNTIME_SCHEMA_VERSION = 2

_GROUND_STATE_CODES = {
    "DRY": int(GroundState.DRY),
    "WET": int(GroundState.WET),
    "THAWING": int(GroundState.MUD),
    "SATURATED": int(GroundState.MUD),
    "MUD": int(GroundState.MUD),
    "SNOW_COVERED": int(GroundState.SNOW),
    "SNOW": int(GroundState.SNOW),
    "FROZEN": int(GroundState.ICE),
    "ICE": int(GroundState.ICE),
}

_DEFENSIVE_POSTURES = frozenset({
    Posture.DEFENSIVE,
    Posture.DUG_IN,
    Posture.FORTIFIED,
})

_DEFAULT_AMBIENT_TEMPERATURE_C = 20.0


@dataclass(frozen=True)
class ClassVIIIAvailability:
    """Snapshot of Class VIII medical supply reachability at a linked depot."""

    depot_id: str
    side: str
    operational: bool
    items_available: dict[str, float]


def logistics_ground_state_code(ground_state: Any) -> int:
    """Translate environment ground state to logistics semantics."""
    if ground_state is None:
        return _GROUND_STATE_CODES["DRY"]
    name = getattr(ground_state, "name", None)
    if not isinstance(name, str) or name not in _GROUND_STATE_CODES:
        raise ValueError(f"Unsupported environment ground state {ground_state!r}")
    return _GROUND_STATE_CODES[name]


def _unit_side(unit: Unit) -> str:
    side = unit.side
    return side if isinstance(side, str) else side.value


def _position_tuple(position: Position) -> tuple[float, float, float]:
    return (
        float(position.easting),
        float(position.northing),
        float(position.altitude),
    )


def _validate_position_tuple(
    values: Any,
    label: str,
) -> tuple[float, float, float]:
    if (
        not isinstance(values, (list, tuple))
        or len(values) != 3
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            for value in values
        )
    ):
        raise ValueError(f"{label} must be a 3-element finite coordinate tuple")
    return (float(values[0]), float(values[1]), float(values[2]))


def _position_from_values(values: Sequence[float]) -> Position:
    altitude = float(values[2]) if len(values) == 3 else 0.0
    return Position(float(values[0]), float(values[1]), altitude)


def _inventory(
    entries: Sequence[Any],
) -> SupplyInventory:
    inventory = SupplyInventory()
    for entry in entries:
        inventory.add(
            entry.supply_class_value,
            entry.item_id,
            entry.quantity,
        )
    return inventory


def _supply_map(entries: Sequence[Any]) -> dict[int, dict[str, float]]:
    result: dict[int, dict[str, float]] = {}
    for entry in entries:
        result.setdefault(entry.supply_class_value, {})[
            entry.item_id
        ] = entry.quantity
    return result


def _depot_node_id(depot_id: str) -> str:
    return f"depot:{depot_id}"


def _unit_node_id(unit_id: str) -> str:
    return f"unit:{unit_id}"


def _expanded_route_id(template_id: str, unit_id: str) -> str:
    return f"{template_id}:{unit_id}"


def _require_exact_keys(
    value: Any,
    expected: set[str],
    label: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    actual = set(value)
    if actual != expected:
        raise ValueError(
            f"{label} key topology differs: "
            f"missing={sorted(expected - actual, key=str)!r}, "
            f"extra={sorted(actual - expected, key=str)!r}",
        )
    return value


def _strict_json_equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return (
            set(actual) == set(expected)
            and all(
                _strict_json_equal(actual[key], expected[key])
                for key in expected
            )
        )
    if isinstance(expected, list):
        return (
            len(actual) == len(expected)
            and all(
                _strict_json_equal(left, right)
                for left, right in zip(actual, expected, strict=True)
            )
        )
    return bool(actual == expected)


def _inventory_item_pairs(
    state: Any,
    label: str,
) -> frozenset[tuple[int, str]]:
    inventory = _require_exact_keys(state, {"items"}, label)
    raw_items = inventory["items"]
    if not isinstance(raw_items, Mapping):
        raise ValueError(f"{label}.items must be a mapping")
    pairs: set[tuple[int, str]] = set()
    for raw_class, items in raw_items.items():
        if not isinstance(raw_class, str):
            raise ValueError(f"{label} supply-class keys must be strings")
        try:
            supply_class = int(raw_class)
        except ValueError as exc:
            raise ValueError(
                f"{label} has invalid supply class {raw_class!r}",
            ) from exc
        if str(supply_class) != raw_class or not isinstance(items, Mapping):
            raise ValueError(
                f"{label} has invalid supply-class bucket {raw_class!r}",
            )
        for item_id in items:
            if not isinstance(item_id, str) or not item_id:
                raise ValueError(f"{label} contains an invalid item ID")
            pairs.add((supply_class, item_id))
    return frozenset(pairs)


def _maximum_state(
    maximum: Mapping[int, Mapping[str, float]],
) -> dict[str, dict[str, float]]:
    return {
        str(supply_class): {
            item_id: float(items[item_id])
            for item_id in sorted(items)
        }
        for supply_class, items in sorted(maximum.items())
    }


def _is_defensive_unit(unit: Unit, defensive_sides: frozenset[str]) -> bool:
    if _unit_side(unit) in defensive_sides:
        return True
    posture = getattr(unit, "posture", None)
    return isinstance(posture, Posture) and posture in _DEFENSIVE_POSTURES


def _classify_unit_activity(
    unit: Unit,
    *,
    in_battle: bool,
    moved: bool,
    defensive_sides: frozenset[str],
    explicit_activity: ActivityLevel | None,
) -> ActivityLevel:
    if explicit_activity is not None:
        return explicit_activity
    if in_battle:
        return ActivityLevel.COMBAT
    if moved:
        return ActivityLevel.MARCH
    if _is_defensive_unit(unit, defensive_sides):
        return ActivityLevel.DEFENSE
    return ActivityLevel.IDLE


def _has_movement_or_combat_bucket(buckets: Mapping[str, float]) -> bool:
    for regime_key in buckets:
        activity, _, _ = parse_demand_regime_key(regime_key)
        if activity in (ActivityLevel.MARCH, ActivityLevel.COMBAT):
            return True
    return False


def _is_whole_nonnegative(value: float) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) >= 0.0
        and float(int(value)) == float(value)
    )


def _unpack_weapon_attachment(entry: Any) -> tuple[Any, tuple[Any, ...]]:
    if hasattr(entry, "weapon") and hasattr(entry, "ammunition"):
        return entry.weapon, tuple(entry.ammunition)
    weapon, ammo_defs = entry
    return weapon, tuple(ammo_defs)


def _is_physical_ammo_definition(ammo_def: Any) -> bool:
    return (
        ammo_def.parsed_ammo_type().name != "DIRECTED_ENERGY"
        and float(ammo_def.mass_kg) > 0.0
    )


def _physical_ammo_capacities(attachments: Sequence[Any]) -> dict[str, int]:
    capacities: dict[str, int] = {}
    for entry in attachments:
        weapon, ammo_defs = _unpack_weapon_attachment(entry)
        mag_cap = int(weapon.definition.magazine_capacity)
        for ammo_def in ammo_defs:
            if not _is_physical_ammo_definition(ammo_def):
                continue
            aid = ammo_def.ammo_id
            capacities[aid] = capacities.get(aid, 0) + max(0, mag_cap)
    return capacities


def _physical_ammo_totals(attachments: Sequence[Any]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for entry in attachments:
        weapon, ammo_defs = _unpack_weapon_attachment(entry)
        for ammo_def in ammo_defs:
            if not _is_physical_ammo_definition(ammo_def):
                continue
            aid = ammo_def.ammo_id
            totals[aid] = totals.get(aid, 0) + int(
                weapon.ammo_state.available(aid),
            )
    return totals


def _validate_unit_fuel_capacity_contract(
    unit: Unit,
    maximum_map: Mapping[int, Mapping[str, float]],
    item_loader: SupplyItemLoader,
    label: str,
) -> None:
    fuel_capacity_tons = getattr(unit, "fuel_capacity", 0.0)
    if (
        isinstance(fuel_capacity_tons, bool)
        or not isinstance(fuel_capacity_tons, (int, float))
        or float(fuel_capacity_tons) <= 0.0
    ):
        return
    total_fuel_tons = 0.0
    for supply_class in FUEL_SUPPLY_CLASSES:
        for item_id, max_qty in sorted(maximum_map.get(supply_class, {}).items()):
            defn = item_loader.get_definition(item_id)
            total_fuel_tons += float(max_qty) * float(defn.weight_per_unit_kg) / 1000.0
    if total_fuel_tons > float(fuel_capacity_tons) + 1e-6:
        raise ValueError(
            f"{label} Class III/IIIA maximum fuel mass "
            f"({total_fuel_tons:.6g} t) exceeds physical unit fuel_capacity "
            f"({float(fuel_capacity_tons):.6g} t)",
        )


def _validate_unit_class_v_capacity_contract(
    unit_id: str,
    maximum_map: Mapping[int, Mapping[str, float]],
    attachments: Sequence[Any],
    label: str,
) -> None:
    class_v_max = maximum_map.get(int(SupplyClass.CLASS_V), {})
    if not class_v_max:
        return
    physical_caps = _physical_ammo_capacities(attachments)
    for ammo_id, max_qty in sorted(class_v_max.items()):
        if not _is_whole_nonnegative(max_qty) or int(max_qty) <= 0:
            raise ValueError(
                f"{label} Class V maximum for {ammo_id!r} must be a positive "
                f"integer; got {max_qty!r}",
            )
        cap = physical_caps.get(ammo_id, 0)
        if cap <= 0:
            raise ValueError(
                f"{label} declares Class V item {ammo_id!r}, which is not "
                f"compatible with any physical weapon on unit {unit_id!r}",
            )
        if int(max_qty) > cap:
            raise ValueError(
                f"{label} declares Class V maximum {int(max_qty)} for "
                f"{ammo_id!r}, exceeding physical weapon magazine capacity "
                f"{cap} on unit {unit_id!r}",
            )


def _sync_unit_live_fuel(unit: Unit, stockpile: StockpileManager) -> None:
    if not hasattr(unit, "fuel_remaining"):
        return
    fraction = stockpile.get_unit_fuel_fraction(unit.entity_id)
    if fraction is None:
        return
    object.__setattr__(unit, "fuel_remaining", fraction)
    if fraction <= 0.0:
        object.__setattr__(unit, "speed", 0.0)


def _sync_unit_live_magazines(
    unit_id: str,
    attachments: Sequence[Any],
    stockpile: StockpileManager,
) -> None:
    if not stockpile.has_unit_ammo_supplies(unit_id) or not attachments:
        return
    max_v = stockpile.get_unit_max_supplies(unit_id).get(
        int(SupplyClass.CLASS_V),
        {},
    )
    inv = stockpile.get_unit_inventory(unit_id)
    physical_caps = _physical_ammo_capacities(attachments)
    for ammo_id in sorted(physical_caps):
        if ammo_id in max_v:
            raw_qty = inv.available(int(SupplyClass.CLASS_V), ammo_id)
            if not _is_whole_nonnegative(raw_qty):
                raise ValueError(
                    f"Unit {unit_id!r} Class V {ammo_id!r} must be a whole "
                    f"integer number of rounds; got {raw_qty!r}",
                )
            remaining = int(raw_qty)
            for entry in attachments:
                weapon, ammo_defs = _unpack_weapon_attachment(entry)
                if any(
                    ad.ammo_id == ammo_id and _is_physical_ammo_definition(ad)
                    for ad in ammo_defs
                ):
                    alloc = min(
                        remaining,
                        max(0, int(weapon.definition.magazine_capacity)),
                    )
                    weapon.ammo_state.rounds_by_type[ammo_id] = alloc
                    remaining -= alloc
            if remaining != 0:
                raise ValueError(
                    f"Unit {unit_id!r} Class V {ammo_id!r} ({int(raw_qty)}) "
                    "exceeds live weapon magazine capacity",
                )
        else:
            for entry in attachments:
                weapon, ammo_defs = _unpack_weapon_attachment(entry)
                if any(
                    ad.ammo_id == ammo_id and _is_physical_ammo_definition(ad)
                    for ad in ammo_defs
                ):
                    weapon.ammo_state.rounds_by_type[ammo_id] = 0


def _deliver_rounds_to_live_magazines(
    unit_id: str,
    attachments: Sequence[Any],
    ammo_id: str,
    rounds: int,
) -> None:
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds <= 0:
        raise ValueError(
            f"Delivered Class V rounds for {unit_id!r}/{ammo_id!r} must be a "
            f"positive integer; got {rounds!r}",
        )
    remaining = rounds
    for entry in attachments:
        weapon, ammo_defs = _unpack_weapon_attachment(entry)
        if any(
            ad.ammo_id == ammo_id and _is_physical_ammo_definition(ad)
            for ad in ammo_defs
        ):
            loaded = weapon.reload_bounded(ammo_id, remaining)
            remaining -= loaded
            if remaining == 0:
                return
    raise RuntimeError(
        f"Delivered {rounds} rounds of {ammo_id!r} to {unit_id!r} exceeded "
        f"live weapon magazine headroom ({remaining} unplaced)",
    )


def _validate_checkpoint_live_fuel(
    unit: Unit,
    stockpile: StockpileManager,
    item_loader: SupplyItemLoader,
    label: str,
) -> None:
    maxima = stockpile.get_unit_max_supplies(unit.entity_id)
    _validate_unit_fuel_capacity_contract(unit, maxima, item_loader, label)
    if not hasattr(unit, "fuel_remaining"):
        return
    expected = stockpile.get_unit_fuel_fraction(unit.entity_id)
    if expected is None:
        return
    actual = float(unit.fuel_remaining)
    tolerance = max(1e-9, math.ulp(expected) * 16.0, math.ulp(actual) * 16.0)
    if not math.isclose(actual, expected, rel_tol=0.0, abs_tol=tolerance):
        raise ValueError(
            f"{label} live fuel_remaining ({actual}) disagrees with "
            f"StockpileManager Class III/IIIA fraction ({expected})",
        )


def _validate_checkpoint_live_weapons(
    unit_id: str,
    unit: Unit,
    weapon_entries: Sequence[tuple[Any, Mapping[str, Any]]],
    stockpile: StockpileManager,
    label: str,
) -> None:
    if not stockpile.has_unit_ammo_supplies(unit_id):
        return
    max_v = stockpile.get_unit_max_supplies(unit_id).get(
        int(SupplyClass.CLASS_V),
        {},
    )
    inv = stockpile.get_unit_inventory(unit_id)
    if not weapon_entries:
        if type(unit) is Unit:
            return
        raise ValueError(
            f"{label} declares Class V inventory but has no live weapon "
            "attachments",
        )
    physical_caps: dict[str, int] = {}
    saved_totals: dict[str, int] = {}
    for attachment, saved_state in weapon_entries:
        weapon, ammo_defs = _unpack_weapon_attachment(attachment)
        mag_cap = max(0, int(weapon.definition.magazine_capacity))
        saved_rounds = saved_state["ammo_state"]["rounds_by_type"]
        for ammo_def in ammo_defs:
            if not _is_physical_ammo_definition(ammo_def):
                continue
            aid = ammo_def.ammo_id
            rounds = saved_rounds[aid]
            if rounds > mag_cap:
                raise ValueError(
                    f"{label} live weapon {weapon.weapon_id!r} {aid!r} "
                    f"({rounds}) exceeds magazine_capacity ({mag_cap})",
                )
            physical_caps[aid] = physical_caps.get(aid, 0) + mag_cap
            saved_totals[aid] = saved_totals.get(aid, 0) + int(rounds)

    for aid, max_qty in sorted(max_v.items()):
        if not _is_whole_nonnegative(max_qty) or int(max_qty) <= 0:
            raise ValueError(
                f"{label} StockpileManager Class V maximum for {aid!r} must "
                f"be a positive integer; got {max_qty!r}",
            )
        cap = physical_caps.get(aid, 0)
        if cap <= 0:
            raise ValueError(
                f"{label} StockpileManager Class V item {aid!r} is "
                "incompatible with unit weapons",
            )
        if int(max_qty) > cap:
            raise ValueError(
                f"{label} StockpileManager Class V maximum {int(max_qty)} "
                f"for {aid!r} exceeds physical magazine capacity {cap}",
            )
        inv_qty = inv.available(int(SupplyClass.CLASS_V), aid)
        if not _is_whole_nonnegative(inv_qty):
            raise ValueError(
                f"{label} StockpileManager Class V {aid!r} must be a whole "
                f"integer number of rounds; got {inv_qty!r}",
            )
        if int(inv_qty) != saved_totals.get(aid, 0):
            raise ValueError(
                f"{label} live weapon magazine {aid!r} "
                f"({saved_totals.get(aid, 0)}) disagrees with "
                f"StockpileManager Class V ({int(inv_qty)})",
            )
    for aid, total_rounds in sorted(saved_totals.items()):
        if aid not in max_v and total_rounds > 0:
            raise ValueError(
                f"{label} live weapon magazine has {total_rounds} rounds of "
                f"undeclared physical ammunition {aid!r} absent from "
                "StockpileManager Class V",
            )


@dataclass(frozen=True)
class ClassIXAvailability:
    """Authoritative Class IX spare-parts inventory and depot reachability."""

    unit_on_hand: float
    unit_has_capacity: bool
    reachable_depot_stock: float
    reachable_depot_ids: tuple[str, ...]


@dataclass(frozen=True)
class _UnitRegistration:
    unit_id: str
    inventory: SupplyInventory
    maximum: dict[int, dict[str, float]]
    node: SupplyNode
    routes: tuple[SupplyRoute, ...]
    eligible_from_seconds: float
    boundary_position: tuple[float, float, float]


@dataclass(frozen=True)
class _DepotContract:
    side: str
    depot_type: int
    position: tuple[float, float, float]
    capacity_tons: float
    throughput_tons_per_hour: float
    inventory_items: frozenset[tuple[int, str]]


def _plan_fingerprint(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _registration_fingerprint(
    registrations: tuple[_UnitRegistration, ...],
) -> str:
    return _plan_fingerprint([
        asdict(registration)
        for registration in registrations
    ])


@dataclass(frozen=True)
class _LogisticsRegistrationPlan:
    """Validated batch of logistics objects for dynamic unit admission."""

    registrations: tuple[_UnitRegistration, ...]
    owner_token: object
    fingerprint: str
    live_units: tuple[tuple[str, Unit], ...] = ()
    live_unit_weapons: tuple[tuple[str, tuple[Any, ...]], ...] = ()


@dataclass(frozen=True)
class _LogisticsRestorePlan:
    """Validated, non-mutating logistics checkpoint commit plan."""

    elapsed_accumulator_seconds: float
    last_boundary_elapsed_seconds: float
    unit_eligible_from_seconds: dict[str, float]
    unit_last_accounted_seconds: dict[str, float]
    unit_interval_activity_seconds: dict[str, dict[str, float]]
    unit_interval_inactive_seconds: dict[str, float]
    last_observed_positions: dict[str, tuple[float, float, float]]
    last_boundary_positions: dict[str, tuple[float, float, float]]
    stockpile_state: dict[str, Any]
    supply_network_state: dict[str, Any]
    owner_token: object
    fingerprint: str


def _restore_plan_payload(plan: _LogisticsRestorePlan) -> dict[str, Any]:
    return {
        "schema_version": _LOGISTICS_RUNTIME_SCHEMA_VERSION,
        "elapsed_accumulator_seconds": plan.elapsed_accumulator_seconds,
        "last_boundary_elapsed_seconds": plan.last_boundary_elapsed_seconds,
        "unit_eligible_from_seconds": plan.unit_eligible_from_seconds,
        "unit_last_accounted_seconds": plan.unit_last_accounted_seconds,
        "unit_interval_activity_seconds": plan.unit_interval_activity_seconds,
        "unit_interval_inactive_seconds": plan.unit_interval_inactive_seconds,
        "last_observed_positions": plan.last_observed_positions,
        "last_boundary_positions": plan.last_boundary_positions,
        "stockpile_state": plan.stockpile_state,
        "supply_network_state": plan.supply_network_state,
    }


class LogisticsRuntime:
    """Own fixed-cadence logistics state, resupply, and activity-driven demand."""

    def __init__(
        self,
        *,
        config: LogisticsConfig,
        stockpile_manager: StockpileManager,
        supply_network_engine: SupplyNetworkEngine,
        supply_item_loader: SupplyItemLoader,
        disruption_engine: Any = None,
        consumption_engine: ConsumptionEngine | None = None,
    ) -> None:
        self._config = config
        self._stockpile = stockpile_manager
        self._network = supply_network_engine
        self._item_loader = supply_item_loader
        self._disruption = disruption_engine
        if consumption_engine is None:
            self._consumption = ConsumptionEngine(
                stockpile_manager._event_bus,
                stockpile_manager._rng,
                config=config.consumption,
            )
        else:
            if not isinstance(consumption_engine, ConsumptionEngine):
                raise TypeError(
                    "consumption_engine must be a ConsumptionEngine or None",
                )
            if not _strict_json_equal(
                consumption_engine.config.model_dump(mode="json"),
                config.consumption.model_dump(mode="json"),
            ):
                raise ValueError(
                    "consumption_engine config disagrees with LogisticsConfig.consumption",
                )
            self._consumption = consumption_engine
        self._plan_owner_token = object()
        self._medical_engine: Any = None
        self._elapsed_accumulator_seconds = 0.0
        self._last_boundary_elapsed_seconds = 0.0
        self._unit_eligible_from_seconds: dict[str, float] = {}
        self._unit_last_accounted_seconds: dict[str, float] = {}
        self._unit_interval_activity_seconds: dict[str, dict[str, float]] = {}
        self._unit_interval_inactive_seconds: dict[str, float] = {}
        self._last_observed_positions: dict[
            str,
            tuple[float, float, float],
        ] = {}
        self._last_boundary_positions: dict[
            str,
            tuple[float, float, float],
        ] = {}
        self._profiles = {
            (profile.side, profile.unit_type): profile
            for profile in config.unit_profiles
        }
        self._templates = tuple(
            sorted(config.route_templates, key=lambda route: route.route_id)
        )
        self._configured_depots: dict[str, _DepotContract] = {}
        self._consumption_config_state = copy.deepcopy(
            config.consumption.model_dump(mode="json"),
        )
        self._stockpile_config_state = copy.deepcopy(
            stockpile_manager.get_state()["config"],
        )
        self._network_config_state = copy.deepcopy(
            supply_network_engine.get_state()["config"],
        )

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def stockpile_manager(self) -> StockpileManager:
        return self._stockpile

    @property
    def supply_network_engine(self) -> SupplyNetworkEngine:
        return self._network

    @property
    def consumption_engine(self) -> ConsumptionEngine:
        return self._consumption

    @property
    def elapsed_accumulator_seconds(self) -> float:
        return self._elapsed_accumulator_seconds

    def has_unit_fuel_authority(self, unit_id: str) -> bool:
        """Return whether enabled logistics owns Class III / IIIA fuel for *unit_id*."""
        return self.enabled and self._stockpile.has_unit_fuel_supplies(unit_id)

    def unit_fuel_fraction(self, unit_id: str) -> float | None:
        """Return authoritative Class III / IIIA fuel fraction in ``[0, 1]``."""
        if not self.enabled:
            return None
        return self._stockpile.get_unit_fuel_fraction(unit_id)

    def consume_movement_fuel(
        self,
        unit: Unit,
        *,
        fraction_burned: float,
        timestamp: datetime | None = None,
    ) -> float:
        """Conservatively debit tactical movement fuel burn and sync ``unit.fuel_remaining``."""
        if not self.has_unit_fuel_authority(unit.entity_id):
            raise KeyError(
                f"Unit {unit.entity_id!r} has no enabled Class III/IIIA fuel authority",
            )
        new_fraction = self._stockpile.consume_unit_fuel_fraction(
            unit.entity_id,
            fraction_burned,
            timestamp=timestamp,
            require_catalog=True,
        )
        if hasattr(unit, "fuel_remaining"):
            object.__setattr__(unit, "fuel_remaining", new_fraction)
        if new_fraction <= 0.0:
            object.__setattr__(unit, "speed", 0.0)
        return new_fraction

    def has_unit_ammo_authority(
        self,
        unit_id: str,
        ammo_id: str | None = None,
    ) -> bool:
        """Return whether enabled logistics owns Class V ammunition for *unit_id*."""
        return self.enabled and self._stockpile.has_unit_ammo_supplies(
            unit_id,
            ammo_id,
        )

    def unit_ammo_fraction(self, unit_id: str) -> float | None:
        """Return authoritative Class V fraction in ``[0, 1]``, or None."""
        if not self.enabled:
            return None
        return self._stockpile.get_unit_ammo_fraction(unit_id)

    def class_ix_reachability(
        self,
        unit_id: str,
        *,
        side: str,
        item_id: str,
        enable_supply_network: bool = True,
    ) -> ClassIXAvailability:
        """Inspect organic Class IX stock and reachable same-side depot stock."""
        if not isinstance(enable_supply_network, bool):
            raise TypeError("enable_supply_network must be boolean")
        unit_on_hand = self._stockpile.get_unit_spares_available(
            unit_id,
            item_id,
        )
        unit_has_capacity = self._stockpile.has_unit_spares_supplies(
            unit_id,
            item_id,
        )
        if not self.enabled or not enable_supply_network or not unit_has_capacity:
            return ClassIXAvailability(
                unit_on_hand=unit_on_hand,
                unit_has_capacity=unit_has_capacity,
                reachable_depot_stock=0.0,
                reachable_depot_ids=(),
            )
        side_depot_nodes = self._network.list_nodes(
            side=side,
            node_type="DEPOT",
        )
        depot_node_ids = [node.node_id for node in side_depot_nodes]
        candidates = self._network.reachable_direct_depot_paths(
            _unit_node_id(unit_id),
            depot_node_ids,
        )
        seen_depots: set[str] = set()
        reachable_ids: list[str] = []
        reachable_stock = 0.0
        for depot_node_id, _route_path in candidates:
            depot_node = self._network.get_node(depot_node_id)
            depot_id = depot_node.linked_id
            if depot_id is None or depot_id in seen_depots:
                continue
            seen_depots.add(depot_id)
            depot = self._stockpile.get_depot(depot_id)
            if (
                depot.side != side
                or depot.condition <= 0.0
                or depot.throughput_tons_per_hour <= 0.0
            ):
                continue
            available = max(
                0.0,
                float(depot.inventory.available(CLASS_IX_SUPPLY_CLASS, item_id)),
            )
            if available > 0.0:
                reachable_stock += available
                reachable_ids.append(depot_id)
        return ClassIXAvailability(
            unit_on_hand=unit_on_hand,
            unit_has_capacity=unit_has_capacity,
            reachable_depot_stock=reachable_stock,
            reachable_depot_ids=tuple(sorted(reachable_ids)),
        )

    def consume_weapon_ammunition(
        self,
        unit_id: str,
        *,
        ammo_id: str,
        rounds: int,
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        timestamp: datetime | None = None,
    ) -> None:
        """Conservatively debit fired live weapon rounds from StockpileManager Class V."""
        if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds <= 0:
            raise ValueError(
                f"Fired ammunition rounds must be a positive integer; got {rounds!r}",
            )
        if not self.has_unit_ammo_authority(unit_id, ammo_id):
            raise KeyError(
                f"Unit {unit_id!r} has no enabled Class V authority for {ammo_id!r}",
            )
        shortfalls = self._stockpile.consume_unit_supplies(
            unit_id,
            {int(SupplyClass.CLASS_V): {ammo_id: float(rounds)}},
            timestamp=timestamp,
            require_catalog=True,
        )
        if shortfalls:
            raise RuntimeError(
                f"Split-brain ammunition expenditure for {unit_id!r}/{ammo_id!r}: "
                f"fired {rounds} rounds but StockpileManager had shortfall {shortfalls!r}",
            )
        if unit_weapons is not None and unit_id in unit_weapons:
            live_total = _physical_ammo_totals(unit_weapons[unit_id]).get(
                ammo_id,
                0,
            )
            stockpile_qty = self._stockpile.get_unit_inventory(
                unit_id,
            ).available(int(SupplyClass.CLASS_V), ammo_id)
            if not _is_whole_nonnegative(stockpile_qty) or int(stockpile_qty) != live_total:
                raise RuntimeError(
                    f"Split-brain Class V balance after firing for "
                    f"{unit_id!r}/{ammo_id!r}: live={live_total}, "
                    f"stockpile={stockpile_qty!r}",
                )

    def snapshot_planned_weapon_ammunition(
        self,
        planned_keys: Sequence[tuple[str, int, str]],
        unit_weapons: Mapping[str, Sequence[Any]],
    ) -> dict[tuple[str, str], int]:
        """Capture live magazine counts for Class V-managed planned weapons."""
        if not self.enabled or not planned_keys:
            return {}
        counts: dict[tuple[str, str], int] = {}
        for unit_id, src_idx, weapon_id in planned_keys:
            for att in unit_weapons.get(unit_id, ()):
                if (
                    att.source_equipment_index == src_idx
                    and att.weapon.weapon_id == weapon_id
                ):
                    for aid, qty in att.weapon.ammo_state.rounds_by_type.items():
                        if self.has_unit_ammo_authority(unit_id, aid):
                            counts[(unit_id, aid)] = (
                                counts.get((unit_id, aid), 0) + qty
                            )
        return counts

    def sync_planned_weapon_ammunition(
        self,
        before_counts: Mapping[tuple[str, str], int],
        planned_keys: Sequence[tuple[str, int, str]],
        unit_weapons: Mapping[str, Sequence[Any]],
        *,
        timestamp: datetime | None = None,
    ) -> None:
        """Debit exact fired rounds observed across scheduled indirect fire."""
        if not self.enabled or not before_counts:
            return
        after_counts = self.snapshot_planned_weapon_ammunition(
            planned_keys,
            unit_weapons,
        )
        for (unit_id, aid), before_rounds in sorted(before_counts.items()):
            spent = before_rounds - after_counts.get((unit_id, aid), 0)
            if spent > 0:
                self.consume_weapon_ammunition(
                    unit_id,
                    ammo_id=aid,
                    rounds=spent,
                    unit_weapons=unit_weapons,
                    timestamp=timestamp,
                )

    def initialize(
        self,
        depots_by_side: Mapping[str, Sequence[Any]],
        units: Sequence[Unit],
        *,
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        """Atomically materialize configured depots and initial unit topology."""
        if not self.enabled:
            return
        if (
            self._stockpile.list_depots()
            or self._stockpile.registered_unit_ids()
            or self._network.node_count()
            or self._network.route_count()
        ):
            raise ValueError("Logistics runtime is already initialized")

        stockpile_before = self._stockpile.get_state()
        network_before = self._network.get_state()
        depot_contracts_before = dict(self._configured_depots)
        try:
            for side in sorted(depots_by_side):
                depots = sorted(
                    depots_by_side[side],
                    key=lambda depot: depot.depot_id,
                )
                for depot_config in depots:
                    if depot_config.depot_id in self._configured_depots:
                        raise ValueError(
                            f"Duplicate depot ID {depot_config.depot_id!r}",
                        )
                    position = _position_from_values(depot_config.position)
                    depot = self._stockpile.create_depot(
                        depot_config.depot_id,
                        position,
                        DepotType[depot_config.depot_type],
                        side,
                        initial_inventory=_inventory(
                            depot_config.initial_inventory,
                        ),
                        capacity_tons=depot_config.capacity_tons,
                        throughput_tons_per_hour=(
                            depot_config.throughput_tons_per_hour
                        ),
                        condition=depot_config.condition,
                    )
                    self._network.add_node(
                        SupplyNode(
                            node_id=_depot_node_id(depot.depot_id),
                            position=depot.position,
                            node_type="DEPOT",
                            linked_id=depot.depot_id,
                            echelon_level=3,
                            throughput_tons_per_hour=(
                                depot.throughput_tons_per_hour
                            ),
                            side=side,
                        ),
                    )
                    self._configured_depots[depot.depot_id] = _DepotContract(
                        side=side,
                        depot_type=int(depot.depot_type),
                        position=_position_tuple(depot.position),
                        capacity_tons=float(depot.capacity_tons),
                        throughput_tons_per_hour=float(
                            depot.throughput_tons_per_hour,
                        ),
                        inventory_items=_inventory_item_pairs(
                            depot.inventory.get_state(),
                            f"configured depot {depot.depot_id} inventory",
                        ),
                    )

            plan = self.prepare_unit_registration(
                units,
                eligible_from_seconds=0.0,
                unit_weapons=unit_weapons,
            )
            self.commit_unit_registration(plan)
        except Exception:
            self._stockpile.set_state(stockpile_before)
            self._network.set_state(network_before)
            self._configured_depots = depot_contracts_before
            self._unit_eligible_from_seconds.clear()
            self._unit_last_accounted_seconds.clear()
            self._unit_interval_activity_seconds.clear()
            self._unit_interval_inactive_seconds.clear()
            self._last_observed_positions.clear()
            self._last_boundary_positions.clear()
            raise

    def prepare_unit_registration(
        self,
        units: Sequence[Unit],
        *,
        eligible_from_seconds: float,
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
    ) -> _LogisticsRegistrationPlan:
        """Validate a unit batch without mutating live logistics state."""
        if not self.enabled or not units:
            registrations: tuple[_UnitRegistration, ...] = ()
            return _LogisticsRegistrationPlan(
                registrations=registrations,
                owner_token=self._plan_owner_token,
                fingerprint=_registration_fingerprint(registrations),
            )
        if (
            isinstance(eligible_from_seconds, bool)
            or not isinstance(eligible_from_seconds, (int, float))
            or not math.isfinite(float(eligible_from_seconds))
            or float(eligible_from_seconds) < 0.0
        ):
            raise ValueError(
                "eligible_from_seconds must be finite and non-negative",
            )

        existing_unit_ids = set(self._stockpile.registered_unit_ids())
        existing_node_ids = {
            node.node_id
            for node in self._network.list_nodes()
        }
        existing_route_ids = {
            route.route_id
            for route in self._network.list_routes()
        }
        incoming_ids: set[str] = set()
        registrations: list[_UnitRegistration] = []
        live_units: list[tuple[str, Unit]] = []
        live_unit_weapons: list[tuple[str, tuple[Any, ...]]] = []
        for unit in sorted(units, key=lambda candidate: candidate.entity_id):
            unit_id = unit.entity_id
            if (
                not isinstance(unit_id, str)
                or not unit_id
                or unit_id in existing_unit_ids
                or unit_id in incoming_ids
            ):
                raise ValueError(
                    f"Duplicate or invalid logistics unit ID {unit_id!r}",
                )
            profile = self._profiles.get((_unit_side(unit), unit.unit_type))
            if profile is None:
                raise ValueError(
                    "No logistics profile for "
                    f"{_unit_side(unit)!r}/{unit.unit_type!r}",
                )
            maximum_map = _supply_map(profile.maximum_inventory)
            _validate_unit_fuel_capacity_contract(
                unit,
                maximum_map,
                self._item_loader,
                f"unit {unit_id!r} ({profile.side}/{profile.unit_type})",
            )
            attachments = (
                tuple(unit_weapons.get(unit_id, ()))
                if unit_weapons is not None
                else None
            )
            if attachments is not None:
                _validate_unit_class_v_capacity_contract(
                    unit_id,
                    maximum_map,
                    attachments,
                    f"profile {profile.side}/{profile.unit_type}",
                )
            incoming_ids.add(unit_id)
            node_id = _unit_node_id(unit_id)
            if node_id in existing_node_ids:
                raise ValueError(f"Duplicate supply node ID {node_id!r}")
            existing_node_ids.add(node_id)
            node = SupplyNode(
                node_id=node_id,
                position=unit.position,
                node_type="UNIT",
                linked_id=unit_id,
                side=_unit_side(unit),
            )

            routes: list[SupplyRoute] = []
            for template in self._matching_templates(profile):
                depot = self._stockpile.get_depot(template.depot_id)
                route_id = _expanded_route_id(template.route_id, unit_id)
                if route_id in existing_route_ids:
                    raise ValueError(f"Duplicate supply route ID {route_id!r}")
                existing_route_ids.add(route_id)
                distance_m = math.dist(unit.position, depot.position)
                routes.append(
                    SupplyRoute(
                        route_id=route_id,
                        from_node=_depot_node_id(template.depot_id),
                        to_node=node_id,
                        transport_mode=template.transport_mode_value,
                        distance_m=distance_m,
                        capacity_tons_per_hour=(
                            template.capacity_tons_per_hour
                        ),
                        base_transit_time_hours=(
                            distance_m
                            / (template.transport_speed_kph * 1000.0)
                        ),
                        condition=template.condition,
                        transport_speed_kph=template.transport_speed_kph,
                    ),
                )
            registrations.append(
                _UnitRegistration(
                    unit_id=unit_id,
                    inventory=self._profile_inventory(profile),
                    maximum=maximum_map,
                    node=node,
                    routes=tuple(routes),
                    eligible_from_seconds=float(eligible_from_seconds),
                    boundary_position=_position_tuple(unit.position),
                ),
            )
            live_units.append((unit_id, unit))
            if attachments is not None:
                live_unit_weapons.append((unit_id, attachments))
        prepared = tuple(registrations)
        return _LogisticsRegistrationPlan(
            registrations=prepared,
            owner_token=self._plan_owner_token,
            fingerprint=_registration_fingerprint(prepared),
            live_units=tuple(live_units),
            live_unit_weapons=tuple(live_unit_weapons),
        )

    @staticmethod
    def _profile_inventory(
        profile: UnitLogisticsProfileConfig,
    ) -> SupplyInventory:
        """Materialize every configured maximum item, including zero stock."""
        inventory = _inventory(profile.initial_inventory)
        for supply_class, items in sorted(
            _supply_map(profile.maximum_inventory).items(),
        ):
            for item_id in sorted(items):
                if inventory.available(supply_class, item_id) == 0.0:
                    inventory.add(supply_class, item_id, 0.0)
        return inventory

    @staticmethod
    def _profile_activity_overrides(
        profile: UnitLogisticsProfileConfig,
    ) -> dict[ActivityLevel, dict[int, dict[str, float]]]:
        overrides: dict[ActivityLevel, dict[int, dict[str, float]]] = {}
        if profile.defense_consumption_per_hour is not None:
            overrides[ActivityLevel.DEFENSE] = _supply_map(
                profile.defense_consumption_per_hour,
            )
        if profile.march_consumption_per_hour is not None:
            overrides[ActivityLevel.MARCH] = _supply_map(
                profile.march_consumption_per_hour,
            )
        if profile.combat_consumption_per_hour is not None:
            overrides[ActivityLevel.COMBAT] = _supply_map(
                profile.combat_consumption_per_hour,
            )
        return overrides

    def commit_unit_registration(
        self,
        plan: _LogisticsRegistrationPlan,
    ) -> None:
        """Atomically commit a previously validated registration batch."""
        if not isinstance(plan, _LogisticsRegistrationPlan):
            raise TypeError("plan must be a logistics registration plan")
        if (
            plan.owner_token is not self._plan_owner_token
            or plan.fingerprint
            != _registration_fingerprint(plan.registrations)
        ):
            raise ValueError(
                "Logistics registration plan is foreign or was mutated",
            )
        if not plan.registrations:
            return
        stockpile_before = self._stockpile.get_state()
        network_before = self._network.get_state()
        eligible_before = dict(self._unit_eligible_from_seconds)
        accounted_before = dict(self._unit_last_accounted_seconds)
        activity_before = copy.deepcopy(self._unit_interval_activity_seconds)
        inactive_before = dict(self._unit_interval_inactive_seconds)
        observed_before = dict(self._last_observed_positions)
        positions_before = dict(self._last_boundary_positions)
        live_units_map = dict(plan.live_units)
        live_weapons_map = dict(plan.live_unit_weapons)
        live_fuel_before: list[tuple[Unit, float | None, float]] = [
            (
                unit,
                getattr(unit, "fuel_remaining", None)
                if hasattr(unit, "fuel_remaining")
                else None,
                float(unit.speed),
            )
            for unit in live_units_map.values()
        ]
        live_ammo_before: list[tuple[Any, dict[str, Any]]] = [
            (weapon, weapon.ammo_state.get_state())
            for attachments in live_weapons_map.values()
            for weapon, _ in (_unpack_weapon_attachment(entry) for entry in attachments)
        ]
        try:
            for registration in plan.registrations:
                self._stockpile.register_unit_inventory(
                    registration.unit_id,
                    registration.inventory,
                    max_supplies=registration.maximum,
                )
                self._network.add_node(registration.node)
                for route in registration.routes:
                    self._network.add_route(route)
                self._unit_eligible_from_seconds[registration.unit_id] = (
                    registration.eligible_from_seconds
                )
                self._unit_last_accounted_seconds[registration.unit_id] = (
                    registration.eligible_from_seconds
                )
                self._unit_interval_activity_seconds[registration.unit_id] = {}
                self._unit_interval_inactive_seconds[registration.unit_id] = 0.0
                self._last_observed_positions[registration.unit_id] = (
                    registration.boundary_position
                )
                self._last_boundary_positions[registration.unit_id] = (
                    registration.boundary_position
                )
                unit = live_units_map.get(registration.unit_id)
                if unit is not None:
                    _sync_unit_live_fuel(unit, self._stockpile)
                attachments = live_weapons_map.get(registration.unit_id)
                if attachments is not None:
                    _sync_unit_live_magazines(
                        registration.unit_id,
                        attachments,
                        self._stockpile,
                    )
        except Exception:
            for unit, fuel_before, speed_before in live_fuel_before:
                if fuel_before is not None:
                    object.__setattr__(unit, "fuel_remaining", fuel_before)
                object.__setattr__(unit, "speed", speed_before)
            for weapon, ammo_before in live_ammo_before:
                weapon.ammo_state.set_state(ammo_before)
            self._stockpile.set_state(stockpile_before)
            self._network.set_state(network_before)
            self._unit_eligible_from_seconds = eligible_before
            self._unit_last_accounted_seconds = accounted_before
            self._unit_interval_activity_seconds = activity_before
            self._unit_interval_inactive_seconds = inactive_before
            self._last_observed_positions = observed_before
            self._last_boundary_positions = positions_before
            raise

    def _matching_templates(
        self,
        profile: UnitLogisticsProfileConfig,
    ) -> tuple[RouteTemplateConfig, ...]:
        return tuple(
            template
            for template in self._templates
            if (
                template.side == profile.side
                and profile.unit_type in template.unit_types
            )
        )

    def update(
        self,
        *,
        dt_seconds: float,
        interval_end: datetime,
        interval_end_elapsed_seconds: float,
        units: Sequence[Unit],
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        pre_tick_positions: Mapping[str, Sequence[float]] | None = None,
        active_unit_ids: set[str] | frozenset[str] | None = None,
        active_battle_unit_ids: set[str] | frozenset[str] = frozenset(),
        defensive_sides: set[str] | frozenset[str] = frozenset(),
        unit_activities: Mapping[str, ActivityLevel | int] | None = None,
        ground_state: Any = None,
        temperature_c: float | None = None,
        enable_supply_network: bool = True,
    ) -> None:
        """Advance logical logistics cadence and debit activity-driven demand.

        Each registered unit is classified once per logical interval slice from
        factual battle participation, spatial displacement (never ``Unit.speed``),
        defensive posture/side, and ambient environment conditions.
        """
        if not self.enabled:
            return
        if (
            isinstance(dt_seconds, bool)
            or not isinstance(dt_seconds, (int, float))
            or not math.isfinite(float(dt_seconds))
            or float(dt_seconds) < 0.0
        ):
            raise ValueError("dt_seconds must be finite and non-negative")
        if not isinstance(interval_end, datetime):
            raise TypeError("interval_end must be a datetime")
        if (
            isinstance(interval_end_elapsed_seconds, bool)
            or not isinstance(interval_end_elapsed_seconds, (int, float))
            or not math.isfinite(float(interval_end_elapsed_seconds))
            or float(interval_end_elapsed_seconds) < float(dt_seconds)
        ):
            raise ValueError(
                "interval_end_elapsed_seconds must be finite and not precede "
                "the tick start",
            )
        if not isinstance(enable_supply_network, bool):
            raise TypeError("enable_supply_network must be boolean")

        ground_code = logistics_ground_state_code(ground_state)
        ground_enum = GroundState(ground_code)
        ambient_temp_c = (
            _DEFAULT_AMBIENT_TEMPERATURE_C
            if temperature_c is None
            else temperature_c
        )
        temp_regime = classify_temperature_regime(
            ambient_temp_c,
            self._consumption.config,
        )

        if active_unit_ids is not None:
            if not isinstance(active_unit_ids, (set, frozenset)):
                raise TypeError(
                    "active_unit_ids must be a set, frozenset, or None",
                )
            for active_uid in active_unit_ids:
                if not isinstance(active_uid, str) or not active_uid:
                    raise ValueError(
                        f"Invalid active unit ID {active_uid!r}",
                    )

        if not isinstance(active_battle_unit_ids, (set, frozenset)):
            raise TypeError(
                "active_battle_unit_ids must be a set or frozenset of unit IDs",
            )
        for battle_uid in active_battle_unit_ids:
            if not isinstance(battle_uid, str) or not battle_uid:
                raise ValueError(
                    f"Invalid active battle unit ID {battle_uid!r}",
                )

        if not isinstance(defensive_sides, (set, frozenset)):
            raise TypeError(
                "defensive_sides must be a set or frozenset of side names",
            )
        normalized_defensive_sides = frozenset(defensive_sides)
        for side_name in normalized_defensive_sides:
            if not isinstance(side_name, str) or not side_name:
                raise ValueError(f"Invalid defensive side name {side_name!r}")

        unit_map = {unit.entity_id: unit for unit in units}
        if len(unit_map) != len(units):
            raise ValueError("Live logistics units contain duplicate IDs")
        registered_ids = sorted(self._unit_eligible_from_seconds)
        registered_set = set(registered_ids)
        missing_units = sorted(registered_set - set(unit_map))
        if missing_units:
            raise ValueError(
                f"Logistics topology contains missing live units {missing_units!r}",
            )
        for unit_id in registered_ids:
            unit = unit_map[unit_id]
            if (_unit_side(unit), unit.unit_type) not in self._profiles:
                raise ValueError(
                    "No logistics profile for live unit "
                    f"{unit_id!r} ({_unit_side(unit)!r}/{unit.unit_type!r})",
                )

        normalized_activities: dict[str, ActivityLevel] = {}
        if unit_activities is not None:
            if not isinstance(unit_activities, Mapping):
                raise TypeError("unit_activities must be a mapping or None")
            for uid, raw_activity in unit_activities.items():
                if uid not in registered_set:
                    raise ValueError(
                        f"Explicit activity references unregistered unit {uid!r}",
                    )
                normalized_activities[uid] = validate_activity_level(
                    raw_activity,
                )

        validated_pre_positions: dict[str, tuple[float, float, float]] = {}
        if pre_tick_positions is not None:
            if not isinstance(pre_tick_positions, Mapping):
                raise TypeError("pre_tick_positions must be a mapping or None")
            for uid in registered_ids:
                if uid in pre_tick_positions:
                    validated_pre_positions[uid] = _validate_position_tuple(
                        pre_tick_positions[uid],
                        f"pre_tick_positions[{uid!r}]",
                    )

        interval = self._config.update_interval_seconds
        total = self._elapsed_accumulator_seconds + float(dt_seconds)
        epsilon = min(
            interval * 1e-9,
            max(math.ulp(total), math.ulp(interval)) * 4.0,
        )
        tracked_tick_start = (
            self._last_boundary_elapsed_seconds
            + self._elapsed_accumulator_seconds
        )
        supplied_tick_start = (
            float(interval_end_elapsed_seconds) - float(dt_seconds)
        )
        chronology_tolerance = max(
            interval * 1e-12,
            math.ulp(tracked_tick_start) * 8.0,
            math.ulp(supplied_tick_start) * 8.0,
        )
        if not math.isclose(
            tracked_tick_start,
            supplied_tick_start,
            rel_tol=0.0,
            abs_tol=chronology_tolerance,
        ):
            raise ValueError(
                "Logistics cadence does not match the supplied logical tick",
            )

        post_positions = {
            unit_id: _position_tuple(unit_map[unit_id].position)
            for unit_id in registered_ids
        }
        first_slice_regimes: dict[str, str] = {}
        subsequent_slice_regimes: dict[str, str] = {}
        for unit_id in registered_ids:
            unit = unit_map[unit_id]
            post_pos = post_positions[unit_id]
            pre_pos = validated_pre_positions.get(unit_id, post_pos)
            moved_before_tick = pre_pos != self._last_observed_positions[unit_id]
            moved_during_tick = post_pos != pre_pos
            in_battle = unit_id in active_battle_unit_ids
            explicit = normalized_activities.get(unit_id)
            first_activity = _classify_unit_activity(
                unit,
                in_battle=in_battle,
                moved=moved_before_tick or moved_during_tick,
                defensive_sides=normalized_defensive_sides,
                explicit_activity=explicit,
            )
            subsequent_activity = _classify_unit_activity(
                unit,
                in_battle=in_battle,
                moved=moved_during_tick,
                defensive_sides=normalized_defensive_sides,
                explicit_activity=explicit,
            )
            first_slice_regimes[unit_id] = format_demand_regime_key(
                first_activity,
                temp_regime,
                ground_enum,
            )
            subsequent_slice_regimes[unit_id] = format_demand_regime_key(
                subsequent_activity,
                temp_regime,
                ground_enum,
            )

        def accrue_segment(
            seg_start: float,
            seg_end: float,
            *,
            use_first_slice: bool,
        ) -> None:
            if seg_end <= seg_start:
                return
            regimes = (
                first_slice_regimes
                if use_first_slice
                else subsequent_slice_regimes
            )
            for unit_id in registered_ids:
                eff_start = max(
                    seg_start,
                    self._unit_eligible_from_seconds[unit_id],
                )
                slice_seconds = seg_end - eff_start
                if slice_seconds <= 0.0:
                    continue
                is_active = (
                    unit_id in active_unit_ids
                    if active_unit_ids is not None
                    else unit_map[unit_id].status is UnitStatus.ACTIVE
                )
                if not is_active:
                    self._unit_interval_inactive_seconds[unit_id] += (
                        slice_seconds
                    )
                else:
                    buckets = self._unit_interval_activity_seconds[unit_id]
                    key = regimes[unit_id]
                    buckets[key] = buckets.get(key, 0.0) + slice_seconds

        complete_quanta = int(math.floor((total + epsilon) / interval))
        cursor = tracked_tick_start
        tick_end = float(interval_end_elapsed_seconds)

        if complete_quanta == 0:
            accrue_segment(cursor, tick_end, use_first_slice=True)
            self._elapsed_accumulator_seconds = total
            if float(dt_seconds) > 0.0:
                self._last_observed_positions.update(post_positions)
            return

        for quantum_index in range(complete_quanta):
            boundary_elapsed = (
                self._last_boundary_elapsed_seconds + interval
            )
            boundary_timestamp = interval_end - timedelta(
                seconds=(tick_end - boundary_elapsed),
            )
            if (
                quantum_index == complete_quanta - 1
                and abs(tick_end - boundary_elapsed) <= epsilon
            ):
                segment_end = boundary_elapsed
                next_cursor = tick_end
            else:
                segment_end = min(tick_end, boundary_elapsed)
                next_cursor = segment_end
            if segment_end > cursor:
                accrue_segment(
                    cursor,
                    segment_end,
                    use_first_slice=(quantum_index == 0),
                )
                self._elapsed_accumulator_seconds = (
                    boundary_elapsed - self._last_boundary_elapsed_seconds
                )
                cursor = next_cursor
                if quantum_index == 0:
                    self._last_observed_positions.update(post_positions)

            boundary_events: list[Event] = []
            self._run_quantum(
                boundary_elapsed_seconds=boundary_elapsed,
                boundary_timestamp=boundary_timestamp,
                units=unit_map,
                unit_weapons=unit_weapons,
                ground_state=ground_state,
                enable_supply_network=enable_supply_network,
                event_sink=boundary_events,
            )
            self._last_boundary_elapsed_seconds = boundary_elapsed
            self._elapsed_accumulator_seconds = 0.0
            # Events are post-commit notifications for exactly one boundary.
            # All observers are attempted before subscriber errors propagate;
            # committed cadence is never rolled back or retried.
            self._stockpile.publish_events(boundary_events)

        remaining = tick_end - self._last_boundary_elapsed_seconds
        if remaining > epsilon:
            accrue_segment(cursor, tick_end, use_first_slice=False)
            self._elapsed_accumulator_seconds = remaining
        else:
            self._elapsed_accumulator_seconds = 0.0
        self._last_observed_positions.update(post_positions)

    def _run_quantum(
        self,
        *,
        boundary_elapsed_seconds: float,
        boundary_timestamp: datetime,
        units: Mapping[str, Unit],
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        ground_state: Any,
        enable_supply_network: bool,
        event_sink: list[Event],
    ) -> None:
        interval_seconds = self._config.update_interval_seconds
        interval_hours = interval_seconds / 3600.0
        interval_start = boundary_elapsed_seconds - interval_seconds
        eligible_seconds = {
            unit_id: max(
                0.0,
                boundary_elapsed_seconds
                - max(
                    interval_start,
                    self._unit_last_accounted_seconds[unit_id],
                    eligible_from,
                ),
            )
            for unit_id, eligible_from in sorted(
                self._unit_eligible_from_seconds.items(),
            )
        }
        eligible_ids = {
            unit_id
            for unit_id, duration in eligible_seconds.items()
            if duration > 0.0
        }
        network_before = self._network.get_state()
        stockpile_before = self._stockpile.get_state()
        positions_before = dict(self._last_boundary_positions)
        accounted_before = dict(self._unit_last_accounted_seconds)
        activity_before = copy.deepcopy(self._unit_interval_activity_seconds)
        inactive_before = dict(self._unit_interval_inactive_seconds)
        live_fuel_before: list[tuple[Unit, float | None, float]] = [
            (
                unit,
                getattr(unit, "fuel_remaining", None)
                if hasattr(unit, "fuel_remaining")
                else None,
                float(unit.speed),
            )
            for unit_id in sorted(self._unit_eligible_from_seconds)
            if (unit := units.get(unit_id)) is not None
        ]
        live_ammo_before: list[tuple[Any, dict[str, Any]]] = (
            [
                (weapon, weapon.ammo_state.get_state())
                for unit_id in sorted(self._unit_eligible_from_seconds)
                for weapon, _ in (
                    _unpack_weapon_attachment(entry)
                    for entry in unit_weapons.get(unit_id, ())
                )
            ]
            if unit_weapons is not None
            else []
        )
        try:
            for unit_id in sorted(self._unit_eligible_from_seconds):
                unit = units.get(unit_id)
                if unit is None:
                    continue
                self._network.update_node_position(
                    _unit_node_id(unit_id),
                    unit.position,
                )
            self._network.begin_flow_interval()
            if enable_supply_network:
                self._network.update(
                    interval_hours,
                    logistics_ground_state_code(ground_state),
                )
                self._apply_blockades()
                self._resupply(
                    units=units,
                    unit_weapons=unit_weapons,
                    eligible_ids=eligible_ids,
                    interval_hours=interval_hours,
                    eligible_seconds=eligible_seconds,
                    timestamp=boundary_timestamp,
                    event_sink=event_sink,
                )
            self._consume_interval(
                units=units,
                eligible_ids=eligible_ids,
                timestamp=boundary_timestamp,
                event_sink=event_sink,
            )
            for unit_id in sorted(self._unit_eligible_from_seconds):
                unit = units.get(unit_id)
                if unit is not None:
                    self._last_boundary_positions[unit_id] = (
                        _position_tuple(unit.position)
                    )
                if (
                    self._unit_eligible_from_seconds[unit_id]
                    <= boundary_elapsed_seconds
                ):
                    self._unit_last_accounted_seconds[unit_id] = (
                        boundary_elapsed_seconds
                    )
                self._unit_interval_activity_seconds[unit_id] = {}
                self._unit_interval_inactive_seconds[unit_id] = 0.0
        except Exception:
            for unit, fuel_before, speed_before in live_fuel_before:
                if fuel_before is not None:
                    object.__setattr__(unit, "fuel_remaining", fuel_before)
                object.__setattr__(unit, "speed", speed_before)
            for weapon, ammo_before in live_ammo_before:
                weapon.ammo_state.set_state(ammo_before)
            self._stockpile.set_state(stockpile_before)
            self._network.set_state(network_before)
            self._last_boundary_positions = positions_before
            self._unit_last_accounted_seconds = accounted_before
            self._unit_interval_activity_seconds = activity_before
            self._unit_interval_inactive_seconds = inactive_before
            raise

    def _apply_blockades(self) -> None:
        if self._disruption is None:
            return
        blockades = sorted(
            self._disruption.active_blockades(),
            key=lambda blockade: blockade.blockade_id,
        )
        max_effectiveness = 0.0
        for blockade in blockades:
            for zone_id in sorted(blockade.sea_zone_ids):
                max_effectiveness = max(
                    max_effectiveness,
                    float(self._disruption.check_blockade(zone_id)),
                )
        if max_effectiveness <= 0.0:
            return
        penalty = max(0.01, 1.0 - max_effectiveness)
        for route in self._network.list_routes():
            if route.transport_mode is TransportMode.SEA:
                self._network.update_route_condition(
                    route.route_id,
                    route.condition * penalty,
                )

    def _resupply(
        self,
        *,
        units: Mapping[str, Unit],
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        eligible_ids: set[str],
        interval_hours: float,
        eligible_seconds: Mapping[str, float],
        timestamp: datetime,
        event_sink: list[Event],
    ) -> None:
        depot_remaining_tons = {
            depot.depot_id: (
                depot.throughput_tons_per_hour
                * depot.condition
                * interval_hours
            )
            for depot in self._stockpile.list_depots()
        }
        recipient_depot_remaining_tons: dict[tuple[str, str], float] = {}
        recipient_route_remaining_tons: dict[
            tuple[str, tuple[str, ...]],
            float,
        ] = {}
        for side in sorted({_unit_side(unit) for unit in units.values()}):
            side_depot_nodes = self._network.list_nodes(
                side=side,
                node_type="DEPOT",
            )
            depot_node_ids = [node.node_id for node in side_depot_nodes]
            side_units = sorted(
                (
                    unit
                    for unit in units.values()
                    if (
                        _unit_side(unit) == side
                        and unit.entity_id in eligible_ids
                        and unit.status is UnitStatus.ACTIVE
                    )
                ),
                key=lambda unit: unit.entity_id,
            )
            for unit in side_units:
                deficits = self._stockpile.get_unit_deficits(unit.entity_id)
                if not deficits:
                    continue
                candidates = self._network.reachable_direct_depot_paths(
                    _unit_node_id(unit.entity_id),
                    depot_node_ids,
                )
                for supply_class in sorted(deficits):
                    for item_id in sorted(deficits[supply_class]):
                        remaining_quantity = deficits[supply_class][item_id]
                        for depot_node_id, route_path in candidates:
                            if remaining_quantity <= 0.0:
                                break
                            depot_node = self._network.get_node(depot_node_id)
                            depot_id = depot_node.linked_id
                            if depot_id is None:
                                raise ValueError(
                                    f"Depot node {depot_node_id!r} is unlinked",
                                )
                            depot = self._stockpile.get_depot(depot_id)
                            if (
                                depot.side != side
                                or depot.inventory.available(
                                    supply_class,
                                    item_id,
                                )
                                <= 0.0
                            ):
                                continue
                            eligible_hours = (
                                eligible_seconds[unit.entity_id] / 3600.0
                            )
                            recipient_depot_key = (
                                unit.entity_id,
                                depot_id,
                            )
                            if (
                                recipient_depot_key
                                not in recipient_depot_remaining_tons
                            ):
                                recipient_depot_remaining_tons[
                                    recipient_depot_key
                                ] = (
                                    depot.throughput_tons_per_hour
                                    * depot.condition
                                    * eligible_hours
                                )
                            route_key = (
                                unit.entity_id,
                                tuple(
                                    route.route_id
                                    for route in route_path
                                ),
                            )
                            if route_key not in recipient_route_remaining_tons:
                                recipient_route_remaining_tons[route_key] = min(
                                    self._network.remaining_route_capacity_tons(
                                        route_path,
                                        interval_hours,
                                    ),
                                    self._network.compute_route_capacity(
                                        route_path,
                                    ) * eligible_hours,
                                )
                            max_tons = min(
                                depot_remaining_tons[depot_id],
                                recipient_depot_remaining_tons[
                                    recipient_depot_key
                                ],
                                recipient_route_remaining_tons[route_key],
                            )
                            if max_tons <= 0.0:
                                continue
                            delivery = self._stockpile.deliver_to_unit(
                                depot_id,
                                unit.entity_id,
                                supply_class,
                                item_id,
                                remaining_quantity,
                                max_tons,
                                timestamp,
                                int(route_path[0].transport_mode),
                                route_id=route_path[0].route_id,
                                event_sink=event_sink,
                            )
                            if delivery.quantity <= 0.0:
                                continue
                            if supply_class in FUEL_SUPPLY_CLASSES:
                                _sync_unit_live_fuel(unit, self._stockpile)
                            elif (
                                supply_class == int(SupplyClass.CLASS_V)
                                and unit_weapons is not None
                            ):
                                attachments = unit_weapons.get(unit.entity_id)
                                if attachments:
                                    _deliver_rounds_to_live_magazines(
                                        unit.entity_id,
                                        attachments,
                                        item_id,
                                        int(delivery.quantity),
                                    )
                            self._network.record_route_flow(
                                route_path,
                                delivery.quantity_tons,
                                interval_hours,
                            )
                            depot_remaining_tons[depot_id] -= (
                                delivery.quantity_tons
                            )
                            recipient_depot_remaining_tons[
                                recipient_depot_key
                            ] -= delivery.quantity_tons
                            recipient_route_remaining_tons[
                                route_key
                            ] -= delivery.quantity_tons
                            remaining_quantity -= delivery.quantity

    def _consume_interval(
        self,
        *,
        units: Mapping[str, Unit],
        eligible_ids: set[str],
        timestamp: datetime,
        event_sink: list[Event],
    ) -> None:
        """Debit catalog-backed activity demand once per eligible unit."""
        for unit_id in sorted(eligible_ids):
            buckets = self._unit_interval_activity_seconds.get(unit_id)
            if not buckets:
                continue
            unit = units[unit_id]
            profile = self._profiles[(_unit_side(unit), unit.unit_type)]
            demand = self._consumption.compute_profile_demand(
                idle_rates_per_hour=_supply_map(
                    profile.idle_consumption_per_hour,
                ),
                activity_rate_overrides=self._profile_activity_overrides(
                    profile,
                ),
                activity_seconds_by_regime=buckets,
                item_loader=self._item_loader,
            )
            if demand:
                self._stockpile.consume_unit_supplies(
                    unit_id,
                    demand,
                    timestamp=timestamp,
                    event_sink=event_sink,
                    require_catalog=True,
                )
                _sync_unit_live_fuel(unit, self._stockpile)

    def get_state(self) -> dict[str, Any]:
        """Return complete, JSON-safe runtime state."""
        return {
            "schema_version": _LOGISTICS_RUNTIME_SCHEMA_VERSION,
            "elapsed_accumulator_seconds": (
                self._elapsed_accumulator_seconds
            ),
            "last_boundary_elapsed_seconds": (
                self._last_boundary_elapsed_seconds
            ),
            "unit_eligible_from_seconds": {
                unit_id: self._unit_eligible_from_seconds[unit_id]
                for unit_id in sorted(self._unit_eligible_from_seconds)
            },
            "unit_last_accounted_seconds": {
                unit_id: self._unit_last_accounted_seconds[unit_id]
                for unit_id in sorted(self._unit_last_accounted_seconds)
            },
            "unit_interval_activity_seconds": {
                unit_id: {
                    regime_key: float(seconds)
                    for regime_key, seconds in sorted(
                        self._unit_interval_activity_seconds[unit_id].items(),
                    )
                }
                for unit_id in sorted(self._unit_interval_activity_seconds)
            },
            "unit_interval_inactive_seconds": {
                unit_id: float(self._unit_interval_inactive_seconds[unit_id])
                for unit_id in sorted(self._unit_interval_inactive_seconds)
            },
            "last_observed_positions": {
                unit_id: list(self._last_observed_positions[unit_id])
                for unit_id in sorted(self._last_observed_positions)
            },
            "last_boundary_positions": {
                unit_id: list(self._last_boundary_positions[unit_id])
                for unit_id in sorted(self._last_boundary_positions)
            },
            "consumption_config": copy.deepcopy(
                self._consumption_config_state,
            ),
            "stockpile": self._stockpile.get_state(),
            "supply_network": self._network.get_state(),
        }

    def _validate_checkpoint_envelopes(
        self,
        consumption_config_state: Any,
        stockpile_state: Any,
        network_state: Any,
    ) -> None:
        consumption_config = _require_exact_keys(
            consumption_config_state,
            set(self._consumption_config_state),
            "checkpoint consumption config",
        )
        try:
            ConsumptionConfig.model_validate(
                dict(consumption_config),
                strict=True,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Checkpoint consumption config is invalid",
            ) from exc
        if not _strict_json_equal(
            dict(consumption_config),
            self._consumption_config_state,
        ):
            raise ValueError(
                "Checkpoint consumption config differs from the scenario",
            )

        stockpile = _require_exact_keys(
            stockpile_state,
            {
                "config",
                "depots",
                "unit_inventories",
                "unit_max_supplies",
                "spoilage_accumulator",
            },
            "checkpoint stockpile",
        )
        stockpile_config = _require_exact_keys(
            stockpile["config"],
            set(self._stockpile_config_state),
            "checkpoint stockpile config",
        )
        try:
            StockpileConfig.model_validate(
                dict(stockpile_config),
                strict=True,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Checkpoint stockpile config is invalid",
            ) from exc
        if not _strict_json_equal(
            dict(stockpile_config),
            self._stockpile_config_state,
        ):
            raise ValueError(
                "Checkpoint stockpile config differs from the scenario",
            )
        raw_depots = stockpile["depots"]
        raw_inventories = stockpile["unit_inventories"]
        raw_maxima = stockpile["unit_max_supplies"]
        if not isinstance(raw_depots, Mapping):
            raise ValueError("Checkpoint depots must be a mapping")
        if not isinstance(raw_inventories, Mapping):
            raise ValueError("Checkpoint unit inventories must be a mapping")
        if not isinstance(raw_maxima, Mapping):
            raise ValueError("Checkpoint unit maxima must be a mapping")
        for depot_id, depot in raw_depots.items():
            _require_exact_keys(
                depot,
                {
                    "depot_id",
                    "position",
                    "depot_type",
                    "side",
                    "inventory",
                    "capacity_tons",
                    "throughput_tons_per_hour",
                    "condition",
                },
                f"checkpoint depot {depot_id!r}",
            )
            _inventory_item_pairs(
                depot["inventory"],
                f"checkpoint depot {depot_id!r} inventory",
            )
        for unit_id, inventory in raw_inventories.items():
            _inventory_item_pairs(
                inventory,
                f"checkpoint unit {unit_id!r} inventory",
            )
        for unit_id, maximum in raw_maxima.items():
            _inventory_item_pairs(
                {"items": maximum},
                f"checkpoint unit {unit_id!r} maximum",
            )

        network = _require_exact_keys(
            network_state,
            {"config", "nodes", "routes"},
            "checkpoint supply network",
        )
        network_config = _require_exact_keys(
            network["config"],
            set(self._network_config_state),
            "checkpoint supply-network config",
        )
        try:
            SupplyNetworkConfig.model_validate(
                dict(network_config),
                strict=True,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Checkpoint supply-network config is invalid",
            ) from exc
        if not _strict_json_equal(
            dict(network_config),
            self._network_config_state,
        ):
            raise ValueError(
                "Checkpoint supply-network config differs from the scenario",
            )
        raw_nodes = network["nodes"]
        raw_routes = network["routes"]
        if not isinstance(raw_nodes, Mapping):
            raise ValueError("Checkpoint supply nodes must be a mapping")
        if not isinstance(raw_routes, Mapping):
            raise ValueError("Checkpoint supply routes must be a mapping")
        for node_id, node in raw_nodes.items():
            _require_exact_keys(
                node,
                {
                    "node_id",
                    "position",
                    "node_type",
                    "linked_id",
                    "echelon_level",
                    "infrastructure_id",
                    "throughput_tons_per_hour",
                    "side",
                },
                f"checkpoint supply node {node_id!r}",
            )
        for route_id, route in raw_routes.items():
            _require_exact_keys(
                route,
                {
                    "route_id",
                    "from_node",
                    "to_node",
                    "transport_mode",
                    "distance_m",
                    "capacity_tons_per_hour",
                    "base_transit_time_hours",
                    "condition",
                    "current_flow_tons_per_hour",
                    "infrastructure_ids",
                    "transport_speed_kph",
                },
                f"checkpoint supply route {route_id!r}",
            )

    def _validate_catalog_pairs(
        self,
        pairs: frozenset[tuple[int, str]],
        label: str,
    ) -> None:
        for supply_class, item_id in sorted(pairs):
            try:
                definition = self._item_loader.get_definition(item_id)
                catalog_class = int(definition.supply_class_enum)
            except (KeyError, ValueError) as exc:
                raise ValueError(
                    f"{label} references unknown catalog item {item_id!r}",
                ) from exc
            if catalog_class != supply_class:
                raise ValueError(
                    f"{label} assigns item {item_id!r} to supply class "
                    f"{supply_class}, expected {catalog_class}",
                )

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | Sequence[Unit] | None = None,
        expected_weapon_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ) = None,
        expected_elapsed_seconds: float | None = None,
        allow_unaccounted_position_drift: bool = False,
    ) -> _LogisticsRestorePlan:
        """Validate checkpoint state without mutating live runtime objects."""
        if not isinstance(state, Mapping):
            raise TypeError("Logistics runtime state must be a mapping")
        if not isinstance(allow_unaccounted_position_drift, bool):
            raise TypeError(
                "allow_unaccounted_position_drift must be boolean",
            )
        expected_keys = {
            "schema_version",
            "elapsed_accumulator_seconds",
            "last_boundary_elapsed_seconds",
            "unit_eligible_from_seconds",
            "unit_last_accounted_seconds",
            "unit_interval_activity_seconds",
            "unit_interval_inactive_seconds",
            "last_observed_positions",
            "last_boundary_positions",
            "consumption_config",
            "stockpile",
            "supply_network",
        }
        if set(state) != expected_keys:
            raise ValueError(
                "Logistics runtime state key topology differs: "
                f"missing={sorted(expected_keys - set(state))!r}, "
                f"extra={sorted(set(state) - expected_keys)!r}",
            )
        schema_version = state["schema_version"]
        if (
            type(schema_version) is not int
            or schema_version != _LOGISTICS_RUNTIME_SCHEMA_VERSION
        ):
            raise ValueError(
                f"Unsupported logistics runtime checkpoint schema_version "
                f"{schema_version!r}; expected {_LOGISTICS_RUNTIME_SCHEMA_VERSION}",
            )
        accumulator = state["elapsed_accumulator_seconds"]
        if (
            isinstance(accumulator, bool)
            or not isinstance(accumulator, (int, float))
            or not math.isfinite(float(accumulator))
            or float(accumulator) < 0.0
        ):
            raise ValueError(
                "elapsed_accumulator_seconds must be finite and non-negative",
            )
        last_boundary = state["last_boundary_elapsed_seconds"]
        if (
            isinstance(last_boundary, bool)
            or not isinstance(last_boundary, (int, float))
            or not math.isfinite(float(last_boundary))
            or float(last_boundary) < 0.0
        ):
            raise ValueError(
                "last_boundary_elapsed_seconds must be finite and "
                "non-negative",
            )
        if not self.enabled and (
            float(accumulator) != 0.0
            or float(last_boundary) != 0.0
        ):
            raise ValueError(
                "Disabled logistics runtime cadence state must remain zero",
            )
        boundary_multiple = (
            float(last_boundary) / self._config.update_interval_seconds
        )
        if (
            not math.isfinite(boundary_multiple)
            or not math.isclose(
                boundary_multiple,
                round(boundary_multiple),
                rel_tol=0.0,
                abs_tol=max(
                    math.ulp(boundary_multiple) * 8.0,
                    1e-12,
                ),
            )
        ):
            raise ValueError(
                "last_boundary_elapsed_seconds is not on the configured "
                "cadence",
            )

        raw_eligible = state["unit_eligible_from_seconds"]
        raw_accounted = state["unit_last_accounted_seconds"]
        raw_activity = state["unit_interval_activity_seconds"]
        raw_inactive = state["unit_interval_inactive_seconds"]
        raw_observed = state["last_observed_positions"]
        raw_positions = state["last_boundary_positions"]
        if not isinstance(raw_eligible, Mapping):
            raise ValueError("unit_eligible_from_seconds must be a mapping")
        if not isinstance(raw_accounted, Mapping):
            raise ValueError(
                "unit_last_accounted_seconds must be a mapping",
            )
        if not isinstance(raw_activity, Mapping):
            raise ValueError(
                "unit_interval_activity_seconds must be a mapping",
            )
        if not isinstance(raw_inactive, Mapping):
            raise ValueError(
                "unit_interval_inactive_seconds must be a mapping",
            )
        if not isinstance(raw_observed, Mapping):
            raise ValueError("last_observed_positions must be a mapping")
        if not isinstance(raw_positions, Mapping):
            raise ValueError("last_boundary_positions must be a mapping")

        eligible: dict[str, float] = {}
        accounted: dict[str, float] = {}
        activity_seconds: dict[str, dict[str, float]] = {}
        inactive_seconds: dict[str, float] = {}
        observed_positions: dict[str, tuple[float, float, float]] = {}
        positions: dict[str, tuple[float, float, float]] = {}

        for unit_id, value in raw_eligible.items():
            if (
                not isinstance(unit_id, str)
                or not unit_id
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0.0
            ):
                raise ValueError(
                    f"Invalid logistics eligibility for {unit_id!r}",
                )
            eligible[unit_id] = float(value)
        for unit_id, value in raw_accounted.items():
            if (
                not isinstance(unit_id, str)
                or not unit_id
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0.0
            ):
                raise ValueError(
                    f"Invalid logistics accounting time for {unit_id!r}",
                )
            accounted[unit_id] = float(value)
        for unit_id, raw_buckets in raw_activity.items():
            if not isinstance(unit_id, str) or not unit_id:
                raise ValueError(
                    f"Invalid activity unit ID {unit_id!r}",
                )
            if not isinstance(raw_buckets, Mapping):
                raise ValueError(
                    f"Invalid interval activity buckets for {unit_id!r}",
                )
            parsed_buckets: dict[str, float] = {}
            for regime_key, duration in raw_buckets.items():
                parse_demand_regime_key(regime_key)
                if (
                    isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or not math.isfinite(float(duration))
                    or float(duration) <= 0.0
                ):
                    raise ValueError(
                        f"Invalid interval activity duration for "
                        f"{unit_id!r}/{regime_key!r}",
                    )
                parsed_buckets[regime_key] = float(duration)
            activity_seconds[unit_id] = {
                key: parsed_buckets[key]
                for key in sorted(parsed_buckets)
            }
        for unit_id, value in raw_inactive.items():
            if (
                not isinstance(unit_id, str)
                or not unit_id
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0.0
            ):
                raise ValueError(
                    f"Invalid interval inactive duration for {unit_id!r}",
                )
            inactive_seconds[unit_id] = float(value)
        for unit_id, values in raw_observed.items():
            if not isinstance(unit_id, str) or not unit_id:
                raise ValueError(f"Invalid observed position key {unit_id!r}")
            observed_positions[unit_id] = _validate_position_tuple(
                values,
                f"last observed position for {unit_id!r}",
            )
        for unit_id, values in raw_positions.items():
            if not isinstance(unit_id, str) or not unit_id:
                raise ValueError(f"Invalid boundary position key {unit_id!r}")
            positions[unit_id] = _validate_position_tuple(
                values,
                f"last boundary position for {unit_id!r}",
            )

        if not (
            set(eligible)
            == set(accounted)
            == set(activity_seconds)
            == set(inactive_seconds)
            == set(observed_positions)
            == set(positions)
        ):
            raise ValueError(
                "Logistics eligibility, accounting, activity, and position "
                "topology differ",
            )
        if expected_elapsed_seconds is not None:
            if (
                isinstance(expected_elapsed_seconds, bool)
                or not isinstance(expected_elapsed_seconds, (int, float))
                or not math.isfinite(float(expected_elapsed_seconds))
                or float(expected_elapsed_seconds) < 0.0
            ):
                raise ValueError(
                    "expected_elapsed_seconds must be finite and non-negative",
                )
            expected_elapsed = float(expected_elapsed_seconds)
            time_epsilon = max(
                math.ulp(expected_elapsed),
                math.ulp(self._config.update_interval_seconds),
            ) * 8.0
            for unit_id in eligible:
                if (
                    eligible[unit_id] > expected_elapsed + time_epsilon
                    or accounted[unit_id] > expected_elapsed + time_epsilon
                ):
                    raise ValueError(
                        f"Unit {unit_id!r} logistics time exceeds checkpoint "
                        "clock",
                    )
            if float(last_boundary) > expected_elapsed + time_epsilon:
                raise ValueError(
                    "Last logistics boundary exceeds checkpoint clock",
                )
            if self.enabled:
                expected_accumulator = expected_elapsed - float(last_boundary)
                if not math.isclose(
                    float(accumulator),
                    expected_accumulator,
                    rel_tol=0.0,
                    abs_tol=time_epsilon,
                ):
                    raise ValueError(
                        "Logistics cadence accumulator disagrees with "
                        "checkpoint clock",
                    )
        open_end_elapsed = float(last_boundary) + float(accumulator)
        for unit_id in eligible:
            expected_accounted = max(
                float(last_boundary),
                eligible[unit_id],
            )
            accounting_tolerance = max(
                math.ulp(expected_accounted) * 8.0,
                math.ulp(accounted[unit_id]) * 8.0,
                math.ulp(self._config.update_interval_seconds) * 8.0,
            )
            if not math.isclose(
                accounted[unit_id],
                expected_accounted,
                rel_tol=0.0,
                abs_tol=accounting_tolerance,
            ):
                raise ValueError(
                    f"Unit {unit_id!r} accounting time disagrees with the "
                    "last committed boundary and eligibility",
                )
            expected_open_seconds = max(
                0.0,
                open_end_elapsed - expected_accounted,
            )
            recorded_open_seconds = (
                sum(activity_seconds[unit_id].values())
                + inactive_seconds[unit_id]
            )
            duration_tolerance = max(
                1e-9,
                math.ulp(open_end_elapsed) * 16.0,
                math.ulp(self._config.update_interval_seconds) * 16.0,
            )
            if not math.isclose(
                recorded_open_seconds,
                expected_open_seconds,
                rel_tol=0.0,
                abs_tol=duration_tolerance,
            ):
                raise ValueError(
                    f"Unit {unit_id!r} open-interval activity duration "
                    f"({recorded_open_seconds}) disagrees with cadence "
                    f"({expected_open_seconds})",
                )

        self._validate_checkpoint_envelopes(
            state["consumption_config"],
            state["stockpile"],
            state["supply_network"],
        )
        # Manager set_state() stages complete replacement containers before
        # assignment, so shallow shells isolate validation without recursively
        # copying the shared EventBus, subscribers, recorder, or RNG streams.
        staged_stockpile = copy.copy(self._stockpile)
        staged_network = copy.copy(self._network)
        staged_stockpile.set_state(copy.deepcopy(dict(state["stockpile"])))
        staged_network.set_state(
            copy.deepcopy(dict(state["supply_network"])),
        )

        if expected_units is None:
            unit_map = {
                unit_id: None
                for unit_id in self._stockpile.registered_unit_ids()
            }
        elif isinstance(expected_units, Mapping):
            unit_map = dict(expected_units)
        else:
            unit_map = {
                unit.entity_id: unit
                for unit in expected_units
            }
        expected_registered = {
            unit_id
            for unit_id, unit in unit_map.items()
            if (
                unit is None
                or (_unit_side(unit), unit.unit_type) in self._profiles
            )
        } if self.enabled else set()
        if set(eligible) != expected_registered:
            raise ValueError(
                "Checkpoint logistics unit topology disagrees with the "
                f"force roster: expected={sorted(expected_registered)!r}, "
                f"actual={sorted(eligible)!r}",
            )
        if set(staged_stockpile.registered_unit_ids()) != expected_registered:
            raise ValueError(
                "Checkpoint stockpile unit topology disagrees with the roster",
            )
        if {
            depot.depot_id
            for depot in staged_stockpile.list_depots()
        } != set(self._configured_depots):
            raise ValueError("Checkpoint depot topology differs from scenario")

        expected_node_ids = {
            _depot_node_id(depot_id)
            for depot_id in self._configured_depots
        } | {
            _unit_node_id(unit_id)
            for unit_id in expected_registered
        }
        if {
            node.node_id
            for node in staged_network.list_nodes()
        } != expected_node_ids:
            raise ValueError("Checkpoint supply-node topology differs")

        staged_stockpile_state = staged_stockpile.get_state()
        current_stockpile_state = self._stockpile.get_state()
        expected_route_signatures: dict[
            str,
            tuple[str, str, int, float, float],
        ] = {}
        for unit_id in sorted(expected_registered):
            unit = unit_map.get(unit_id)
            if unit is None:
                current_node = self._network.get_node(_unit_node_id(unit_id))
                side = current_node.side
                expected_maximum = current_stockpile_state[
                    "unit_max_supplies"
                ][unit_id]
                matching = [
                    route
                    for route in self._network.list_routes()
                    if route.to_node == _unit_node_id(unit_id)
                ]
                for route in matching:
                    if route.transport_speed_kph is None:
                        raise ValueError(
                            f"Live route {route.route_id!r} has no speed",
                        )
                    expected_route_signatures[route.route_id] = (
                        route.from_node,
                        route.to_node,
                        int(route.transport_mode),
                        float(route.capacity_tons_per_hour),
                        float(route.transport_speed_kph),
                    )
            else:
                profile = self._profiles[(_unit_side(unit), unit.unit_type)]
                side = profile.side
                expected_maximum = _maximum_state(
                    _supply_map(profile.maximum_inventory),
                )
                for template in self._matching_templates(profile):
                    route_id = _expanded_route_id(
                        template.route_id,
                        unit_id,
                    )
                    expected_route_signatures[route_id] = (
                        _depot_node_id(template.depot_id),
                        _unit_node_id(unit_id),
                        int(template.transport_mode_value),
                        float(template.capacity_tons_per_hour),
                        float(template.transport_speed_kph),
                    )

            staged_maximum = staged_stockpile_state[
                "unit_max_supplies"
            ][unit_id]
            if not _strict_json_equal(
                staged_maximum,
                expected_maximum,
            ):
                raise ValueError(
                    f"Checkpoint unit {unit_id!r} maxima differ from its "
                    "scenario profile",
                )
            maximum_pairs = _inventory_item_pairs(
                {"items": staged_maximum},
                f"checkpoint unit {unit_id!r} maximum",
            )
            inventory_pairs = _inventory_item_pairs(
                staged_stockpile_state["unit_inventories"][unit_id],
                f"checkpoint unit {unit_id!r} inventory",
            )
            self._validate_catalog_pairs(
                maximum_pairs,
                f"checkpoint unit {unit_id!r} maximum",
            )
            self._validate_catalog_pairs(
                inventory_pairs,
                f"checkpoint unit {unit_id!r} inventory",
            )
            if inventory_pairs != maximum_pairs:
                raise ValueError(
                    f"Checkpoint unit {unit_id!r} inventory item topology "
                    "differs from its profile",
                )
            staged_class_v_max = staged_maximum.get(str(int(SupplyClass.CLASS_V)), {})
            staged_class_v_inv = staged_stockpile_state["unit_inventories"][unit_id][
                "items"
            ].get(str(int(SupplyClass.CLASS_V)), {})
            for aid, max_qty in sorted(staged_class_v_max.items()):
                if not _is_whole_nonnegative(max_qty) or int(max_qty) <= 0:
                    raise ValueError(
                        f"Checkpoint unit {unit_id!r} Class V maximum for "
                        f"{aid!r} must be a positive integer; got {max_qty!r}",
                    )
            for aid, inv_qty in sorted(staged_class_v_inv.items()):
                if not _is_whole_nonnegative(inv_qty):
                    raise ValueError(
                        f"Checkpoint unit {unit_id!r} Class V "
                        f"{aid!r} must be a whole integer number of "
                        f"rounds; got {inv_qty!r}",
                    )
            if unit is not None:
                _validate_checkpoint_live_fuel(
                    unit,
                    staged_stockpile,
                    self._item_loader,
                    f"Checkpoint unit {unit_id!r}",
                )
                if expected_weapon_states is not None:
                    if unit_id in expected_weapon_states:
                        _validate_checkpoint_live_weapons(
                            unit_id,
                            unit,
                            expected_weapon_states[unit_id],
                            staged_stockpile,
                            f"Checkpoint unit {unit_id!r}",
                        )
                    elif (
                        staged_stockpile.has_unit_ammo_supplies(unit_id)
                        and type(unit) is not Unit
                    ):
                        raise ValueError(
                            f"Checkpoint unit {unit_id!r} declares Class V "
                            "inventory but is missing from unit_weapon_states",
                        )

            node = staged_network.get_node(_unit_node_id(unit_id))
            if (
                node.node_type != "UNIT"
                or node.linked_id != unit_id
                or node.side != side
                or node.echelon_level != 0
                or node.infrastructure_id is not None
                or node.throughput_tons_per_hour != 100.0
                or _position_tuple(node.position) != positions[unit_id]
            ):
                raise ValueError(
                    f"Checkpoint unit node {unit_id!r} has invalid identity",
                )
            unit_had_open_window = (
                float(accumulator) == 0.0
                or eligible[unit_id] < open_end_elapsed
            )
            if (
                not allow_unaccounted_position_drift
                and unit is not None
                and unit_had_open_window
                and inactive_seconds[unit_id] == 0.0
                and not _has_movement_or_combat_bucket(
                    activity_seconds[unit_id],
                )
                and positions[unit_id] != _position_tuple(unit.position)
            ):
                raise ValueError(
                    f"Checkpoint unit {unit_id!r} boundary position disagrees "
                    "with its staged unit position while no movement or "
                    "combat is recorded",
                )
            if (
                float(accumulator) == 0.0
                and observed_positions[unit_id] != positions[unit_id]
            ):
                raise ValueError(
                    f"Checkpoint unit {unit_id!r} observed position disagrees "
                    "with boundary position at zero accumulator",
                )
        if {
            route.route_id
            for route in staged_network.list_routes()
        } != set(expected_route_signatures):
            raise ValueError("Checkpoint supply-route topology differs")

        for depot_id, contract in sorted(self._configured_depots.items()):
            depot = staged_stockpile.get_depot(depot_id)
            node = staged_network.get_node(_depot_node_id(depot_id))
            if (
                depot.side != contract.side
                or int(depot.depot_type) != contract.depot_type
                or _position_tuple(depot.position) != contract.position
                or depot.capacity_tons != contract.capacity_tons
                or (
                    depot.throughput_tons_per_hour
                    != contract.throughput_tons_per_hour
                )
                or node.node_type != "DEPOT"
                or node.linked_id != depot_id
                or node.side != contract.side
                or node.echelon_level != 3
                or node.infrastructure_id is not None
                or (
                    node.throughput_tons_per_hour
                    != contract.throughput_tons_per_hour
                )
                or _position_tuple(node.position) != contract.position
            ):
                raise ValueError(
                    f"Checkpoint depot {depot_id!r} differs from its scenario "
                    "declaration",
                )
            depot_pairs = _inventory_item_pairs(
                staged_stockpile_state["depots"][depot_id]["inventory"],
                f"checkpoint depot {depot_id!r} inventory",
            )
            self._validate_catalog_pairs(
                depot_pairs,
                f"checkpoint depot {depot_id!r} inventory",
            )
            if depot_pairs != contract.inventory_items:
                raise ValueError(
                    f"Checkpoint depot {depot_id!r} item topology differs "
                    "from its scenario declaration",
                )
            depot_class_v = staged_stockpile_state["depots"][depot_id][
                "inventory"
            ]["items"].get(str(int(SupplyClass.CLASS_V)), {})
            for aid, depot_qty in sorted(depot_class_v.items()):
                if not _is_whole_nonnegative(depot_qty):
                    raise ValueError(
                        f"Checkpoint depot {depot_id!r} Class V {aid!r} "
                        "must be a whole integer number of rounds; "
                        f"got {depot_qty!r}",
                    )
            if (
                depot.inventory.total_weight(self._item_loader)
                > depot.capacity_tons * 1000.0 + 1e-9
            ):
                raise ValueError(
                    f"Checkpoint depot {depot_id!r} exceeds capacity",
                )

        for route_id, signature in sorted(
            expected_route_signatures.items(),
        ):
            route = staged_network.get_route(route_id)
            from_node, to_node, mode, capacity, speed = signature
            if (
                route.from_node != from_node
                or route.to_node != to_node
                or int(route.transport_mode) != mode
                or route.capacity_tons_per_hour != capacity
                or route.transport_speed_kph != speed
                or route.infrastructure_ids
            ):
                raise ValueError(
                    f"Checkpoint route {route_id!r} differs from its scenario "
                    "template",
                )
            expected_distance = math.dist(
                staged_network.get_node(from_node).position,
                staged_network.get_node(to_node).position,
            )
            expected_transit = expected_distance / 1000.0 / speed
            geometry_tolerance = max(
                1e-12,
                math.ulp(expected_distance) * 8.0,
                math.ulp(expected_transit) * 8.0,
            )
            if (
                not math.isclose(
                    route.distance_m,
                    expected_distance,
                    rel_tol=0.0,
                    abs_tol=geometry_tolerance,
                )
                or not math.isclose(
                    route.base_transit_time_hours,
                    expected_transit,
                    rel_tol=0.0,
                    abs_tol=geometry_tolerance,
                )
            ):
                raise ValueError(
                    f"Checkpoint route {route_id!r} geometry is inconsistent",
                )

        plan = _LogisticsRestorePlan(
            elapsed_accumulator_seconds=float(accumulator),
            last_boundary_elapsed_seconds=float(last_boundary),
            unit_eligible_from_seconds=eligible,
            unit_last_accounted_seconds=accounted,
            unit_interval_activity_seconds=activity_seconds,
            unit_interval_inactive_seconds=inactive_seconds,
            last_observed_positions=observed_positions,
            last_boundary_positions=positions,
            stockpile_state=copy.deepcopy(dict(state["stockpile"])),
            supply_network_state=copy.deepcopy(
                dict(state["supply_network"]),
            ),
            owner_token=self._plan_owner_token,
            fingerprint="",
        )
        return replace(
            plan,
            fingerprint=_plan_fingerprint(_restore_plan_payload(plan)),
        )

    def commit_state(self, plan: _LogisticsRestorePlan) -> None:
        """Commit a prevalidated restore plan while retaining manager identity."""
        if not isinstance(plan, _LogisticsRestorePlan):
            raise TypeError("plan must be a logistics restore plan")
        if (
            plan.owner_token is not self._plan_owner_token
            or plan.fingerprint
            != _plan_fingerprint(_restore_plan_payload(plan))
        ):
            raise ValueError(
                "Logistics restore plan is foreign or was mutated",
            )
        stockpile_before = self._stockpile.get_state()
        network_before = self._network.get_state()
        try:
            self._stockpile.set_state(plan.stockpile_state)
            self._network.set_state(plan.supply_network_state)
        except Exception:
            self._stockpile.set_state(stockpile_before)
            self._network.set_state(network_before)
            raise
        self._elapsed_accumulator_seconds = (
            plan.elapsed_accumulator_seconds
        )
        self._last_boundary_elapsed_seconds = (
            plan.last_boundary_elapsed_seconds
        )
        self._unit_eligible_from_seconds = dict(
            plan.unit_eligible_from_seconds,
        )
        self._unit_last_accounted_seconds = dict(
            plan.unit_last_accounted_seconds,
        )
        self._unit_interval_activity_seconds = copy.deepcopy(
            plan.unit_interval_activity_seconds,
        )
        self._unit_interval_inactive_seconds = dict(
            plan.unit_interval_inactive_seconds,
        )
        self._last_observed_positions = dict(
            plan.last_observed_positions,
        )
        self._last_boundary_positions = dict(
            plan.last_boundary_positions,
        )

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | Sequence[Unit] | None = None,
        expected_weapon_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ) = None,
        expected_elapsed_seconds: float | None = None,
    ) -> None:
        """Validate and atomically restore runtime state."""
        self.commit_state(
            self.stage_state(
                state,
                expected_units=expected_units,
                expected_weapon_states=expected_weapon_states,
                expected_elapsed_seconds=expected_elapsed_seconds,
            ),
        )

    def bind_medical_engine(self, medical_engine: Any) -> None:
        """Bind the scenario-owned MedicalEngine for battle-casualty handoff."""
        self._medical_engine = medical_engine

    @property
    def medical_engine(self) -> Any:
        """Return the bound MedicalEngine, if any."""
        return self._medical_engine

    def class_viii_depot_availability(
        self,
        depot_id: str,
        *,
        side: str,
    ) -> ClassVIIIAvailability:
        """Return live Class VIII availability at *depot_id* for *side*."""
        try:
            depot = self._stockpile.get_depot(depot_id)
        except KeyError:
            depot = None
        if depot is None or depot.side != side or depot.condition <= 0.0:
            return ClassVIIIAvailability(
                depot_id=depot_id,
                side=side,
                operational=False,
                items_available={},
            )
        raw_items = depot.inventory.get_state().get("items", {}).get(
            str(CLASS_VIII_SUPPLY_CLASS),
            {},
        )
        return ClassVIIIAvailability(
            depot_id=depot_id,
            side=side,
            operational=True,
            items_available={
                item_id: max(0.0, float(raw_items[item_id]))
                for item_id in sorted(raw_items)
            },
        )


__all__ = [
    "ClassIXAvailability",
    "ClassVIIIAvailability",
    "LogisticsRuntime",
    "logistics_ground_state_code",
]
