"""Typed publish-subscribe event bus for inter-module communication.

Events are dispatched synchronously in priority order (lower value = higher
priority).  Subscribing to a base ``Event`` type will receive *all* events.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from stochastic_warfare.core.types import ModuleId


@dataclass(frozen=True)
class Event:
    """Base event — all domain events inherit from this."""

    timestamp: datetime
    source: ModuleId


@dataclass(frozen=True)
class ScriptedActionAttemptedEvent(Event):
    """Published when a due scripted scenario action begins execution."""

    schedule_sha256: str
    ordinal: int
    action_id: str
    action_type: str
    due_time_s: float
    attempt_time_s: float
    attempt_number: int


@dataclass(frozen=True)
class ScriptedActionCommittedEvent(Event):
    """Published when a due scripted scenario action commits its full effect."""

    schedule_sha256: str
    ordinal: int
    action_id: str
    action_type: str
    due_time_s: float
    commit_time_s: float
    attempt_number: int
    effect_receipt: dict[str, Any]


@dataclass(frozen=True)
class ScriptedActionFailedEvent(Event):
    """Published when a due scripted scenario action fails and rolls back."""

    schedule_sha256: str
    ordinal: int
    action_id: str
    action_type: str
    due_time_s: float
    attempt_time_s: float
    attempt_number: int
    error_type: str
    error_message: str
    rolled_back: bool


class EventBus:
    """Synchronous typed pub-sub dispatcher."""

    def __init__(self) -> None:
        # event_type → list of (priority, handler)
        self._subscribers: dict[type[Event], list[tuple[int, Callable[[Event], None]]]] = (
            defaultdict(list)
        )

    def subscribe(
        self,
        event_type: type[Event],
        handler: Callable[[Event], None],
        priority: int = 0,
    ) -> None:
        """Register *handler* for *event_type* (and its subclasses).

        Lower *priority* values are dispatched first.  Handlers at the same
        priority are called in registration order (stable sort).
        """
        self._subscribers[event_type].append((priority, handler))
        # Re-sort to maintain ordering; Python sort is stable so equal
        # priorities preserve insertion order.
        self._subscribers[event_type].sort(key=lambda t: t[0])

    def unsubscribe(
        self,
        event_type: type[Event],
        handler: Callable[[Event], None],
    ) -> None:
        """Remove *handler* from *event_type*."""
        subs = self._subscribers.get(event_type, [])
        self._subscribers[event_type] = [
            (p, h) for p, h in subs if h != handler
        ]

    def _matching_handlers(
        self,
        event: Event,
    ) -> Iterator[Callable[[Event], None]]:
        """Yield matching handlers in the canonical dispatch order."""
        for cls in type(event).__mro__:
            for _priority, handler in self._subscribers.get(cls, ()):
                yield handler

    def publish(self, event: Event) -> None:
        """Dispatch *event* to all matching subscribers.

        A subscriber registered for a base type receives events of that type
        *and all subclasses*.  Uses MRO walk for O(depth) dispatch instead of
        O(num_subscribed_types) isinstance checks.
        """
        for handler in self._matching_handlers(event):
            handler(event)

    def publish_collecting(self, event: Event) -> list[Exception]:
        """Dispatch to every subscriber and return raised handler errors.

        This preserves normal MRO, priority, and registration ordering while
        allowing a caller with an already committed state transition to finish
        notifying non-failing observers before it reports subscriber failures.
        """
        errors: list[Exception] = []
        for handler in self._matching_handlers(event):
            try:
                handler(event)
            except Exception as exc:
                errors.append(exc)
        return errors

    def clear(self) -> None:
        """Remove all subscriptions."""
        self._subscribers.clear()
