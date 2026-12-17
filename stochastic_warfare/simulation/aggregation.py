"""Force aggregation and disaggregation for large-scale campaigns.

Provides :class:`AggregationEngine` which captures, merges, persists, and
restores complete per-unit state across concrete unit subclasses, live
weapon/sensor attachments, supply inventories/logistics, morale, targeting,
and movement diagnostics.  Units far from active battles are aggregated into
composite formations; they disaggregate when they approach the battle area.
"""

from __future__ import annotations

import copy
import math
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict

from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.runtime_failure import RuntimeFailureHandler
from stochastic_warfare.core.types import Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.morale.runtime import MoraleRuntime
from stochastic_warfare.simulation.aggregation_state import (
    ALLOWED_AGGREGATION_UNIT_CLASSES,
    ALWAYS_UNSUPPORTED_AGGREGATION_OWNER_NAMES,
    COORDINATED_AGGREGATION_OWNER_NAMES,
    EMPTY_ONLY_AGGREGATION_OWNER_NAMES,
    AggregationAttrition,
    allocate_proportional_losses,
    apply_attrition_and_displacement_to_unit,
    build_and_apply_constituent_loadouts,
    capture_unit_supply_snapshot,
    commit_supply_plan,
    compute_aggregate_summary,
    logistics_runtime_stage_elapsed_seconds,
    reconstruct_constituent_unit,
    reject_nonfinite_state,
    snapshot_initial_centroid,
    stage_constituent_unit_state,
    stage_movement_diagnostics_replacement,
    stage_sensor_states,
    stage_supply_aggregation,
    stage_supply_disaggregation,
    stage_supply_inventory,
    stage_weapon_states,
    state_values_equal,
    strict_finite_number,
    strict_non_negative_int,
    unit_side_str,
    unsupported_aggregation_owner_names,
    validate_archived_constituent_loadouts,
)
from stochastic_warfare.simulation.loadouts import (
    RuntimeLoadoutBuilder,
    RuntimeLoadouts,
)
from stochastic_warfare.simulation.movement_diagnostics import MovementDiagnostics
from stochastic_warfare.simulation.tactical_targeting import (
    TacticalTargetingRestorePlan,
    TacticalTargetingRuntime,
)

logger = get_logger(__name__)

_LOADOUT_OWNER_NAMES = (
    "unit_weapons",
    "unit_sensor_attachments",
    "unit_sensors",
    "equipment_resolutions",
)
UNSUPPORTED_AGGREGATION_OWNER_NAMES: tuple[str, ...] = tuple(
    sorted(
        ALWAYS_UNSUPPORTED_AGGREGATION_OWNER_NAMES
        | EMPTY_ONLY_AGGREGATION_OWNER_NAMES
    ),
)

_AGGREGATION_STATE_KEYS = frozenset({"config", "next_id", "aggregates"})
_AGGREGATION_CONFIG_KEYS = frozenset({
    "enable_aggregation",
    "aggregation_distance_m",
    "min_units_to_aggregate",
    "disaggregate_distance_m",
})
_AGGREGATE_STATE_KEYS = frozenset({
    "aggregate_id",
    "side",
    "unit_type",
    "position",
    "aggregate_combat_power",
    "aggregate_personnel",
    "aggregate_supply_state",
    "attrition",
    "snapshots",
})
_SNAPSHOT_STATE_KEYS = frozenset({
    "unit_state",
    "weapon_states",
    "sensor_states",
    "supply_inventory",
    "original_side",
    "original_index",
    "order_records",
})


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class AggregationConfig(BaseModel):
    """Tuning parameters for force aggregation."""

    model_config = ConfigDict(
        allow_inf_nan=False,
        extra="forbid",
        frozen=True,
        strict=True,
    )

    enable_aggregation: bool = False
    aggregation_distance_m: float = 50_000.0
    """Min distance from active battle to be eligible for aggregation."""

    min_units_to_aggregate: int = 4
    """Minimum group size to aggregate."""

    disaggregate_distance_m: float = 20_000.0
    """Disaggregate when this close to an active battle."""


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class UnitSnapshot:
    """Complete serialized state of a single unit across all subsystems."""

    unit_state: dict[str, Any]
    weapon_states: list[dict[str, Any]] = field(default_factory=list)
    sensor_states: list[dict[str, Any]] = field(default_factory=list)
    supply_inventory: dict[str, Any] | None = None
    original_side: str = ""
    original_index: int = 0
    order_records: list[dict[str, Any]] = field(default_factory=list)  # Phase 85


@dataclass
class AggregateUnit:
    """A formation-level composite replacing multiple individual units."""

    aggregate_id: str
    side: str
    unit_type: str
    position: Position
    constituent_snapshots: list[UnitSnapshot]
    aggregate_combat_power: float
    aggregate_personnel: int
    aggregate_supply_state: float
    parent_id: str | None = None
    attrition: AggregationAttrition = field(default_factory=AggregationAttrition)


# ---------------------------------------------------------------------------
# Validation & staging
# ---------------------------------------------------------------------------


def _stage_aggregation_config(raw_config: Any) -> AggregationConfig:
    """Stage one exact, immutable aggregation configuration."""
    if (
        not isinstance(raw_config, dict)
        or set(raw_config) != _AGGREGATION_CONFIG_KEYS
    ):
        raise ValueError("Aggregation config has invalid key topology")
    try:
        return AggregationConfig.model_validate(raw_config, strict=True)
    except ValueError as exc:
        raise ValueError(f"Aggregation config is invalid: {exc}") from exc


def _aggregate_ordinal(aggregate_id: Any) -> int:
    """Parse the canonical engine-owned aggregate identifier namespace."""
    if not isinstance(aggregate_id, str) or not aggregate_id.startswith("agg_"):
        raise ValueError("Aggregation IDs must use the canonical agg_#### form")
    suffix = aggregate_id.removeprefix("agg_")
    if not suffix.isdigit() or len(suffix) < 4:
        raise ValueError("Aggregation IDs must use the canonical agg_#### form")
    ordinal = int(suffix)
    if suffix != f"{ordinal:04d}":
        raise ValueError("Aggregation IDs must use the canonical agg_#### form")
    return ordinal


