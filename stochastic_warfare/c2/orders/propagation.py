"""Order propagation engine — C2 friction, topology routing, acknowledgement, and tracking.

Grounded in FM 6-0 (Commander and Staff Organization and Operations), FM 6-02
(Signal Support to Operations), and ATP 6-02.53 (Techniques for Tactical Radios
and Retransmission).

Each order propagation step models:
- Authority checks (when ``CommandEngine`` is bound)
- Loaded HQ -> relay* -> subordinate communications routing via
  ``CommunicationsEngine`` (range, LOS, EMCON, jamming, congestion, era links,
  and RF/courier interception)
- Planning/processing delay: ``base_time(echelon) * type_mult * priority_mult * (2 - staff_eff) * lognormal(0, sigma)``
- Misinterpretation probability scaled by staff effectiveness and real end-to-end
  route quality
- Return-path acknowledgement (``OrderAcknowledgedEvent``) and full in-flight
  order lifecycle persistence (``TYPED_ATOMIC`` v119 checkpoint owner)
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

from stochastic_warfare.c2.command import CommandEngine, CommandStatus
from stochastic_warfare.c2.communications import (
    CommDeliveryResult,
    CommunicationsEngine,
)
from stochastic_warfare.c2.events import (
    CommsLostEvent,
    OrderIssuedEvent,
    OrderMisunderstoodEvent,
    OrderReceivedEvent,
)
from stochastic_warfare.c2.orders.types import (
    Order,
    OrderPriority,
    OrderStatus,
    OrderType,
)
from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.organization.echelons import EchelonLevel

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Planning time lookup (base seconds per echelon)
# ---------------------------------------------------------------------------

_BASE_PLANNING_TIMES: dict[int, float] = {
    int(EchelonLevel.INDIVIDUAL): 0.5,
    int(EchelonLevel.FIRE_TEAM): 5.0,
    int(EchelonLevel.SQUAD): 60.0,
    int(EchelonLevel.SECTION): 300.0,
    int(EchelonLevel.PLATOON): 900.0,
    int(EchelonLevel.COMPANY): 3600.0,
    int(EchelonLevel.BATTALION): 7200.0,
    int(EchelonLevel.REGIMENT): 14400.0,
    int(EchelonLevel.BRIGADE): 43200.0,
    int(EchelonLevel.DIVISION): 86400.0,
    int(EchelonLevel.CORPS): 172800.0,
    int(EchelonLevel.ARMY): 345600.0,
    int(EchelonLevel.ARMY_GROUP): 432000.0,
    int(EchelonLevel.THEATER): 604800.0,
}

# Misinterpretation types
_MISINTERPRETATION_TYPES = ("position", "timing", "objective", "unit_designation")
_VALID_MISINTERPRETATION_SET = frozenset(_MISINTERPRETATION_TYPES)
_TRACKED_ORDER_STATUSES = frozenset({
    OrderStatus.IN_TRANSIT,
    OrderStatus.RECEIVED,
    OrderStatus.ACKNOWLEDGED,
    OrderStatus.FAILED,
})

_CHECKPOINT_TOP_KEYS = frozenset({
    "delay_sigma",
    "base_misinterpretation",
    "order_sequence",
    "orders",
})

_ORDER_RECORD_FIELDS = frozenset({
    "order_id",
    "issuer_id",
    "recipient_id",
    "order_type",
    "priority",
    "echelon_level",
    "status",
    "issued_time_s",
    "due_time_s",
    "delivered_time_s",
    "acknowledged_time_s",
    "route",
    "link_ids",
    "equipment_ids",
    "hop_count",
    "comms_latency_s",
    "planning_delay_s",
    "total_delay_s",
    "comms_quality",
    "degraded",
    "was_misinterpreted",
    "misinterpretation_type",
    "acknowledged",
    "ack_latency_s",
    "ack_route",
    "ack_hop_count",
    "intercepted",
    "failure_cause",
})


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrderAcknowledgedEvent(Event):
    """Published when a recipient acknowledges receipt of an order over return comms."""

    order_id: str
    issuer_id: str
    recipient_id: str
    ack_latency_s: float
    hop_count: int
    route: list[str]


@dataclass(frozen=True)
class OrderFailedEvent(Event):
    """Published when an order cannot be delivered through the C2 network."""

    order_id: str
    issuer_id: str
    recipient_id: str
    cause: str
    route: list[str]
    hop_count: int


# ---------------------------------------------------------------------------
# Result, Overrides, Config, Tracked Record, Restore Plan
# ---------------------------------------------------------------------------


@dataclass
class PropagationResult:
    """Result of an order propagation attempt."""

    success: bool
    total_delay_s: float
    was_misinterpreted: bool
    misinterpretation_type: str  # "" if none
    comms_quality: float  # 0.0–1.0, quality of the channel/route used
    degraded: bool  # True if sender C2 or comms/ack was degraded
    order_id: str = ""
    issuer_id: str = ""
    recipient_id: str = ""
    route: tuple[str, ...] = ()
    link_ids: tuple[str, ...] = ()
    hop_count: int = 0
    comms_latency_s: float = 0.0
    acknowledged: bool = False
    ack_latency_s: float = 0.0
    intercepted: bool = False
    failure_cause: str = ""


@dataclass(frozen=True, slots=True)
class PropagationOverrides:
    """Per-call C2-friction values that never mutate engine configuration."""

    delay_sigma: float
    base_misinterpretation: float

    def __post_init__(self) -> None:
        if (
            isinstance(self.delay_sigma, bool)
            or not isinstance(self.delay_sigma, (int, float))
            or not np.isfinite(self.delay_sigma)
            or self.delay_sigma < 0.0
        ):
            raise ValueError("delay_sigma must be finite and non-negative")
        if (
            isinstance(self.base_misinterpretation, bool)
            or not isinstance(self.base_misinterpretation, (int, float))
            or not np.isfinite(self.base_misinterpretation)
            or not 0.0 <= self.base_misinterpretation <= 1.0
        ):
            raise ValueError(
                "base_misinterpretation must be finite and within [0, 1]",
            )


class PropagationConfig:
    """Tuning parameters for order propagation."""

    def __init__(
        self,
        delay_sigma: float = 0.4,  # Log-normal σ for delay variation
        base_misinterpretation: float = 0.05,  # 5% base misinterpretation
        frago_delay_mult: float = 0.33,  # FRAGO is 1/3 the delay of OPORD
        warno_delay_mult: float = 0.1,  # WARNO is very fast
        flash_delay_mult: float = 0.25,  # FLASH priority cuts delay to 25%
        immediate_delay_mult: float = 0.5,
        priority_delay_mult: float = 0.75,
    ) -> None:
        self.delay_sigma = float(delay_sigma)
        self.base_misinterpretation = float(base_misinterpretation)
        self.frago_delay_mult = float(frago_delay_mult)
        self.warno_delay_mult = float(warno_delay_mult)
        self.flash_delay_mult = float(flash_delay_mult)
        self.immediate_delay_mult = float(immediate_delay_mult)
        self.priority_delay_mult = float(priority_delay_mult)


@dataclass
class OrderPropagationRecord:
    """Mutable lifecycle record for one topology-routed order."""

    order_id: str
    issuer_id: str
    recipient_id: str
    order_type: OrderType
    priority: OrderPriority
    echelon_level: int
    status: OrderStatus
    issued_time_s: float
    due_time_s: float
    delivered_time_s: float | None
    acknowledged_time_s: float | None
    route: tuple[str, ...]
    link_ids: tuple[str, ...]
    equipment_ids: tuple[str, ...]
    hop_count: int
    comms_latency_s: float
    planning_delay_s: float
    total_delay_s: float
    comms_quality: float
    degraded: bool
    was_misinterpreted: bool
    misinterpretation_type: str
    acknowledged: bool
    ack_latency_s: float
    ack_route: tuple[str, ...]
    ack_hop_count: int
    intercepted: bool
    failure_cause: str

    def to_state(self) -> dict[str, Any]:
        """Serialize record canonically for checkpointing."""
        return {
            "order_id": self.order_id,
            "issuer_id": self.issuer_id,
            "recipient_id": self.recipient_id,
            "order_type": int(self.order_type),
            "priority": int(self.priority),
            "echelon_level": int(self.echelon_level),
            "status": int(self.status),
            "issued_time_s": float(self.issued_time_s),
            "due_time_s": float(self.due_time_s),
            "delivered_time_s": (
                None if self.delivered_time_s is None else float(self.delivered_time_s)
            ),
            "acknowledged_time_s": (
                None if self.acknowledged_time_s is None else float(self.acknowledged_time_s)
            ),
            "route": list(self.route),
            "link_ids": list(self.link_ids),
            "equipment_ids": list(self.equipment_ids),
            "hop_count": int(self.hop_count),
            "comms_latency_s": float(self.comms_latency_s),
            "planning_delay_s": float(self.planning_delay_s),
            "total_delay_s": float(self.total_delay_s),
            "comms_quality": float(self.comms_quality),
            "degraded": bool(self.degraded),
            "was_misinterpreted": bool(self.was_misinterpreted),
            "misinterpretation_type": self.misinterpretation_type,
            "acknowledged": bool(self.acknowledged),
            "ack_latency_s": float(self.ack_latency_s),
            "ack_route": list(self.ack_route),
            "ack_hop_count": int(self.ack_hop_count),
            "intercepted": bool(self.intercepted),
            "failure_cause": self.failure_cause,
        }


@dataclass(frozen=True)
class OrderPropagationRestorePlan:
    """Owner-bound validated restore plan for atomic checkpoint commit."""

    owner_id: int
    delay_sigma: float
    base_misinterpretation: float
    order_sequence: int
    orders: tuple[tuple[str, dict[str, Any]], ...]


# ---------------------------------------------------------------------------
# Strict checkpoint validation helpers
# ---------------------------------------------------------------------------


def _require_trimmed_str(value: object, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _require_strict_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a strict boolean")
    return value


def _require_strict_int(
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


def _require_finite_float(
    value: object,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be finite")
    if min_value is not None and normalized < min_value:
        raise ValueError(f"{field_name} must be >= {min_value:g}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{field_name} must be <= {max_value:g}")
    return normalized


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class OrderPropagationEngine:
    """Propagates orders through the chain of command and loaded comms topology.

    Parameters
    ----------
    comms_engine : CommunicationsEngine
        For checking/using communication channels and loaded link/relay topology.
    command_engine : CommandEngine | None
        For checking command authority and effectiveness.
    event_bus : EventBus
        Publishes propagation, receipt, acknowledgement, and failure events.
    rng : numpy.random.Generator
        Deterministic PRNG (``ModuleId.C2``).
    config : PropagationConfig | None
        Tuning parameters.
    """

    def __init__(
        self,
        comms_engine: CommunicationsEngine,
        command_engine: CommandEngine | None,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: PropagationConfig | None = None,
    ) -> None:
        self._comms = comms_engine
        self._command = command_engine
        self._event_bus = event_bus
        self._rng = rng
        self._config = config or PropagationConfig()
        self._orders: dict[str, OrderPropagationRecord] = {}
        self._order_sequence: int = 0

    def _topology_active(self) -> bool:
        return isinstance(self._comms, CommunicationsEngine) and self._comms.topology_enabled

    def next_order_id(self, prefix: str, issuer_id: str, recipient_id: str) -> str:
        """Allocate a deterministic sequential order identifier."""
        self._order_sequence += 1
        return f"{prefix}_{issuer_id}_to_{recipient_id}_{self._order_sequence:06d}"

    def get_order_record(self, order_id: str) -> OrderPropagationRecord | None:
        """Return one tracked order propagation record by ID."""
        return self._orders.get(order_id)

    def order_records(self) -> tuple[OrderPropagationRecord, ...]:
        """Return all tracked order records in canonical ``order_id`` order."""
        return tuple(self._orders[oid] for oid in sorted(self._orders))

    def in_flight_orders(self) -> tuple[OrderPropagationRecord, ...]:
        """Return currently in-transit orders in canonical ``order_id`` order."""
        return tuple(
            rec
            for _oid, rec in sorted(self._orders.items())
            if rec.status == OrderStatus.IN_TRANSIT
        )

    def _record_failed_topology_order(
        self,
        order: Order,
        *,
        elapsed_s: float,
        timestamp: datetime,
        cause: str,
        route: tuple[str, ...] = (),
        link_ids: tuple[str, ...] = (),
        equipment_ids: tuple[str, ...] = (),
        hop_count: int = 0,
        comms_latency_s: float = 0.0,
        comms_quality: float = 0.0,
        intercepted: bool = False,
        publish_comms_lost: bool = False,
    ) -> PropagationResult:
        if publish_comms_lost:
            self._event_bus.publish(CommsLostEvent(
                timestamp=timestamp,
                source=ModuleId.C2,
                from_unit_id=order.issuer_id,
                to_unit_id=order.recipient_id,
                channel_type=-1,
                cause=cause,
            ))
        self._event_bus.publish(OrderFailedEvent(
            timestamp=timestamp,
            source=ModuleId.C2,
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            cause=cause,
            route=list(route),
            hop_count=hop_count,
        ))
        self._order_sequence = max(self._order_sequence, len(self._orders) + 1)
        self._orders[order.order_id] = OrderPropagationRecord(
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            order_type=order.order_type,
            priority=order.priority,
            echelon_level=int(order.echelon_level),
            status=OrderStatus.FAILED,
            issued_time_s=float(elapsed_s),
            due_time_s=float(elapsed_s),
            delivered_time_s=None,
            acknowledged_time_s=None,
            route=route,
            link_ids=link_ids,
            equipment_ids=equipment_ids,
            hop_count=hop_count,
            comms_latency_s=comms_latency_s,
            planning_delay_s=0.0,
            total_delay_s=0.0,
            comms_quality=comms_quality,
            degraded=True,
            was_misinterpreted=False,
            misinterpretation_type="",
            acknowledged=False,
            ack_latency_s=0.0,
            ack_route=(),
            ack_hop_count=0,
            intercepted=intercepted,
            failure_cause=cause,
        )
        return PropagationResult(
            success=False,
            total_delay_s=0.0,
            was_misinterpreted=False,
            misinterpretation_type="",
            comms_quality=comms_quality,
            degraded=True,
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            route=route,
            link_ids=link_ids,
            hop_count=hop_count,
            comms_latency_s=comms_latency_s,
            acknowledged=False,
            ack_latency_s=0.0,
            intercepted=intercepted,
            failure_cause=cause,
        )

    def propagate_topology_order(
        self,
        order: Order,
        *,
        unit_positions: Mapping[str, Position],
        timestamp: datetime,
        elapsed_s: float = 0.0,
        overrides: PropagationOverrides | None = None,
    ) -> PropagationResult:
        """Propagate an order strictly through the loaded HQ->relay->subordinate topology."""
        if not isinstance(self._comms, CommunicationsEngine) or not self._comms.topology_enabled:
            raise RuntimeError(
                "propagate_topology_order requires a topology-enabled CommunicationsEngine",
            )

        # Command authority check (if CommandEngine active)
        if self._command is not None:
            if not self._command.can_issue_order(order.issuer_id, order.recipient_id):
                logger.warning(
                    "Order %s: %s has no authority over %s",
                    order.order_id,
                    order.issuer_id,
                    order.recipient_id,
                )
                return self._record_failed_topology_order(
                    order,
                    elapsed_s=elapsed_s,
                    timestamp=timestamp,
                    cause="no_authority",
                )

        # Validate live endpoint availability before routing
        if not self._comms.is_unit_registered(order.recipient_id):
            return self._record_failed_topology_order(
                order,
                elapsed_s=elapsed_s,
                timestamp=timestamp,
                cause="unassigned_unit",
                publish_comms_lost=True,
            )
        if (
            self._comms.get_unit_role(order.recipient_id) != "hq"
            and self._comms.get_unit_hq(order.recipient_id) is None
        ):
            return self._record_failed_topology_order(
                order,
                elapsed_s=elapsed_s,
                timestamp=timestamp,
                cause="unassigned_hq",
                publish_comms_lost=True,
            )
        if not self._comms.is_unit_registered(order.issuer_id):
            return self._record_failed_topology_order(
                order,
                elapsed_s=elapsed_s,
                timestamp=timestamp,
                cause="unassigned_hq",
                publish_comms_lost=True,
            )
        if not self._comms.is_unit_operational(order.issuer_id) or order.issuer_id not in unit_positions:
            return self._record_failed_topology_order(
                order,
                elapsed_s=elapsed_s,
                timestamp=timestamp,
                cause="hq_destroyed",
                publish_comms_lost=True,
            )
        if not self._comms.is_unit_operational(order.recipient_id) or order.recipient_id not in unit_positions:
            return self._record_failed_topology_order(
                order,
                elapsed_s=elapsed_s,
                timestamp=timestamp,
                cause="node_destroyed",
                publish_comms_lost=True,
            )

        delivery: CommDeliveryResult = self._comms.send_topology_message(
            order.issuer_id,
            order.recipient_id,
            unit_positions,
            message_size_bits=2000,
            timestamp=timestamp,
            elapsed_s=elapsed_s,
            message_id=order.order_id,
        )
        if not delivery.success:
            return self._record_failed_topology_order(
                order,
                elapsed_s=elapsed_s,
                timestamp=timestamp,
                cause=delivery.failure_cause or "comms_failure",
                route=delivery.route,
                link_ids=delivery.link_ids,
                equipment_ids=delivery.equipment_ids,
                hop_count=delivery.hop_count,
                comms_latency_s=delivery.latency_s,
                comms_quality=delivery.reliability,
                intercepted=delivery.intercepted,
                publish_comms_lost=False,
            )

        # Planning delay + real route quality
        staff_eff = (
            self._command.get_effectiveness(order.recipient_id)
            if self._command is not None
            else 1.0
        )
        planning_delay = self.compute_delay(
            order.echelon_level,
            staff_eff,
            order,
            delay_sigma=(None if overrides is None else overrides.delay_sigma),
        )
        sender_degraded = (
            self._command.get_status(order.issuer_id) != CommandStatus.FULLY_OPERATIONAL
            if self._command is not None
            else False
        )
        comms_quality = max(0.0, min(1.0, delivery.reliability))

        # Misinterpretation check scaled by actual route comms_quality
        misinterpret_prob = self.compute_misinterpretation_probability(
            order,
            staff_eff,
            comms_quality,
            base_misinterpretation=(
                None if overrides is None else overrides.base_misinterpretation
            ),
        )
        was_misinterpreted = bool(self._rng.random() < misinterpret_prob)
        misinterpret_type = ""
        if was_misinterpreted:
            misinterpret_type = str(self._rng.choice(_MISINTERPRETATION_TYPES))
            self._event_bus.publish(OrderMisunderstoodEvent(
                timestamp=timestamp,
                source=ModuleId.C2,
                order_id=order.order_id,
                recipient_id=order.recipient_id,
                misinterpretation_type=misinterpret_type,
            ))

        total_delay = planning_delay + delivery.latency_s

        # Publish OrderIssuedEvent
        self._event_bus.publish(OrderIssuedEvent(
            timestamp=timestamp,
            source=ModuleId.C2,
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            order_type=int(order.order_type),
            echelon_level=int(order.echelon_level),
        ))

        # Return-path acknowledgement (FM 6-0 / ATP 6-02.53)
        acknowledged = False
        ack_latency_s = 0.0
        ack_route: tuple[str, ...] = ()
        ack_hop_count = 0
        intercepted = delivery.intercepted
        if self._comms.require_acknowledgement:
            ack_res = self._comms.send_acknowledgement(
                order.recipient_id,
                order.issuer_id,
                unit_positions,
                timestamp=timestamp,
                elapsed_s=elapsed_s,
                message_id=order.order_id,
            )
            acknowledged = ack_res.success
            ack_latency_s = ack_res.latency_s
            ack_route = ack_res.route
            ack_hop_count = ack_res.hop_count
            if ack_res.intercepted:
                intercepted = True

        degraded = (
            sender_degraded
            or delivery.degraded
            or (self._comms.require_acknowledgement and not acknowledged)
        )

        due_time_s = float(elapsed_s + total_delay)
        if total_delay <= 0.0:
            self._event_bus.publish(OrderReceivedEvent(
                timestamp=timestamp,
                source=ModuleId.C2,
                order_id=order.order_id,
                recipient_id=order.recipient_id,
                delay_s=total_delay,
                degraded=degraded or was_misinterpreted,
            ))
            if acknowledged:
                self._event_bus.publish(OrderAcknowledgedEvent(
                    timestamp=timestamp,
                    source=ModuleId.C2,
                    order_id=order.order_id,
                    issuer_id=order.issuer_id,
                    recipient_id=order.recipient_id,
                    ack_latency_s=ack_latency_s,
                    hop_count=ack_hop_count,
                    route=list(ack_route),
                ))
            status = OrderStatus.ACKNOWLEDGED if acknowledged else OrderStatus.RECEIVED
            delivered_time_s: float | None = float(elapsed_s)
            acknowledged_time_s: float | None = float(elapsed_s + ack_latency_s) if acknowledged else None
        else:
            status = OrderStatus.IN_TRANSIT
            delivered_time_s = None
            acknowledged_time_s = None

        self._order_sequence = max(self._order_sequence, len(self._orders) + 1)
        self._orders[order.order_id] = OrderPropagationRecord(
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            order_type=order.order_type,
            priority=order.priority,
            echelon_level=int(order.echelon_level),
            status=status,
            issued_time_s=float(elapsed_s),
            due_time_s=due_time_s,
            delivered_time_s=delivered_time_s,
            acknowledged_time_s=acknowledged_time_s,
            route=delivery.route,
            link_ids=delivery.link_ids,
            equipment_ids=delivery.equipment_ids,
            hop_count=delivery.hop_count,
            comms_latency_s=delivery.latency_s,
            planning_delay_s=planning_delay,
            total_delay_s=total_delay,
            comms_quality=comms_quality,
            degraded=degraded,
            was_misinterpreted=was_misinterpreted,
            misinterpretation_type=misinterpret_type,
            acknowledged=acknowledged,
            ack_latency_s=ack_latency_s,
            ack_route=ack_route,
            ack_hop_count=ack_hop_count,
            intercepted=intercepted,
            failure_cause="",
        )

        return PropagationResult(
            success=True,
            total_delay_s=total_delay,
            was_misinterpreted=was_misinterpreted,
            misinterpretation_type=misinterpret_type,
            comms_quality=comms_quality,
            degraded=degraded,
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            route=delivery.route,
            link_ids=delivery.link_ids,
            hop_count=delivery.hop_count,
            comms_latency_s=delivery.latency_s,
            acknowledged=acknowledged,
            ack_latency_s=ack_latency_s,
            intercepted=intercepted,
            failure_cause="",
        )

    def advance_in_flight(
        self,
        *,
        elapsed_s: float,
        timestamp: datetime,
        active_unit_ids: Collection[str] | None = None,
    ) -> tuple[OrderPropagationRecord, ...]:
        """Deliver or fail matured ``IN_TRANSIT`` orders at ``elapsed_s``."""
        matured: list[OrderPropagationRecord] = []
        active_set = None if active_unit_ids is None else set(active_unit_ids)
        for order_id in sorted(self._orders):
            rec = self._orders[order_id]
            if rec.status != OrderStatus.IN_TRANSIT:
                continue
            if elapsed_s + 1e-9 < rec.due_time_s:
                continue
            if active_set is not None and rec.recipient_id not in active_set:
                rec.status = OrderStatus.FAILED
                rec.failure_cause = "recipient_destroyed"
                rec.acknowledged = False
                rec.degraded = True
                self._event_bus.publish(OrderFailedEvent(
                    timestamp=timestamp,
                    source=ModuleId.C2,
                    order_id=rec.order_id,
                    issuer_id=rec.issuer_id,
                    recipient_id=rec.recipient_id,
                    cause="recipient_destroyed",
                    route=list(rec.route),
                    hop_count=rec.hop_count,
                ))
                matured.append(rec)
                continue

            rec.delivered_time_s = float(elapsed_s)
            self._event_bus.publish(OrderReceivedEvent(
                timestamp=timestamp,
                source=ModuleId.C2,
                order_id=rec.order_id,
                recipient_id=rec.recipient_id,
                delay_s=rec.total_delay_s,
                degraded=rec.degraded or rec.was_misinterpreted,
            ))
            if rec.acknowledged:
                rec.status = OrderStatus.ACKNOWLEDGED
                rec.acknowledged_time_s = float(elapsed_s)
                self._event_bus.publish(OrderAcknowledgedEvent(
                    timestamp=timestamp,
                    source=ModuleId.C2,
                    order_id=rec.order_id,
                    issuer_id=rec.issuer_id,
                    recipient_id=rec.recipient_id,
                    ack_latency_s=rec.ack_latency_s,
                    hop_count=rec.ack_hop_count,
                    route=list(rec.ack_route),
                ))
            else:
                rec.status = OrderStatus.RECEIVED
            matured.append(rec)
        return tuple(matured)

    def propagate_order(
        self,
        order: Order,
        sender_pos: Position,
        recipient_pos: Position,
        timestamp: datetime,
        *,
        overrides: PropagationOverrides | None = None,
        unit_positions: Mapping[str, Position] | None = None,
        elapsed_s: float = 0.0,
    ) -> PropagationResult:
        """Attempt to propagate an order from issuer to recipient.

        Routes through the loaded C2 topology when ``comms_engine.topology_enabled``
        is active; otherwise retains standalone/disabled channel behavior.
        """
        if self._topology_active():
            positions = (
                dict(unit_positions)
                if unit_positions is not None
                else {
                    order.issuer_id: sender_pos,
                    order.recipient_id: recipient_pos,
                }
            )
            return self.propagate_topology_order(
                order,
                unit_positions=positions,
                timestamp=timestamp,
                elapsed_s=elapsed_s,
                overrides=overrides,
            )

        # Check if sender can issue the order (skip if no command engine)
        if self._command is not None:
            if not self._command.can_issue_order(order.issuer_id, order.recipient_id):
                logger.warning(
                    "Order %s: %s has no authority over %s",
                    order.order_id, order.issuer_id, order.recipient_id,
                )
                return PropagationResult(
                    success=False, total_delay_s=0.0,
                    was_misinterpreted=False, misinterpretation_type="",
                    comms_quality=0.0, degraded=False,
                )

        # Check comms availability
        comms_success, comms_latency = self._comms.send_message(
            order.issuer_id, order.recipient_id,
            sender_pos, recipient_pos,
            message_size_bits=2000,  # Typical short order
            timestamp=timestamp,
        )

        if not comms_success:
            return PropagationResult(
                success=False, total_delay_s=0.0,
                was_misinterpreted=False, misinterpretation_type="",
                comms_quality=0.0, degraded=False,
            )

        # Compute delay
        staff_eff = self._command.get_effectiveness(order.recipient_id) if self._command is not None else 1.0
        delay = self.compute_delay(
            order.echelon_level,
            staff_eff,
            order,
            delay_sigma=(None if overrides is None else overrides.delay_sigma),
        )

        # Check C2 degradation of sender
        sender_degraded = False
        if self._command is not None:
            sender_degraded = (
                self._command.get_status(order.issuer_id) != CommandStatus.FULLY_OPERATIONAL
            )

        # Compute comms quality (best channel reliability proxy)
        channel = self._comms.get_best_channel(
            order.issuer_id, order.recipient_id,
            sender_pos, recipient_pos,
        )
        comms_quality = channel.base_reliability if channel else 0.5

        # Check for misinterpretation
        misinterpret_prob = self.compute_misinterpretation_probability(
            order,
            staff_eff,
            comms_quality,
            base_misinterpretation=(
                None
                if overrides is None
                else overrides.base_misinterpretation
            ),
        )
        was_misinterpreted = bool(self._rng.random() < misinterpret_prob)
        misinterpret_type = ""
        if was_misinterpreted:
            misinterpret_type = str(
                self._rng.choice(_MISINTERPRETATION_TYPES)
            )
            self._event_bus.publish(OrderMisunderstoodEvent(
                timestamp=timestamp, source=ModuleId.C2,
                order_id=order.order_id,
                recipient_id=order.recipient_id,
                misinterpretation_type=misinterpret_type,
            ))

        total_delay = delay + comms_latency

        # Publish events
        self._event_bus.publish(OrderIssuedEvent(
            timestamp=timestamp, source=ModuleId.C2,
            order_id=order.order_id,
            issuer_id=order.issuer_id,
            recipient_id=order.recipient_id,
            order_type=int(order.order_type),
            echelon_level=order.echelon_level,
        ))
        self._event_bus.publish(OrderReceivedEvent(
            timestamp=timestamp, source=ModuleId.C2,
            order_id=order.order_id,
            recipient_id=order.recipient_id,
            delay_s=total_delay,
            degraded=sender_degraded or was_misinterpreted,
        ))

        return PropagationResult(
            success=True,
            total_delay_s=total_delay,
            was_misinterpreted=was_misinterpreted,
            misinterpretation_type=misinterpret_type,
            comms_quality=comms_quality,
            degraded=sender_degraded,
        )

    def compute_delay(
        self,
        echelon_level: int,
        staff_effectiveness: float,
        order: Order | None = None,
        *,
        delay_sigma: float | None = None,
    ) -> float:
        """Compute processing delay for an order at a given echelon.

        delay = base_time(echelon) × type_mult × priority_mult × (2 - staff_eff) × lognormal(0, sigma)
        """
        base = _BASE_PLANNING_TIMES.get(echelon_level, 3600.0)

        type_mult = 1.0
        if order is not None:
            if order.order_type == OrderType.FRAGO:
                type_mult = self._config.frago_delay_mult
            elif order.order_type == OrderType.WARNO:
                type_mult = self._config.warno_delay_mult

        priority_mult = 1.0
        if order is not None:
            if order.priority == OrderPriority.FLASH:
                priority_mult = self._config.flash_delay_mult
            elif order.priority == OrderPriority.IMMEDIATE:
                priority_mult = self._config.immediate_delay_mult
            elif order.priority == OrderPriority.PRIORITY:
                priority_mult = self._config.priority_delay_mult

        staff_mult = 2.0 - max(0.0, min(1.0, staff_effectiveness))
        deterministic = base * type_mult * priority_mult * staff_mult

        if deterministic > 0:
            sigma = self._config.delay_sigma if delay_sigma is None else delay_sigma
            variation = float(self._rng.lognormal(0, sigma))
            return deterministic * variation
        return 0.0

    def compute_misinterpretation_probability(
        self,
        order: Order,
        staff_effectiveness: float,
        comms_quality: float,
        *,
        base_misinterpretation: float | None = None,
    ) -> float:
        """Compute probability that an order is misinterpreted.

        P = max(base * 0.1, base * (1 + (1 - staff_eff)) * (1 + (1 - comms_quality)))
        """
        base = (
            self._config.base_misinterpretation
            if base_misinterpretation is None
            else base_misinterpretation
        )
        staff_factor = 1.0 - max(0.0, min(1.0, staff_effectiveness))
        comms_factor = 1.0 - max(0.0, min(1.0, comms_quality))
        return max(base * 0.1, base * (1.0 + staff_factor) * (1.0 + comms_factor))

    # -- TYPED_ATOMIC State protocol ----------------------------------------

    def get_state(self) -> dict[str, Any]:
        """Serialize complete order propagation state canonically."""
        return {
            "delay_sigma": float(self._config.delay_sigma),
            "base_misinterpretation": float(self._config.base_misinterpretation),
            "order_sequence": int(self._order_sequence),
            "orders": {
                oid: rec.to_state()
                for oid, rec in sorted(self._orders.items())
            },
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_unit_ids: Collection[str] | None = None,
        expected_unit_sides: Mapping[str, str] | None = None,
        expected_link_ids: Collection[str] | None = None,
        expected_elapsed_s: float | None = None,
    ) -> OrderPropagationRestorePlan:
        """Validate checkpoint state atomically without mutating live state."""
        if not isinstance(state, Mapping):
            raise ValueError("OrderPropagation checkpoint state must be a mapping")
        if set(state) != _CHECKPOINT_TOP_KEYS:
            missing = sorted(_CHECKPOINT_TOP_KEYS - set(state))
            extra = sorted(set(state) - _CHECKPOINT_TOP_KEYS)
            raise ValueError(
                f"OrderPropagation checkpoint state has invalid key topology: "
                f"missing={missing!r}, extra={extra!r}",
            )

        delay_sigma = _require_finite_float(state["delay_sigma"], "delay_sigma", min_value=0.0)
        base_misinterpretation = _require_finite_float(
            state["base_misinterpretation"],
            "base_misinterpretation",
            min_value=0.0,
            max_value=1.0,
        )
        order_sequence = _require_strict_int(state["order_sequence"], "order_sequence", min_value=0)
        raw_orders = state["orders"]
        if not isinstance(raw_orders, Mapping):
            raise ValueError("OrderPropagation checkpoint orders must be a mapping")
        if order_sequence < len(raw_orders):
            raise ValueError(
                f"OrderPropagation order_sequence ({order_sequence}) cannot be less than tracked order count ({len(raw_orders)})",
            )

        roster_ids = None if expected_unit_ids is None else set(expected_unit_ids)
        valid_links = None if expected_link_ids is None else set(expected_link_ids)

        staged_orders: list[tuple[str, dict[str, Any]]] = []
        for oid_key, raw_rec in sorted(raw_orders.items()):
            oid = _require_trimmed_str(oid_key, "order key")
            if not isinstance(raw_rec, Mapping) or set(raw_rec) != _ORDER_RECORD_FIELDS:
                raise ValueError(f"OrderPropagation checkpoint order {oid!r} has invalid fields")
            if raw_rec["order_id"] != oid:
                raise ValueError(
                    f"OrderPropagation order key {oid!r} disagrees with order_id {raw_rec['order_id']!r}",
                )
            issuer_id = _require_trimmed_str(raw_rec["issuer_id"], f"order {oid!r} issuer_id")
            recipient_id = _require_trimmed_str(raw_rec["recipient_id"], f"order {oid!r} recipient_id")
            if roster_ids is not None:
                if issuer_id not in roster_ids:
                    raise ValueError(
                        f"OrderPropagation order {oid!r} references unknown issuer {issuer_id!r}",
                    )
                if recipient_id not in roster_ids:
                    raise ValueError(
                        f"OrderPropagation order {oid!r} references unknown recipient {recipient_id!r}",
                    )
            if expected_unit_sides is not None:
                issuer_side = expected_unit_sides.get(issuer_id)
                recipient_side = expected_unit_sides.get(recipient_id)
                if issuer_side is None or recipient_side is None or issuer_side != recipient_side:
                    raise ValueError(
                        f"OrderPropagation order {oid!r} crosses sides ({issuer_id!r} -> {recipient_id!r})",
                    )

            order_type_val = _require_strict_int(raw_rec["order_type"], f"order {oid!r} order_type")
            try:
                order_type = OrderType(order_type_val)
            except ValueError as exc:
                raise ValueError(f"OrderPropagation order {oid!r} has invalid order_type") from exc

            priority_val = _require_strict_int(raw_rec["priority"], f"order {oid!r} priority")
            try:
                priority = OrderPriority(priority_val)
            except ValueError as exc:
                raise ValueError(f"OrderPropagation order {oid!r} has invalid priority") from exc

            echelon_val = _require_strict_int(raw_rec["echelon_level"], f"order {oid!r} echelon_level")
            try:
                EchelonLevel(echelon_val)
            except ValueError as exc:
                raise ValueError(f"OrderPropagation order {oid!r} has invalid echelon_level") from exc

            status_val = _require_strict_int(raw_rec["status"], f"order {oid!r} status")
            try:
                status = OrderStatus(status_val)
            except ValueError as exc:
                raise ValueError(f"OrderPropagation order {oid!r} has invalid status") from exc
            if status not in _TRACKED_ORDER_STATUSES:
                raise ValueError(f"OrderPropagation order {oid!r} has unsupported status {status.name!r}")

            issued_time_s = _require_finite_float(raw_rec["issued_time_s"], f"order {oid!r} issued_time_s", min_value=0.0)
            due_time_s = _require_finite_float(raw_rec["due_time_s"], f"order {oid!r} due_time_s", min_value=0.0)
            if due_time_s + 1e-9 < issued_time_s:
                raise ValueError(f"OrderPropagation order {oid!r} due_time_s precedes issued_time_s")
            if expected_elapsed_s is not None and issued_time_s > expected_elapsed_s + 1e-9:
                raise ValueError(
                    f"OrderPropagation order {oid!r} issued_time_s ({issued_time_s}) exceeds checkpoint elapsed_s ({expected_elapsed_s})",
                )

            delivered_raw = raw_rec["delivered_time_s"]
            delivered_time_s = (
                None
                if delivered_raw is None
                else _require_finite_float(delivered_raw, f"order {oid!r} delivered_time_s", min_value=0.0)
            )
            ack_time_raw = raw_rec["acknowledged_time_s"]
            acknowledged_time_s = (
                None
                if ack_time_raw is None
                else _require_finite_float(ack_time_raw, f"order {oid!r} acknowledged_time_s", min_value=0.0)
            )
            if delivered_time_s is not None:
                if delivered_time_s + 1e-9 < issued_time_s:
                    raise ValueError(f"OrderPropagation order {oid!r} delivered_time_s precedes issued_time_s")
                if expected_elapsed_s is not None and delivered_time_s > expected_elapsed_s + 1e-9:
                    raise ValueError(f"OrderPropagation order {oid!r} delivered_time_s exceeds elapsed_s")
            if acknowledged_time_s is not None and acknowledged_time_s + 1e-9 < issued_time_s:
                raise ValueError(f"OrderPropagation order {oid!r} acknowledged_time_s precedes issued_time_s")

            raw_route = raw_rec["route"]
            if not isinstance(raw_route, (list, tuple)):
                raise ValueError(f"OrderPropagation order {oid!r} route must be a list")
            route = tuple(_require_trimmed_str(n, f"order {oid!r} route[{idx}]") for idx, n in enumerate(raw_route))
            if roster_ids is not None:
                for node in route:
                    if node not in roster_ids:
                        raise ValueError(f"OrderPropagation order {oid!r} route references unknown unit {node!r}")
            if expected_unit_sides is not None and route:
                expected_side = expected_unit_sides[issuer_id]
                for node in route:
                    if expected_unit_sides.get(node) != expected_side:
                        raise ValueError(f"OrderPropagation order {oid!r} route crosses sides at {node!r}")

            raw_links = raw_rec["link_ids"]
            if not isinstance(raw_links, (list, tuple)):
                raise ValueError(f"OrderPropagation order {oid!r} link_ids must be a list")
            link_ids = tuple(_require_trimmed_str(lid, f"order {oid!r} link_ids[{idx}]") for idx, lid in enumerate(raw_links))
            if valid_links is not None:
                for lid in link_ids:
                    if lid not in valid_links:
                        raise ValueError(f"OrderPropagation order {oid!r} references unknown link {lid!r}")

            raw_equips = raw_rec["equipment_ids"]
            if not isinstance(raw_equips, (list, tuple)):
                raise ValueError(f"OrderPropagation order {oid!r} equipment_ids must be a list")
            equipment_ids = tuple(_require_trimmed_str(eid, f"order {oid!r} equipment_ids[{idx}]") for idx, eid in enumerate(raw_equips))

            hop_count = _require_strict_int(raw_rec["hop_count"], f"order {oid!r} hop_count", min_value=0)
            if len(link_ids) != hop_count or len(equipment_ids) != hop_count:
                raise ValueError(f"OrderPropagation order {oid!r} hop_count disagrees with link_ids/equipment_ids")
            if route and len(route) != hop_count + 1:
                raise ValueError(f"OrderPropagation order {oid!r} route length disagrees with hop_count")

            comms_latency_s = _require_finite_float(raw_rec["comms_latency_s"], f"order {oid!r} comms_latency_s", min_value=0.0)
            planning_delay_s = _require_finite_float(raw_rec["planning_delay_s"], f"order {oid!r} planning_delay_s", min_value=0.0)
            total_delay_s = _require_finite_float(raw_rec["total_delay_s"], f"order {oid!r} total_delay_s", min_value=0.0)
            comms_quality = _require_finite_float(raw_rec["comms_quality"], f"order {oid!r} comms_quality", min_value=0.0, max_value=1.0)
            degraded = _require_strict_bool(raw_rec["degraded"], f"order {oid!r} degraded")
            was_misinterpreted = _require_strict_bool(raw_rec["was_misinterpreted"], f"order {oid!r} was_misinterpreted")
            mis_type = raw_rec["misinterpretation_type"]
            if type(mis_type) is not str:
                raise ValueError(f"OrderPropagation order {oid!r} misinterpretation_type must be a string")
            if was_misinterpreted:
                if mis_type not in _VALID_MISINTERPRETATION_SET:
                    raise ValueError(f"OrderPropagation order {oid!r} invalid misinterpretation_type {mis_type!r}")
            elif mis_type != "":
                raise ValueError(f"OrderPropagation order {oid!r} non-misinterpreted order must have empty misinterpretation_type")

            acknowledged = _require_strict_bool(raw_rec["acknowledged"], f"order {oid!r} acknowledged")
            ack_latency_s = _require_finite_float(raw_rec["ack_latency_s"], f"order {oid!r} ack_latency_s", min_value=0.0)
            raw_ack_route = raw_rec["ack_route"]
            if not isinstance(raw_ack_route, (list, tuple)):
                raise ValueError(f"OrderPropagation order {oid!r} ack_route must be a list")
            ack_route = tuple(_require_trimmed_str(n, f"order {oid!r} ack_route[{idx}]") for idx, n in enumerate(raw_ack_route))
            if roster_ids is not None:
                for node in ack_route:
                    if node not in roster_ids:
                        raise ValueError(f"OrderPropagation order {oid!r} ack_route references unknown unit {node!r}")
            ack_hop_count = _require_strict_int(raw_rec["ack_hop_count"], f"order {oid!r} ack_hop_count", min_value=0)
            if ack_route and len(ack_route) != ack_hop_count + 1:
                raise ValueError(f"OrderPropagation order {oid!r} ack_route length disagrees with ack_hop_count")

            intercepted = _require_strict_bool(raw_rec["intercepted"], f"order {oid!r} intercepted")
            failure_cause = raw_rec["failure_cause"]
            if type(failure_cause) is not str:
                raise ValueError(f"OrderPropagation order {oid!r} failure_cause must be a string")

            # Lifecycle consistency invariants
            if status == OrderStatus.FAILED:
                if not failure_cause:
                    raise ValueError(f"OrderPropagation FAILED order {oid!r} requires non-empty failure_cause")
                if delivered_time_s is not None or acknowledged or acknowledged_time_s is not None:
                    raise ValueError(f"OrderPropagation FAILED order {oid!r} cannot be delivered or acknowledged")
            else:
                if failure_cause:
                    raise ValueError(f"OrderPropagation non-FAILED order {oid!r} must have empty failure_cause")
                if status == OrderStatus.IN_TRANSIT:
                    if delivered_time_s is not None or acknowledged_time_s is not None:
                        raise ValueError(f"OrderPropagation IN_TRANSIT order {oid!r} cannot have delivery/ack timestamps")
                elif status == OrderStatus.RECEIVED:
                    if delivered_time_s is None:
                        raise ValueError(f"OrderPropagation RECEIVED order {oid!r} requires delivered_time_s")
                    if acknowledged:
                        raise ValueError(f"OrderPropagation RECEIVED order {oid!r} with acknowledged=True must have status ACKNOWLEDGED")
                elif status == OrderStatus.ACKNOWLEDGED:
                    if delivered_time_s is None or not acknowledged or acknowledged_time_s is None:
                        raise ValueError(f"OrderPropagation ACKNOWLEDGED order {oid!r} requires delivered_time_s, acknowledged=True, and acknowledged_time_s")

            staged_orders.append((
                oid,
                {
                    "order_id": oid,
                    "issuer_id": issuer_id,
                    "recipient_id": recipient_id,
                    "order_type": order_type,
                    "priority": priority,
                    "echelon_level": echelon_val,
                    "status": status,
                    "issued_time_s": issued_time_s,
                    "due_time_s": due_time_s,
                    "delivered_time_s": delivered_time_s,
                    "acknowledged_time_s": acknowledged_time_s,
                    "route": route,
                    "link_ids": link_ids,
                    "equipment_ids": equipment_ids,
                    "hop_count": hop_count,
                    "comms_latency_s": comms_latency_s,
                    "planning_delay_s": planning_delay_s,
                    "total_delay_s": total_delay_s,
                    "comms_quality": comms_quality,
                    "degraded": degraded,
                    "was_misinterpreted": was_misinterpreted,
                    "misinterpretation_type": mis_type,
                    "acknowledged": acknowledged,
                    "ack_latency_s": ack_latency_s,
                    "ack_route": ack_route,
                    "ack_hop_count": ack_hop_count,
                    "intercepted": intercepted,
                    "failure_cause": failure_cause,
                },
            ))

        return OrderPropagationRestorePlan(
            owner_id=id(self),
            delay_sigma=delay_sigma,
            base_misinterpretation=base_misinterpretation,
            order_sequence=order_sequence,
            orders=tuple(staged_orders),
        )

    def commit_state(self, plan: OrderPropagationRestorePlan) -> None:
        """Atomically publish a validated ``OrderPropagationRestorePlan``."""
        if not isinstance(plan, OrderPropagationRestorePlan) or plan.owner_id != id(self):
            raise ValueError(
                "OrderPropagationRestorePlan does not belong to this OrderPropagationEngine",
            )
        new_orders = {
            oid: OrderPropagationRecord(**fields)
            for oid, fields in plan.orders
        }
        self._config.delay_sigma = plan.delay_sigma
        self._config.base_misinterpretation = plan.base_misinterpretation
        self._order_sequence = plan.order_sequence
        self._orders = new_orders

    def set_state(self, state: Mapping[str, Any]) -> None:
        """Validate and atomically restore order propagation state."""
        self.commit_state(self.stage_state(state))