def _stage_snapshot(raw_snapshot: Any, *, side: str) -> UnitSnapshot:
    """Strictly stage one allowlisted concrete constituent snapshot."""
    if (
        not isinstance(raw_snapshot, dict)
        or set(raw_snapshot) != _SNAPSHOT_STATE_KEYS
    ):
        raise ValueError("Aggregate snapshot has invalid key topology")
    original_side = raw_snapshot["original_side"]
    if (
        not isinstance(original_side, str)
        or not original_side
        or original_side != original_side.strip()
        or original_side != side
    ):
        raise ValueError(
            "Aggregate snapshot original_side disagrees with archive side "
            f"{side!r}",
        )
    original_index = strict_non_negative_int(
        raw_snapshot["original_index"],
        label="Aggregate snapshot original_index",
    )
    if raw_snapshot["order_records"] != []:
        raise ValueError(
            "REM-016: aggregation order_records restoration is unsupported",
        )
    unit_state, _staged_unit = stage_constituent_unit_state(
        raw_snapshot["unit_state"],
        side=original_side,
    )
    unit_id = unit_state["entity_id"]
    if unit_state["status"] != int(UnitStatus.ACTIVE):
        raise ValueError(
            f"Aggregate constituent snapshot {unit_id!r} must be ACTIVE",
        )
    weapon_states = stage_weapon_states(
        raw_snapshot["weapon_states"],
        unit_id=unit_id,
        equipment=unit_state["equipment"],
    )
    sensor_states = stage_sensor_states(
        raw_snapshot["sensor_states"],
        unit_id=unit_id,
        equipment=unit_state["equipment"],
    )
    supply_inventory = stage_supply_inventory(
        raw_snapshot["supply_inventory"],
        unit_id=unit_id,
        unit_state=unit_state,
        weapon_states=weapon_states,
    )
    return UnitSnapshot(
        unit_state=unit_state,
        weapon_states=weapon_states,
        sensor_states=sensor_states,
        supply_inventory=supply_inventory,
        original_side=original_side,
        original_index=original_index,
        order_records=[],
    )


def _stage_aggregation_state(
    state: Any,
    *,
    expected_config: AggregationConfig,
) -> tuple[int, dict[str, AggregateUnit]]:
    """Validate the complete current aggregation envelope without mutation."""
    if not isinstance(state, dict) or set(state) != _AGGREGATION_STATE_KEYS:
        raise ValueError("Aggregation state has invalid key topology")
    reject_nonfinite_state(state, path="aggregation state")
    staged_config = _stage_aggregation_config(state["config"])
    if staged_config != expected_config:
        raise ValueError(
            "Aggregation checkpoint config does not match the runtime config",
        )
    next_id = strict_non_negative_int(
        state["next_id"],
        label="Aggregation next_id",
    )
    raw_aggregates = state["aggregates"]
    if not isinstance(raw_aggregates, dict):
        raise ValueError("Aggregation aggregates must be a mapping")
    if raw_aggregates and not staged_config.enable_aggregation:
        raise ValueError(
            "Active aggregates require aggregation config to be enabled",
        )

    staged_aggregates: dict[str, AggregateUnit] = {}
    seen_constituents: set[str] = set()
    seen_sides: set[str] = set()
    max_ordinal = -1
    for aggregate_id in sorted(raw_aggregates):
        ordinal = _aggregate_ordinal(aggregate_id)
        max_ordinal = max(max_ordinal, ordinal)
        raw_aggregate = raw_aggregates[aggregate_id]
        if (
            not isinstance(raw_aggregate, dict)
            or set(raw_aggregate) != _AGGREGATE_STATE_KEYS
        ):
            raise ValueError(
                f"Aggregate {aggregate_id!r} has invalid key topology",
            )
        if raw_aggregate["aggregate_id"] != aggregate_id:
            raise ValueError(
                f"Aggregate identity mismatch for {aggregate_id!r}",
            )
        side = raw_aggregate["side"]
        unit_type = raw_aggregate["unit_type"]
        if (
            not isinstance(side, str)
            or not side
            or side != side.strip()
            or not isinstance(unit_type, str)
            or not unit_type
        ):
            raise ValueError(f"Aggregate {aggregate_id!r} identity is malformed")
        if side in seen_sides:
            raise ValueError(
                f"Side {side!r} has more than one active aggregate",
            )
        seen_sides.add(side)

        raw_position = raw_aggregate["position"]
        if (
            not isinstance(raw_position, (list, tuple))
            or len(raw_position) != 3
        ):
            raise ValueError(f"Aggregate {aggregate_id!r} position is malformed")
        for index, coordinate in enumerate(raw_position):
            strict_finite_number(
                coordinate,
                label=f"aggregate {aggregate_id!r} position[{index}]",
            )
        combat_power = strict_finite_number(
            raw_aggregate["aggregate_combat_power"],
            label=f"aggregate {aggregate_id!r} combat power",
            minimum=0.0,
        )
        personnel = strict_non_negative_int(
            raw_aggregate["aggregate_personnel"],
            label=f"aggregate {aggregate_id!r} personnel",
        )
        supply_state = strict_finite_number(
            raw_aggregate["aggregate_supply_state"],
            label=f"aggregate {aggregate_id!r} supply state",
            minimum=0.0,
            maximum=1.0,
        )
        attrition = AggregationAttrition.from_state(raw_aggregate["attrition"])
        raw_snapshots = raw_aggregate["snapshots"]
        if not isinstance(raw_snapshots, list) or not raw_snapshots:
            raise ValueError(
                f"Aggregate {aggregate_id!r} requires snapshots",
            )
        snapshots = [
            _stage_snapshot(raw_snapshot, side=side)
            for raw_snapshot in raw_snapshots
        ]
        constituent_ids = tuple(
            snapshot.unit_state["entity_id"] for snapshot in snapshots
        )
        if constituent_ids != tuple(sorted(constituent_ids)):
            raise ValueError(
                f"Aggregate {aggregate_id!r} snapshots are not canonical",
            )
        if (
            len(constituent_ids) != len(set(constituent_ids))
            or set(constituent_ids) & seen_constituents
            or set(constituent_ids) & set(raw_aggregates)
        ):
            raise ValueError("Aggregate constituent identities are not disjoint")
        seen_constituents.update(constituent_ids)
        original_indexes = [snapshot.original_index for snapshot in snapshots]
        if len(original_indexes) != len(set(original_indexes)):
            raise ValueError(
                f"Aggregate {aggregate_id!r} original indexes are not unique",
            )

        unit_types = {snapshot.unit_state["unit_type"] for snapshot in snapshots}
        domains = {snapshot.unit_state["domain"] for snapshot in snapshots}
        if len(domains) != 1:
            raise ValueError(
                "Aggregate constituents must share one exact domain",
            )
        expected_type = (
            snapshots[0].unit_state["unit_type"]
            if len(unit_types) == 1
            else "mixed"
        )
        expected_personnel, expected_power, expected_supply = (
            compute_aggregate_summary(snapshots, attrition)
        )
        if (
            unit_type != expected_type
            or personnel != expected_personnel
            or not math.isclose(
                combat_power,
                expected_power,
                rel_tol=1e-12,
                abs_tol=1e-9,
            )
            or not math.isclose(
                supply_state,
                expected_supply,
                rel_tol=1e-12,
                abs_tol=1e-9,
            )
        ):
            raise ValueError(
                f"Aggregate {aggregate_id!r} summary disagrees with snapshots",
            )
        staged_aggregates[aggregate_id] = AggregateUnit(
            aggregate_id=aggregate_id,
            side=side,
            unit_type=unit_type,
            position=Position(*raw_position),
            constituent_snapshots=snapshots,
            aggregate_combat_power=combat_power,
            aggregate_personnel=personnel,
            aggregate_supply_state=supply_state,
            attrition=attrition,
        )
    if max_ordinal >= next_id:
        raise ValueError(
            "Aggregation next_id must be greater than every active aggregate ID",
        )
    return next_id, staged_aggregates


def _morale_runtime(ctx: Any) -> MoraleRuntime:
    """Return the mandatory morale owner for a roster mutation."""
    runtime = getattr(ctx, "morale_runtime", None)
    if runtime is None:
        raise RuntimeError(
            "Aggregation and disaggregation require MoraleRuntime",
        )
    return runtime


def _restore_mapping(target: Any, snapshot: dict[Any, Any]) -> None:
    """Restore a mutable mapping without replacing its identity."""
    target.clear()
    target.update(snapshot)


def _restore_roster(
    units_by_side: dict[str, list[Unit]],
    snapshot: dict[str, list[Unit]],
) -> None:
    """Restore side lists and their existing identities where possible."""
    for side in tuple(units_by_side):
        if side not in snapshot:
            del units_by_side[side]
    for side, units in snapshot.items():
        if side in units_by_side:
            units_by_side[side][:] = units
        else:
            units_by_side[side] = list(units)


def _roster_index(ctx: Any, *, operation: str) -> dict[str, Unit]:
    """Build an exact roster index without collapsing duplicate IDs."""
    units = [
        unit
        for side_units in ctx.units_by_side.values()
        for unit in side_units
    ]
    roster = {unit.entity_id: unit for unit in units}
    if len(roster) != len(units):
        raise ValueError(f"{operation} roster contains duplicate unit IDs")
    return roster


def _validate_supported_snapshots(
    snapshots: list[UnitSnapshot],
    *,
    expected_side: str | None = None,
) -> None:
    """Strictly validate every constituent snapshot in an aggregate."""
    original_indexes: set[int] = set()
    domains: set[Any] = set()
    for snapshot in snapshots:
        state = snapshot.unit_state
        unit_id = state.get("entity_id")
        snapshot_side = snapshot.original_side
        if (
            not isinstance(snapshot_side, str)
            or not snapshot_side
            or snapshot_side != snapshot_side.strip()
            or state.get("side") != snapshot_side
            or (expected_side is not None and snapshot_side != expected_side)
            or state.get("status") != int(UnitStatus.ACTIVE)
        ):
            raise ValueError(
                f"Aggregate snapshot {unit_id!r} side/status disagrees with "
                "its active aggregate baseline",
            )
        stage_constituent_unit_state(state, side=snapshot_side)
        stage_weapon_states(
            snapshot.weapon_states,
            unit_id=str(unit_id),
            equipment=state["equipment"],
        )
        stage_sensor_states(
            snapshot.sensor_states,
            unit_id=str(unit_id),
            equipment=state["equipment"],
        )
        stage_supply_inventory(
            snapshot.supply_inventory,
            unit_id=str(unit_id),
        )
        if snapshot.order_records:
            raise ValueError(
                "REM-016: aggregation order_records restoration is unsupported",
            )
        if (
            isinstance(snapshot.original_index, bool)
            or not isinstance(snapshot.original_index, int)
            or snapshot.original_index < 0
            or snapshot.original_index in original_indexes
        ):
            raise ValueError(
                "Aggregate snapshots require unique non-negative original "
                "roster indexes",
            )
        original_indexes.add(snapshot.original_index)
        domains.add(state.get("domain"))
    if len(domains) != 1:
        raise ValueError(
            "Aggregate constituents must share one exact domain",
        )


def _supported_owner_topology(
    ctx: Any,
    roster: dict[str, Unit],
    *,
    referenced_unit_ids: set[str] | frozenset[str] = frozenset(),
) -> tuple[
    tuple[MutableMapping[str, Any], ...],
    TacticalTargetingRuntime,
    TacticalTargetingRestorePlan,
    dict[str, str],
]:
    """Validate all coordinated context owners before roster mutation."""
    for unit_id in sorted(roster):
        unit = roster[unit_id]
        unit_cls_name = type(unit).__name__
        if (
            unit_cls_name not in ALLOWED_AGGREGATION_UNIT_CLASSES
            or type(unit) is not ALLOWED_AGGREGATION_UNIT_CLASSES[unit_cls_name]
        ):
            raise ValueError(
                f"Unknown aggregation unit_class {unit_cls_name!r} for unit "
                f"{unit_id!r}",
            )

    unsupported_owners = unsupported_aggregation_owner_names(
        ctx,
        referenced_unit_ids=referenced_unit_ids,
    )
    if unsupported_owners:
        raise ValueError(
            "REM-016: uncoordinated context state owners are present or "
            f"populated: {unsupported_owners!r}",
        )

    roster_ids = set(roster)
    loadout_owners: list[MutableMapping[str, Any]] = []
    for name in _LOADOUT_OWNER_NAMES:
        owner = getattr(ctx, name, None)
        if not isinstance(owner, MutableMapping):
            raise ValueError(f"{name} is not a mutable runtime mapping")
        owner_ids = set(owner)
        if owner_ids != roster_ids:
            raise ValueError(
                f"{name} topology disagrees with the roster: "
                f"missing={sorted(roster_ids - owner_ids)!r}, "
                f"extra={sorted(owner_ids - roster_ids)!r}",
            )
        loadout_owners.append(owner)

    try:
        validated_loadouts = RuntimeLoadouts(
            unit_weapons=loadout_owners[0],
            unit_sensor_attachments=loadout_owners[1],
            equipment_resolutions=loadout_owners[3],
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Runtime loadout projection is invalid: {exc}",
        ) from exc
    if dict(validated_loadouts.unit_sensors) != dict(loadout_owners[2]):
        raise ValueError(
            "unit_sensors is detached from the typed sensor projection",
        )

    targeting = getattr(ctx, "tactical_targeting", None)
    if type(targeting) is not TacticalTargetingRuntime:
        raise ValueError(
            "Aggregation requires the exact TacticalTargetingRuntime owner",
        )
    unit_sides = {
        unit_id: unit_side_str(roster[unit_id])
        for unit_id in sorted(roster)
    }
    if dict(targeting.registered_unit_sides) != unit_sides:
        raise ValueError(
            "Tactical-targeting topology disagrees with the roster",
        )
    targeting_before = targeting.stage_state(targeting.get_state())
    return tuple(loadout_owners), targeting, targeting_before, unit_sides


def _validate_active_aggregate_topology(
    aggregates: dict[str, AggregateUnit],
    roster: dict[str, Unit],
    morale_runtime: MoraleRuntime,
    units_by_side: dict[str, list[Unit]],
    *,
    allow_proxy_position_drift: bool = False,
) -> set[str]:
    """Cross-check active proxies and suspended constituents exactly."""
    morale_runtime.validate_bindings(roster)
    aggregate_ids = set(aggregates)
    raw_archives = morale_runtime.get_state().get("suspended_archives")
    if not isinstance(raw_archives, dict) or set(raw_archives) != aggregate_ids:
        raise ValueError(
            "Aggregation and morale archive IDs disagree",
        )

    archived_constituents: set[str] = set()
    aggregate_sides: set[str] = set()
    for aggregate_id in sorted(aggregate_ids):
        aggregate = aggregates[aggregate_id]
        if (
            not isinstance(aggregate_id, str)
            or not aggregate_id
            or aggregate.aggregate_id != aggregate_id
            or aggregate_id not in roster
        ):
            raise ValueError(
                "Active aggregate IDs must exactly identify one roster proxy",
            )
        proxy = roster[aggregate_id]
        if (
            type(proxy) is not Unit
            or unit_side_str(proxy) != aggregate.side
            or proxy.unit_type != aggregate.unit_type
            or (
                not allow_proxy_position_drift
                and proxy.position != aggregate.position
            )
        ):
            raise ValueError(
                "Active aggregate roster proxy disagrees with aggregate state",
            )
        if aggregate.side in aggregate_sides:
            raise ValueError(
                f"Side {aggregate.side!r} has more than one active aggregate",
            )
        aggregate_sides.add(aggregate.side)
        snapshots = aggregate.constituent_snapshots
        if not snapshots:
            raise ValueError("Active aggregates require constituent snapshots")
        _validate_supported_snapshots(
            snapshots,
            expected_side=aggregate.side,
        )
        archived_domain = snapshots[0].unit_state["domain"]
        side_units = units_by_side.get(aggregate.side, [])
        proxy_indexes = [
            index
            for index, unit in enumerate(side_units)
            if unit.entity_id == aggregate_id
        ]
        original_indexes = [snapshot.original_index for snapshot in snapshots]
        reconstructed_size = len(side_units) - 1 + len(snapshots)
        if (
            int(proxy.domain) != archived_domain
            or proxy_indexes != [min(original_indexes)]
            or any(index >= reconstructed_size for index in original_indexes)
        ):
            raise ValueError(
                "Active aggregate proxy domain/order disagrees with snapshots",
            )
        snapshot_ids = tuple(
            snapshot.unit_state.get("entity_id") for snapshot in snapshots
        )
        if (
            any(
                not isinstance(unit_id, str) or not unit_id
                for unit_id in snapshot_ids
            )
            or len(snapshot_ids) != len(set(snapshot_ids))
        ):
            raise ValueError(
                "Active aggregate snapshots require unique constituent IDs",
            )
        snapshot_id_set = set(snapshot_ids)
        if (
            snapshot_id_set & set(roster)
            or snapshot_id_set & aggregate_ids
            or snapshot_id_set & archived_constituents
        ):
            raise ValueError(
                "Active aggregate constituents must be globally disjoint "
                "from the live roster and other archives",
            )
        raw_archive = raw_archives[aggregate_id]
        raw_records = (
            raw_archive.get("constituent_records")
            if isinstance(raw_archive, dict)
            else None
        )
        if not isinstance(raw_records, dict) or set(raw_records) != snapshot_id_set:
            raise ValueError(
                "Aggregation snapshots and morale constituents disagree",
            )
        archived_constituents.update(snapshot_id_set)
    return archived_constituents


# ---------------------------------------------------------------------------
# Aggregation engine
# ---------------------------------------------------------------------------


class AggregationEngine:
    """Manages force aggregation and disaggregation.

    Parameters
    ----------
    config:
        Aggregation tuning parameters.
    rng:
        PRNG generator (retained for interface compatibility; aggregation and
        disaggregation consume zero RNG draws).
    event_bus:
        For publishing aggregation/disaggregation events.
    """

    def __init__(
        self,
        config: AggregationConfig | None = None,
        *,
        rng: np.random.Generator,
        event_bus: EventBus | None = None,
    ) -> None:
        self._config = config if config is not None else AggregationConfig()
        self._rng = rng
        self._bus = event_bus
        self._aggregates: dict[str, AggregateUnit] = {}
        self._next_id = 0

    # -- Position synchronization -------------------------------------------

    def sync_proxy_positions(self, ctx: Any) -> None:
        """Synchronize active aggregate centroids with moved roster proxies."""
        if not self._aggregates:
            return
        roster = {
            unit.entity_id: unit
            for side_units in ctx.units_by_side.values()
            for unit in side_units
        }
        for agg_id, agg in self._aggregates.items():
            proxy = roster.get(agg_id)
            if proxy is not None:
                agg.position = proxy.position

    # -- Snapshot / restore -------------------------------------------------

    def snapshot_unit(
        self,
        unit: Unit,
        ctx: Any,
        *,
        original_index: int = 0,
        failure_handler: RuntimeFailureHandler | None = None,
    ) -> UnitSnapshot:
        """Capture complete per-unit state from all subsystems."""
        unit_state = copy.deepcopy(unit.get_state())
        canonical_side = unit_side_str(unit)
        unit_state["side"] = canonical_side

        # Weapons
        weapon_states: list[dict[str, Any]] = []
        weapons = ctx.unit_weapons.get(unit.entity_id, [])
        for wpn_inst, _ammo_defs in weapons:
            weapon_states.append(copy.deepcopy(wpn_inst.get_state()))

        # Sensors
        sensor_states: list[dict[str, Any]] = []
        sensors = ctx.unit_sensors.get(unit.entity_id, [])
        for sensor in sensors:
            sensor_states.append(copy.deepcopy(sensor.get_state()))

        # Supply (inventory + maxima + enabled LogisticsRuntime metadata)
        supply_inv = capture_unit_supply_snapshot(
            unit.entity_id,
            ctx,
            failure_handler=failure_handler,
        )

        # Orders (Phase 85)
        order_records: list[dict[str, Any]] = []
        _order_exec = getattr(ctx, "order_execution", None)
        if _order_exec is not None:
            try:
                records = (
                    _order_exec.get_active_orders(unit.entity_id)
                    + _order_exec.get_pending_orders(unit.entity_id)
                )
            except Exception as exc:
                if failure_handler is None or not failure_handler(
                    "c2.order_execution",
                    "snapshot_orders",
                    exc,
                ):
                    raise
                records = ()
            for rec in records:
                try:
                    order_records.append(copy.deepcopy(rec.get_state()))
                except Exception as exc:
                    if failure_handler is None or not failure_handler(
                        "c2.order_execution",
                        "snapshot_order_record",
                        exc,
                    ):
                        raise

        return UnitSnapshot(
            unit_state=unit_state,
            weapon_states=weapon_states,
            sensor_states=sensor_states,
            supply_inventory=supply_inv,
            original_side=canonical_side,
            original_index=original_index,
            order_records=order_records,
        )

    def aggregate(
        self,
        unit_ids: list[str],
        ctx: Any,
        *,
        failure_handler: RuntimeFailureHandler | None = None,
    ) -> AggregateUnit | None:
        """Aggregate concrete units into a composite formation atomically.

        Captures exact concrete subclass state, personnel/equipment ordering,
        live weapon/sensor instance state, and supply/logistics attachments.
        Morale records move through ``MoraleRuntime`` as complete immutable
        records.  Consumes zero RNG draws.
        """
        if len(unit_ids) < self._config.min_units_to_aggregate:
            return None

        unit_ids = sorted(unit_ids)
        if len(unit_ids) != len(set(unit_ids)):
            raise ValueError("Aggregation unit IDs must be unique")

        roster_index = _roster_index(ctx, operation="Aggregation")
        units = [
            roster_index[unit_id]
            for unit_id in unit_ids
            if (
                unit_id in roster_index
                and roster_index[unit_id].status == UnitStatus.ACTIVE
            )
        ]
        if len(units) != len(unit_ids):
            return None

        sides = {unit_side_str(unit) for unit in units}
        if len(sides) != 1:
            return None
        side = sides.pop()
        domains = {unit.domain for unit in units}
        if len(domains) != 1:
            raise ValueError(
                "Aggregate constituents must share one exact domain",
            )
        domain = domains.pop()

        morale_runtime = _morale_runtime(ctx)
        archived_constituents = _validate_active_aggregate_topology(
            self._aggregates,
            roster_index,
            morale_runtime,
            ctx.units_by_side,
            allow_proxy_position_drift=True,
        )
        if set(unit_ids) & (set(self._aggregates) | archived_constituents):
            raise ValueError(
                "Aggregation candidates cannot be active proxies or "
                "suspended constituents",
            )
        (
            loadout_owners,
            targeting,
            targeting_before,
            unit_sides_before,
        ) = _supported_owner_topology(
            ctx,
            roster_index,
            referenced_unit_ids=set(unit_ids),
        )

        same_side_aggregates = tuple(
            aggregate_id
            for aggregate_id, aggregate in sorted(self._aggregates.items())
            if aggregate.side == side
        )
        if same_side_aggregates:
            raise ValueError(
                f"Side {side!r} already has active aggregate(s) "
                f"{same_side_aggregates!r}",
            )
        side_positions = {
            unit.entity_id: index
            for index, unit in enumerate(ctx.units_by_side[side])
        }
        snapshots = [
            self.snapshot_unit(
                unit,
                ctx,
                original_index=side_positions[unit.entity_id],
                failure_handler=failure_handler,
            )
            for unit in units
        ]
        _validate_supported_snapshots(snapshots, expected_side=side)

        loadout_builder = getattr(ctx, "loadout_builder", None)
        validate_archived_constituent_loadouts(
            snapshots=snapshots,
            loadout_builder=loadout_builder,
        )

        attrition = AggregationAttrition()
        total_personnel, total_power, avg_supply = compute_aggregate_summary(
            snapshots,
            attrition,
        )
        centroid = snapshot_initial_centroid(snapshots)
        unit_types = {u.unit_type for u in units}
        agg_type = units[0].unit_type if len(unit_types) == 1 else "mixed"

        if (
            isinstance(self._next_id, bool)
            or not isinstance(self._next_id, int)
            or self._next_id < 0
        ):
            raise ValueError("Aggregation next_id must be a non-negative integer")
        agg_id = f"agg_{self._next_id:04d}"
        if (
            agg_id in roster_index
            or agg_id in self._aggregates
            or agg_id in archived_constituents
        ):
            raise ValueError(
                f"Aggregate ID {agg_id!r} collides with existing topology",
            )
        agg = AggregateUnit(
            aggregate_id=agg_id,
            side=side,
            unit_type=agg_type,
            position=centroid,
            constituent_snapshots=snapshots,
            aggregate_combat_power=total_power,
            aggregate_personnel=total_personnel,
            aggregate_supply_state=avg_supply,
            attrition=attrition,
        )
        proxy = Unit(
            entity_id=agg_id,
            position=centroid,
            name=f"Aggregate ({len(units)} units)",
            unit_type=agg_type,
            side=side,
            domain=domain,
            status=UnitStatus.ACTIVE,
            speed=min(u.speed for u in units) if units else 0.0,
            max_speed=min(u.max_speed for u in units) if units else 0.0,
        )

        morale_plan = morale_runtime.prepare_aggregation(
            agg_id,
            unit_ids,
            proxy,
        )
        constituent_id_set = set(unit_ids)
        unit_sides_after = {
            unit_id: registered_side
            for unit_id, registered_side in unit_sides_before.items()
            if unit_id not in constituent_id_set
        }
        unit_sides_after[agg_id] = side
        unit_sides_after = dict(sorted(unit_sides_after.items()))
        post_roster = {
            uid: unit
            for uid, unit in roster_index.items()
            if uid not in constituent_id_set
        }
        post_roster[agg_id] = proxy

        diagnostics = getattr(ctx, "movement_diagnostics", None)
        diag_rollback = None
        diag_replacement = None
        if diagnostics is not None:
            if type(diagnostics) is not MovementDiagnostics:
                raise ValueError(
                    "Aggregation requires an exact MovementDiagnostics owner",
                )
            diag_rollback, diag_replacement = (
                stage_movement_diagnostics_replacement(
                    diagnostics,
                    removed_unit_ids=unit_ids,
                    added_unit_sides={agg_id: side},
                    expected_unit_sides=unit_sides_after,
                )
            )

        supply_mode, supply_before, supply_after = stage_supply_aggregation(
            ctx,
            agg_id=agg_id,
            proxy=proxy,
            constituent_ids=unit_ids,
            snapshots=snapshots,
            post_roster=post_roster,
        )

        roster_before = {
            roster_side: list(side_units)
            for roster_side, side_units in ctx.units_by_side.items()
        }
        weapons_before = dict(ctx.unit_weapons)
        sensor_attachments_before = dict(ctx.unit_sensor_attachments)
        sensors_before = dict(ctx.unit_sensors)
        resolutions_before = dict(ctx.equipment_resolutions)
        aggregates_before = dict(self._aggregates)
        next_id_before = self._next_id
        morale_committed = False
        diag_committed = False
        supply_committed = False

        try:
            morale_runtime.commit_aggregation(morale_plan)
            morale_committed = True

            retained_units = [
                unit
                for unit in ctx.units_by_side[side]
                if unit.entity_id not in constituent_id_set
            ]
            retained_units.insert(
                min(snapshot.original_index for snapshot in snapshots),
                proxy,
            )
            ctx.units_by_side[side][:] = retained_units
            for owner in loadout_owners:
                for unit_id in sorted(constituent_id_set):
                    owner.pop(unit_id)
                owner[agg_id] = ()
            targeting.replace_registered_units(
                expected_current=unit_sides_before,
                replacement=unit_sides_after,
            )
            if diagnostics is not None and diag_replacement is not None:
                diagnostics.commit_state(diag_replacement)
                diag_committed = True
            commit_supply_plan(ctx, supply_mode, supply_after)
            supply_committed = supply_mode != "none"
            self._aggregates[agg_id] = agg
            self._next_id += 1
            committed_roster = _roster_index(ctx, operation="Aggregation")
            _supported_owner_topology(ctx, committed_roster)
            _validate_active_aggregate_topology(
                self._aggregates,
                committed_roster,
                morale_runtime,
                ctx.units_by_side,
                allow_proxy_position_drift=True,
            )
        except Exception as exc:
            rollback_errors: list[Exception] = []
            try:
                _restore_roster(ctx.units_by_side, roster_before)
                _restore_mapping(ctx.unit_weapons, weapons_before)
                _restore_mapping(
                    ctx.unit_sensor_attachments,
                    sensor_attachments_before,
                )
                _restore_mapping(ctx.unit_sensors, sensors_before)
                _restore_mapping(
                    ctx.equipment_resolutions,
                    resolutions_before,
                )
                targeting.commit_state(targeting_before)
                if diag_committed and diagnostics is not None and diag_rollback is not None:
                    diagnostics.commit_state(diag_rollback)
                if supply_committed:
                    commit_supply_plan(ctx, supply_mode, supply_before)
                _restore_mapping(self._aggregates, aggregates_before)
                self._next_id = next_id_before
            except Exception as rollback_exc:
                rollback_errors.append(rollback_exc)
            if morale_committed:
                try:
                    morale_runtime.rollback_aggregation(morale_plan)
                except Exception as rollback_exc:
                    rollback_errors.append(rollback_exc)
            if rollback_errors:
                raise ExceptionGroup(
                    "Aggregation failed and rollback was incomplete",
                    [exc, *rollback_errors],
                ) from exc
            raise

        logger.info(
            "Aggregated %d units into %s (side=%s, power=%.0f)",
            len(units),
            agg_id,
            side,
            total_power,
        )

        return agg

    def apply_aggregate_losses(
        self,
        aggregate_id: str,
        ctx: Any,
        *,
        personnel_loss_fraction: float = 0.0,
        equipment_degradation_fraction: float = 0.0,
        ammo_expenditure_fraction: float = 0.0,
        supply_loss_fraction: float = 0.0,
    ) -> AggregateUnit:
        """Apply deterministic combat losses/attrition to an active aggregate.

        Losses compose multiplicatively, persist across checkpoints, and are
        distributed proportionally across restored constituents on
        disaggregation without consuming RNG.
        """
        agg = self._aggregates.get(aggregate_id)
        if agg is None:
            raise ValueError(f"Unknown active aggregate {aggregate_id!r}")

        step = AggregationAttrition(
            personnel_loss_fraction=personnel_loss_fraction,
            equipment_degradation_fraction=equipment_degradation_fraction,
            ammo_expenditure_fraction=ammo_expenditure_fraction,
            supply_loss_fraction=supply_loss_fraction,
        )
        roster_index = _roster_index(ctx, operation="Aggregate loss application")
        morale_runtime = _morale_runtime(ctx)
        _validate_active_aggregate_topology(
            self._aggregates,
            roster_index,
            morale_runtime,
            ctx.units_by_side,
            allow_proxy_position_drift=True,
        )
        new_attrition = agg.attrition.compose(
            personnel_loss_fraction=step.personnel_loss_fraction,
            equipment_degradation_fraction=step.equipment_degradation_fraction,
            ammo_expenditure_fraction=step.ammo_expenditure_fraction,
            supply_loss_fraction=step.supply_loss_fraction,
        )
        new_personnel, new_power, new_supply = compute_aggregate_summary(
            agg.constituent_snapshots,
            new_attrition,
        )

        # Stage proxy supply reduction if the proxy owns a live supply inventory.
        supply_mode = "none"
        supply_before: Any = None
        supply_after: Any = None
        if step.supply_loss_fraction > 0.0 or step.ammo_expenditure_fraction > 0.0:
            scale = 1.0 - step.supply_loss_fraction
            class_v_scale = 1.0 - max(
                step.supply_loss_fraction,
                step.ammo_expenditure_fraction,
            )
            class_v_key = str(int(SupplyClass.CLASS_V))
            logistics_runtime = getattr(ctx, "logistics_runtime", None)
            if (
                logistics_runtime is not None
                and getattr(logistics_runtime, "enabled", False)
                and aggregate_id
                in logistics_runtime.stockpile_manager.registered_unit_ids()
            ):
                lr_before = logistics_runtime.get_state()
                lr_next = copy.deepcopy(lr_before)
                inv_items = lr_next["stockpile"]["unit_inventories"][aggregate_id][
                    "items"
                ]
                for cls_key, bucket in inv_items.items():
                    for item_id in sorted(bucket):
                        if cls_key == class_v_key:
                            bucket[item_id] = float(
                                math.floor(
                                    max(0.0, bucket[item_id] * class_v_scale)
                                    + 1e-12,
                                ),
                            )
                        else:
                            bucket[item_id] = max(0.0, bucket[item_id] * scale)
                clock_elapsed_s = (
                    float(ctx.clock.elapsed.total_seconds())
                    if getattr(ctx, "clock", None) is not None
                    else 0.0
                )
                lr_elapsed = logistics_runtime_stage_elapsed_seconds(
                    lr_before,
                    clock_elapsed_s,
                )
                supply_before = logistics_runtime.stage_state(
                    lr_before,
                    expected_units=None,
                    expected_elapsed_seconds=lr_elapsed,
                )
                supply_after = logistics_runtime.stage_state(
                    lr_next,
                    expected_units=roster_index,
                    expected_elapsed_seconds=lr_elapsed,
                    allow_unaccounted_position_drift=True,
                )
                supply_mode = "logistics_runtime"
            else:
                stockpile = getattr(ctx, "stockpile_manager", None)
                if stockpile is not None and stockpile.has_unit_inventory(
                    aggregate_id,
                ):
                    st_before = stockpile.get_state()
                    st_next = copy.deepcopy(st_before)
                    inv_items = st_next["unit_inventories"][aggregate_id]["items"]
                    for cls_key, bucket in inv_items.items():
                        for item_id in sorted(bucket):
                            if cls_key == class_v_key:
                                bucket[item_id] = float(
                                    math.floor(
                                        max(0.0, bucket[item_id] * class_v_scale)
                                        + 1e-12,
                                    ),
                                )
                            else:
                                bucket[item_id] = max(0.0, bucket[item_id] * scale)
                    staged_sp = copy.copy(stockpile)
                    staged_sp.set_state(copy.deepcopy(st_next))
                    supply_before = st_before
                    supply_after = st_next
                    supply_mode = "stockpile"

        prev_attrition = agg.attrition
        prev_personnel = agg.aggregate_personnel
        prev_power = agg.aggregate_combat_power
        prev_supply = agg.aggregate_supply_state
        prev_position = agg.position
        supply_committed = False
        try:
            commit_supply_plan(ctx, supply_mode, supply_after)
            supply_committed = supply_mode != "none"
            agg.attrition = new_attrition
            agg.aggregate_personnel = new_personnel
            agg.aggregate_combat_power = new_power
            agg.aggregate_supply_state = new_supply
            proxy = roster_index[aggregate_id]
            agg.position = proxy.position
        except Exception:
            if supply_committed:
                commit_supply_plan(ctx, supply_mode, supply_before)
            agg.attrition = prev_attrition
            agg.aggregate_personnel = prev_personnel
            agg.aggregate_combat_power = prev_power
            agg.aggregate_supply_state = prev_supply
            agg.position = prev_position
            raise
        return copy.deepcopy(agg)

    def disaggregate(
        self,
        aggregate_id: str,
        ctx: Any,
        *,
        failure_handler: RuntimeFailureHandler | None = None,
    ) -> list[str]:
        """Restore exact concrete units, loadouts, and supply from an aggregate.

        The complete proxy morale record is checked against the runtime-owned
        baseline before any roster mutation.  A proxy that evolved—even away
        and back to the same enum state—cannot be lossily expanded.
        Consumes zero RNG draws.
        """
        agg = self._aggregates.get(aggregate_id)
        if agg is None:
            return []

        roster_index = _roster_index(ctx, operation="Disaggregation")
        morale_runtime = _morale_runtime(ctx)
        _validate_active_aggregate_topology(
            self._aggregates,
            roster_index,
            morale_runtime,
            ctx.units_by_side,
            allow_proxy_position_drift=True,
        )
        _validate_supported_snapshots(
            agg.constituent_snapshots,
            expected_side=agg.side,
        )
        (
            loadout_owners,
            targeting,
            targeting_before,
            unit_sides_before,
        ) = _supported_owner_topology(
            ctx,
            roster_index,
            referenced_unit_ids={aggregate_id},
        )

        proxy = roster_index[aggregate_id]
        initial_centroid = snapshot_initial_centroid(agg.constituent_snapshots)
        position_delta = (
            proxy.position.easting - initial_centroid.easting,
            proxy.position.northing - initial_centroid.northing,
            proxy.position.altitude - initial_centroid.altitude,
        )

        # Deterministic proportional personnel-loss allocation (zero RNG).
        capacities = [
            (
                snap.unit_state["entity_id"],
                (
                    sum(
                        1
                        for m in snap.unit_state["personnel"]
                        if m["injury"] <= 1
                    )
                    if snap.unit_state["personnel"]
                    else 4
                ),
            )
            for snap in agg.constituent_snapshots
        ]
        personnel_losses = allocate_proportional_losses(
            capacities,
            agg.attrition.personnel_loss_fraction,
        )

        restored_units: dict[str, Unit] = {}
        restored_sides: dict[str, str] = {}
        snapshots_by_id: dict[str, UnitSnapshot] = {}
        terminal_statuses: dict[str, UnitStatus] = {}
        for snap in agg.constituent_snapshots:
            unit = reconstruct_constituent_unit(snap.unit_state)
            if unit.entity_id in restored_units:
                raise ValueError(
                    "Aggregate snapshots contain duplicate unit ID "
                    f"{unit.entity_id!r}",
                )
            all_pers_lost, all_eq_destroyed = (
                apply_attrition_and_displacement_to_unit(
                    unit,
                    personnel_loss_count=personnel_losses[unit.entity_id],
                    attrition=agg.attrition,
                    position_delta=position_delta,
                )
            )
            if all_pers_lost:
                terminal_statuses[unit.entity_id] = UnitStatus.DESTROYED
            elif all_eq_destroyed:
                terminal_statuses[unit.entity_id] = UnitStatus.DISABLED
            restored_units[unit.entity_id] = unit
            restored_sides[unit.entity_id] = snap.original_side
            snapshots_by_id[unit.entity_id] = snap

        current_ids = {
            unit.entity_id
            for side_units in ctx.units_by_side.values()
            for unit in side_units
            if unit.entity_id != aggregate_id
        }
        collisions = current_ids & set(restored_units)
        if collisions:
            raise ValueError(
                "Disaggregation would duplicate active unit IDs: "
                f"{sorted(collisions)!r}",
            )
        restorations_by_side: dict[str, list[tuple[int, Unit]]] = {}
        for snapshot in agg.constituent_snapshots:
            unit_id = snapshot.unit_state["entity_id"]
            restorations_by_side.setdefault(snapshot.original_side, []).append(
                (snapshot.original_index, restored_units[unit_id]),
            )
        for side, restorations in restorations_by_side.items():
            side_units = ctx.units_by_side.get(side, [])
            retained_count = sum(
                unit.entity_id != aggregate_id for unit in side_units
            )
            restored_count = len(restorations)
            indexes = [index for index, _unit in restorations]
            if len(indexes) != len(set(indexes)) or any(
                index >= retained_count + restored_count for index in indexes
            ):
                raise ValueError(
                    "Aggregate original roster indexes cannot reconstruct "
                    f"side {side!r}",
                )

        # Deterministically rebuild and hydrate weapons/sensors without RNG.
        loadout_builder = getattr(ctx, "loadout_builder", None)
        (
            restored_weapons,
            restored_sensor_attachments,
            restored_sensors,
            restored_resolutions,
        ) = build_and_apply_constituent_loadouts(
            units_by_id=restored_units,
            snapshots_by_id=snapshots_by_id,
            loadout_builder=loadout_builder,
            attrition=agg.attrition,
        )

        morale_plan = morale_runtime.prepare_disaggregation(
            aggregate_id,
            restored_units,
        )
        unit_sides_after = {
            unit_id: registered_side
            for unit_id, registered_side in unit_sides_before.items()
            if unit_id != aggregate_id
        }
        unit_sides_after.update(restored_sides)
        unit_sides_after = dict(sorted(unit_sides_after.items()))
        post_roster = {
            uid: unit
            for uid, unit in roster_index.items()
            if uid != aggregate_id
        }
        post_roster.update(restored_units)

        diagnostics = getattr(ctx, "movement_diagnostics", None)
        diag_rollback = None
        diag_replacement = None
        if diagnostics is not None:
            if type(diagnostics) is not MovementDiagnostics:
                raise ValueError(
                    "Disaggregation requires an exact MovementDiagnostics owner",
                )
            diag_rollback, diag_replacement = (
                stage_movement_diagnostics_replacement(
                    diagnostics,
                    removed_unit_ids=(aggregate_id,),
                    added_unit_sides=restored_sides,
                    expected_unit_sides=unit_sides_after,
                )
            )

        supply_mode, supply_before, supply_after = stage_supply_disaggregation(
            ctx,
            agg_id=aggregate_id,
            proxy=proxy,
            snapshots=agg.constituent_snapshots,
            restored_units=restored_units,
            restored_weapons=restored_weapons,
            post_roster=post_roster,
            attrition=agg.attrition,
        )

        roster_before = {
            roster_side: list(side_units)
            for roster_side, side_units in ctx.units_by_side.items()
        }
        weapons_before = dict(ctx.unit_weapons)
        sensor_attachments_before = dict(ctx.unit_sensor_attachments)
        sensors_before = dict(ctx.unit_sensors)
        resolutions_before = dict(ctx.equipment_resolutions)
        aggregates_before = dict(self._aggregates)
        morale_committed = False
        diag_committed = False
        supply_committed = False

        try:
            morale_runtime.commit_disaggregation(morale_plan)
            morale_committed = True

            # Apply terminal status after morale disaggregation commit so
            # DISABLED/DESTROYED supersede retained morale cleanly.
            for uid, status in terminal_statuses.items():
                restored_units[uid].status = status

            for side_units in ctx.units_by_side.values():
                side_units[:] = [
                    unit
                    for unit in side_units
                    if unit.entity_id != aggregate_id
                ]
            loadout_replacements = (
                restored_weapons,
                restored_sensor_attachments,
                restored_sensors,
                restored_resolutions,
            )
            for owner, replacement_map in zip(
                loadout_owners,
                loadout_replacements,
                strict=True,
            ):
                owner.pop(aggregate_id)
                owner.update(replacement_map)
            for side, restorations in sorted(restorations_by_side.items()):
                side_units = ctx.units_by_side.setdefault(side, [])
                for original_index, unit in sorted(
                    restorations,
                    key=lambda item: item[0],
                ):
                    side_units.insert(original_index, unit)
            targeting.replace_registered_units(
                expected_current=unit_sides_before,
                replacement=unit_sides_after,
            )
            if diagnostics is not None and diag_replacement is not None:
                diagnostics.commit_state(diag_replacement)
                diag_committed = True
            commit_supply_plan(ctx, supply_mode, supply_after)
            supply_committed = supply_mode != "none"
            self._aggregates.pop(aggregate_id)
            committed_roster = _roster_index(ctx, operation="Disaggregation")
            _supported_owner_topology(ctx, committed_roster)
            _validate_active_aggregate_topology(
                self._aggregates,
                committed_roster,
                morale_runtime,
                ctx.units_by_side,
                allow_proxy_position_drift=True,
            )
        except Exception as exc:
            rollback_errors: list[Exception] = []
            try:
                _restore_roster(ctx.units_by_side, roster_before)
                _restore_mapping(ctx.unit_weapons, weapons_before)
                _restore_mapping(
                    ctx.unit_sensor_attachments,
                    sensor_attachments_before,
                )
                _restore_mapping(ctx.unit_sensors, sensors_before)
                _restore_mapping(
                    ctx.equipment_resolutions,
                    resolutions_before,
                )
                targeting.commit_state(targeting_before)
                if (
                    diag_committed
                    and diagnostics is not None
                    and diag_rollback is not None
                ):
                    diagnostics.commit_state(diag_rollback)
                if supply_committed:
                    commit_supply_plan(ctx, supply_mode, supply_before)
                _restore_mapping(self._aggregates, aggregates_before)
            except Exception as rollback_exc:
                rollback_errors.append(rollback_exc)
            if morale_committed:
                try:
                    morale_runtime.rollback_disaggregation(morale_plan)
                except Exception as rollback_exc:
                    rollback_errors.append(rollback_exc)
            if rollback_errors:
                raise ExceptionGroup(
                    "Disaggregation failed and rollback was incomplete",
                    [exc, *rollback_errors],
                ) from exc
            raise

        restored_ids = list(restored_units)

        logger.info(
            "Disaggregated %s into %d units (side=%s)",
            aggregate_id,
            len(restored_ids),
            agg.side,
        )

        return restored_ids

    # -- Candidate detection ------------------------------------------------

    def check_aggregation_candidates(
        self,
        ctx: Any,
        battle_positions: list[Position] | None = None,
    ) -> list[list[str]]:
        """Find groups of units eligible for aggregation.

        Criteria: same side, not in active battle, distance from nearest
        battle > aggregation_distance_m, group size >= min_units.
        """
        if not self._config.enable_aggregation:
            return []

        battle_pos = battle_positions or []
        agg_dist = self._config.aggregation_distance_m
        min_units = self._config.min_units_to_aggregate

        candidates: list[list[str]] = []
        active_aggregate_sides = {
            aggregate.side for aggregate in self._aggregates.values()
        }

        for side in sorted(ctx.units_by_side):
            units = ctx.units_by_side[side]
            if side in active_aggregate_sides:
                continue
            eligible: list[Unit] = []
            for u in units:
                if u.status != UnitStatus.ACTIVE:
                    continue
                if u.entity_id in self._aggregates:
                    continue  # Already an aggregate proxy

                far_enough = True
                for bp in battle_pos:
                    dx = u.position.easting - bp.easting
                    dy = u.position.northing - bp.northing
                    if math.sqrt(dx * dx + dy * dy) < agg_dist:
                        far_enough = False
                        break
                if far_enough:
                    eligible.append(u)

            by_type: dict[str, list[str]] = {}
            for u in eligible:
                by_type.setdefault(u.unit_type, []).append(u.entity_id)

            eligible_groups = [
                sorted(by_type[unit_type])
                for unit_type in sorted(by_type)
                if len(by_type[unit_type]) >= min_units
            ]
            if eligible_groups:
                candidates.append(eligible_groups[0])

        return candidates

    def check_disaggregation_triggers(
        self,
        ctx: Any,
        battle_positions: list[Position] | None = None,
    ) -> list[str]:
        """Find aggregates that should be disaggregated.

        Trigger: distance from nearest active battle < disaggregate_distance_m.
        Uses the live roster proxy position when available.
        """
        if not self._config.enable_aggregation:
            return []

        battle_pos = battle_positions or []
        disagg_dist = self._config.disaggregate_distance_m
        roster_positions = {
            unit.entity_id: unit.position
            for side_units in ctx.units_by_side.values()
            for unit in side_units
        }
        to_disagg: list[str] = []

        for agg_id, agg in self._aggregates.items():
            pos = roster_positions.get(agg_id, agg.position)
            for bp in battle_pos:
                dx = pos.easting - bp.easting
                dy = pos.northing - bp.northing
                if math.sqrt(dx * dx + dy * dy) < disagg_dist:
                    to_disagg.append(agg_id)
                    break

        return sorted(to_disagg)

    # -- State persistence --------------------------------------------------

    @property
    def config(self) -> AggregationConfig:
        """Immutable aggregation configuration owned by this runtime."""
        return self._config

    @property
    def active_aggregates(self) -> dict[str, AggregateUnit]:
        """Detached snapshots of the currently active aggregates."""
        return copy.deepcopy(self._aggregates)

    def get_state(self) -> dict[str, Any]:
        """Capture aggregation engine state."""
        state = {
            "config": self._config.model_dump(mode="json"),
            "next_id": self._next_id,
            "aggregates": {
                agg_id: {
                    "aggregate_id": agg.aggregate_id,
                    "side": agg.side,
                    "unit_type": agg.unit_type,
                    "position": tuple(agg.position),
                    "aggregate_combat_power": agg.aggregate_combat_power,
                    "aggregate_personnel": agg.aggregate_personnel,
                    "aggregate_supply_state": agg.aggregate_supply_state,
                    "attrition": agg.attrition.to_state(),
                    "snapshots": [
                        {
                            "unit_state": s.unit_state,
                            "weapon_states": s.weapon_states,
                            "sensor_states": s.sensor_states,
                            "supply_inventory": s.supply_inventory,
                            "original_side": s.original_side,
                            "original_index": s.original_index,
                            "order_records": s.order_records,
                        }
                        for s in agg.constituent_snapshots
                    ],
                }
                for agg_id, agg in sorted(self._aggregates.items())
            },
        }
        return copy.deepcopy(state)

    def set_state(self, state: dict[str, Any]) -> None:
        """Atomically restore one strict current aggregation envelope."""
        next_id, aggregates = _stage_aggregation_state(
            state,
            expected_config=self._config,
        )
        self._next_id = next_id
        self._aggregates.clear()
        self._aggregates.update(aggregates)


__all__ = [
    "ALLOWED_AGGREGATION_UNIT_CLASSES",
    "AggregationAttrition",
    "AggregationConfig",
    "AggregationEngine",
    "AggregateUnit",
    "COORDINATED_AGGREGATION_OWNER_NAMES",
    "RuntimeLoadoutBuilder",
    "UNSUPPORTED_AGGREGATION_OWNER_NAMES",
    "UnitSnapshot",
    "state_values_equal",
    "unsupported_aggregation_owner_names",
]
