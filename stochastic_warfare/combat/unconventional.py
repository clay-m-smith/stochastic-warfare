"""Unconventional warfare mechanics -- IEDs, guerrilla concealment, human shields.

Provides models for improvised explosive devices (emplacement, detection,
detonation, EW jamming), guerrilla attack/disengage decision logic, typed
non-morale guerrilla population concealment (:class:`GuerrillaConcealmentManager`),
and human-shield / civilian-proximity constraints for ROE evaluation.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.combat.concealment import (
    ConcealmentRestorePlan,
    ConcealmentState,
    GuerrillaBlendFailedEvent,
    GuerrillaBlendOutcome,
    GuerrillaConcealedEvent,
    GuerrillaConcealmentConfig,
    GuerrillaConcealmentManager,
    GuerrillaConcealmentRecord,
    GuerrillaDiscoveredEvent,
    GuerrillaDispersedEvent,
    GuerrillaReEmergedEvent,
    UnconventionalScenarioConfig,
    is_guerrilla_unit_type,
)
from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import Unit
from stochastic_warfare.terrain.population import PopulationManager

logger = get_logger(__name__)

__all__ = [
    "ConcealmentRestorePlan",
    "ConcealmentState",
    "GuerrillaBlendFailedEvent",
    "GuerrillaBlendOutcome",
    "GuerrillaConcealedEvent",
    "GuerrillaConcealmentConfig",
    "GuerrillaConcealmentManager",
    "GuerrillaConcealmentRecord",
    "GuerrillaConfig",
    "GuerrillaDiscoveredEvent",
    "GuerrillaDispersedEvent",
    "GuerrillaReEmergedEvent",
    "IEDConfig",
    "IEDDetonationEvent",
    "IEDDetonationResult",
    "UnconventionalRestorePlan",
    "UnconventionalScenarioConfig",
    "UnconventionalWarfareEngine",
    "is_guerrilla_unit_type",
]

_IED_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "position",
        "subtype",
        "blast_radius_m",
        "concealment",
        "emplaced_by",
        "active",
    }
)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IEDDetonationEvent(Event):
    """Published when an IED detonates."""

    obstacle_id: str
    target_unit_id: str
    blast_radius_m: float
    position: Position


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class IEDConfig(BaseModel):
    """Tuning parameters for IED mechanics."""

    base_detect_probability: float = 0.15
    engineering_bonus: float = 0.50
    max_safe_speed_mps: float = 5.0
    stress_spike: float = 0.3
    route_denial_radius_m: float = 100.0


class GuerrillaConfig(BaseModel):
    """Tuning parameters for guerrilla warfare mechanics."""

    disengage_threshold: float = 0.3
    blend_probability: float = 0.7
    ambush_terrain_bonus: float = 0.5
    local_superiority_threshold: float = 1.5


# ---------------------------------------------------------------------------
# Result & restore plan data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IEDDetonationResult:
    """Result of an IED detonation."""

    blast_radius_m: float
    position: Position
    stress_spike: float
    route_denial: float


@dataclass(frozen=True, slots=True)
class UnconventionalRestorePlan:
    """Owner-bound validated restore plan for :class:`UnconventionalWarfareEngine`."""

    owner_id: int
    next_id: int
    ieds: tuple[tuple[str, dict[str, Any]], ...]
    concealment_plan: ConcealmentRestorePlan


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class UnconventionalWarfareEngine:
    """IED emplacement/detection/detonation, guerrilla tactics, concealment, human shields.

    Parameters
    ----------
    event_bus : EventBus
        For publishing detonation and concealment lifecycle events.
    rng : numpy.random.Generator
        Deterministic PRNG stream (``ModuleId.COMBAT``).
    config_ied : IEDConfig | None
        IED tuning parameters.
    config_guerrilla : GuerrillaConfig | None
        Guerrilla tuning parameters.
    config_concealment : GuerrillaConcealmentConfig | None
        Typed non-morale guerrilla concealment configuration.
    population_rng : numpy.random.Generator | None
        Deterministic ``ModuleId.POPULATION`` PRNG stream for COIN screening.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config_ied: IEDConfig | None = None,
        config_guerrilla: GuerrillaConfig | None = None,
        config_concealment: GuerrillaConcealmentConfig | None = None,
        *,
        population_rng: np.random.Generator | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        self._cfg_ied = config_ied or IEDConfig()
        self._cfg_guer = config_guerrilla or GuerrillaConfig()
        self._ieds: dict[str, dict[str, Any]] = {}
        self._next_id: int = 0
        self._concealment = GuerrillaConcealmentManager(
            event_bus=event_bus,
            combat_rng=rng,
            population_rng=population_rng,
            config=config_concealment,
        )

    # ------------------------------------------------------------------
    # Concealment owner delegation (Phase 119 / REM-032)
    # ------------------------------------------------------------------

    @property
    def concealment(self) -> GuerrillaConcealmentManager:
        """Authoritative non-morale guerrilla concealment state owner."""
        return self._concealment

    @property
    def concealment_enabled(self) -> bool:
        """Return whether populated-area guerrilla concealment is enabled."""
        return self._concealment.enabled

    def has_concealment_records(self) -> bool:
        """Return whether any unit has recorded concealment lifecycle state."""
        return self._concealment.has_records()

    def unit_concealment_state(self, unit_id: str) -> ConcealmentState:
        """Return the typed concealment state for *unit_id* (ACTIVE by default)."""
        return self._concealment.state_of(unit_id)

    def concealment_record(self, unit_id: str) -> GuerrillaConcealmentRecord | None:
        """Return the immutable concealment record for *unit_id*, or ``None``."""
        return self._concealment.record_for(unit_id)

    def is_unit_concealed(self, unit_id: str) -> bool:
        """Return ``True`` while *unit_id* is blended into a civilian population."""
        return self._concealment.is_concealed(unit_id)

    def is_unit_dispersed(self, unit_id: str) -> bool:
        """Return ``True`` if *unit_id* has entered terminal non-morale dispersal."""
        return self._concealment.is_dispersed(unit_id)

    def is_unit_combat_excluded(self, unit_id: str) -> bool:
        """Return ``True`` while *unit_id* is CONCEALED or terminally DISPERSED."""
        return self._concealment.is_combat_excluded(unit_id)

    def concealed_unit_ids(self) -> frozenset[str]:
        """Return the frozen set of currently CONCEALED unit IDs."""
        return self._concealment.concealed_unit_ids()

    def dispersed_unit_ids(self) -> frozenset[str]:
        """Return the frozen set of terminally DISPERSED unit IDs."""
        return self._concealment.dispersed_unit_ids()

    def combat_excluded_unit_ids(self) -> frozenset[str]:
        """Return the frozen set of CONCEALED and DISPERSED unit IDs."""
        return self._concealment.excluded_unit_ids()

    def is_unit_post_discovery_exposed(self, unit_id: str, elapsed_s: float) -> bool:
        """Return ``True`` while a discovered guerrilla is inside its exposure window."""
        return self._concealment.is_post_discovery_exposed(unit_id, elapsed_s)

    def attempt_guerrilla_blend(
        self,
        unit: Unit,
        *,
        population_manager: PopulationManager | None,
        elapsed_s: float,
        timestamp: datetime,
        base_blend_probability: float | None = None,
    ) -> GuerrillaBlendOutcome:
        """Evaluate and execute populated-area concealment for a disengaging guerrilla."""
        return self._concealment.attempt_blend(
            unit,
            population_manager=population_manager,
            elapsed_s=elapsed_s,
            timestamp=timestamp,
            base_blend_probability=base_blend_probability,
        )

    def update_concealment(
        self,
        *,
        dt_seconds: float,
        elapsed_s: float,
        timestamp: datetime,
        units_by_side: Mapping[str, Sequence[Unit]],
        population_manager: PopulationManager | None,
        cumulative_casualties: Mapping[str, int] | None = None,
    ) -> list[GuerrillaConcealmentRecord]:
        """Advance concealed guerrilla units (screening, re-emergence, dispersal)."""
        return self._concealment.update(
            dt_seconds=dt_seconds,
            elapsed_s=elapsed_s,
            timestamp=timestamp,
            units_by_side=units_by_side,
            population_manager=population_manager,
            cumulative_casualties=cumulative_casualties,
        )

    # ------------------------------------------------------------------
    # IED methods
    # ------------------------------------------------------------------

    def emplace_ied(
        self,
        position: Position,
        subtype: str,
        blast_radius_m: float,
        concealment: float,
        emplaced_by: str,
        timestamp: datetime | None = None,
    ) -> str:
        """Emplace an IED at *position*.

        Parameters
        ----------
        position : Position
            Location in ENU metres.
        subtype : str
            One of ``command_wire``, ``pressure_plate``, ``remote``, ``vbied``, ``hbied``.
        blast_radius_m : float
            Effective blast radius.
        concealment : float
            Concealment factor 0--1 (higher = harder to detect).
        emplaced_by : str
            Unit ID of the emplacing unit.
        timestamp : datetime | None
            Optional event timestamp.

        Returns
        -------
        str
            Unique obstacle ID.
        """
        self._next_id += 1
        obstacle_id = f"ied_{self._next_id}"
        self._ieds[obstacle_id] = {
            "position": position,
            "subtype": subtype,
            "blast_radius_m": blast_radius_m,
            "concealment": concealment,
            "emplaced_by": emplaced_by,
            "active": True,
        }
        logger.info(
            "IED emplaced: %s (%s) at (%0.1f, %0.1f) by %s",
            obstacle_id,
            subtype,
            position.easting,
            position.northing,
            emplaced_by,
        )
        return obstacle_id

    def check_ied_detection(
        self,
        unit_speed_mps: float,
        has_engineering: bool,
        unit_id: str,
    ) -> bool:
        """Roll for IED detection.

        Detection probability::

            P(detect) = base * (1 + eng_bonus if has_eng else 1)
                        * (1 - min(1, speed / max_safe_speed))

        Returns ``True`` if detected (the IED is spotted and avoided).
        """
        cfg = self._cfg_ied
        eng_mult = (1.0 + cfg.engineering_bonus) if has_engineering else 1.0
        speed_factor = 1.0 - min(1.0, unit_speed_mps / cfg.max_safe_speed_mps)
        prob = cfg.base_detect_probability * eng_mult * speed_factor
        detected = self._rng.random() < prob
        if detected:
            logger.debug("Unit %s detected IED (P=%.3f)", unit_id, prob)
        return detected

    def has_ied(self, obstacle_id: str) -> bool:
        """Return whether *obstacle_id* is registered in this engine."""
        return obstacle_id in self._ieds

    def is_ied_active(self, obstacle_id: str) -> bool:
        """Return whether *obstacle_id* exists and has not yet detonated."""
        ied = self._ieds.get(obstacle_id)
        return bool(ied is not None and ied.get("active", False))

    def get_ied(self, obstacle_id: str) -> dict[str, Any] | None:
        """Return a shallow copy of the IED record for *obstacle_id*, or ``None``."""
        ied = self._ieds.get(obstacle_id)
        return dict(ied) if ied is not None else None

    def detonate_ied(
        self,
        obstacle_id: str,
        target_unit_id: str,
        timestamp: datetime | None = None,
    ) -> IEDDetonationResult:
        """Detonate an emplaced active IED.

        Returns
        -------
        IEDDetonationResult
            Contains blast radius, position, stress spike, and route denial.

        Raises
        ------
        KeyError
            If *obstacle_id* is not known.
        ValueError
            If *obstacle_id* is already inactive/detonated.
        """
        ied = self._ieds[obstacle_id]
        if not ied["active"]:
            raise ValueError(f"IED {obstacle_id!r} is already inactive/detonated")
        pos = ied["position"]
        result = IEDDetonationResult(
            blast_radius_m=ied["blast_radius_m"],
            position=pos,
            stress_spike=self._cfg_ied.stress_spike,
            route_denial=self._cfg_ied.route_denial_radius_m,
        )
        ied["active"] = False
        try:
            if timestamp is not None:
                self._event_bus.publish(
                    IEDDetonationEvent(
                        timestamp=timestamp,
                        source=ModuleId.COMBAT,
                        obstacle_id=obstacle_id,
                        target_unit_id=target_unit_id,
                        blast_radius_m=ied["blast_radius_m"],
                        position=pos,
                    )
                )
        except Exception:
            ied["active"] = True
            raise
        logger.info(
            "IED %s detonated on %s (radius=%.1fm)",
            obstacle_id,
            target_unit_id,
            ied["blast_radius_m"],
        )
        return result

    def check_ew_jamming(
        self,
        obstacle_id: str,
        jammer_active: bool,
        jammer_effectiveness: float,
    ) -> bool:
        """Check if EW jamming blocks a remote-detonated IED.

        Command-wire and pressure-plate subtypes cannot be jammed.
        Returns ``True`` if the IED is jammed (detonation blocked).
        """
        ied = self._ieds[obstacle_id]
        subtype = ied["subtype"]
        if subtype in ("command_wire", "pressure_plate", "hbied"):
            return False
        if not jammer_active:
            return False
        jammed = self._rng.random() < jammer_effectiveness
        if jammed:
            logger.debug("IED %s jammed by EW (eff=%.2f)", obstacle_id, jammer_effectiveness)
        return jammed

    # ------------------------------------------------------------------
    # Guerrilla methods
    # ------------------------------------------------------------------

    def evaluate_guerrilla_attack(
        self,
        guerrilla_unit_id: str,
        local_force_ratio: float,
        terrain_advantage: float,
    ) -> bool:
        """Decide whether a guerrilla unit should initiate an attack.

        Attack if::

            local_force_ratio >= threshold * (1.0 - terrain_advantage * bonus)
        """
        cfg = self._cfg_guer
        required = cfg.local_superiority_threshold * (
            1.0 - terrain_advantage * cfg.ambush_terrain_bonus
        )
        should_attack = local_force_ratio >= required
        logger.debug(
            "Guerrilla %s attack eval: ratio=%.2f required=%.2f -> %s",
            guerrilla_unit_id,
            local_force_ratio,
            required,
            should_attack,
        )
        return should_attack

    def evaluate_guerrilla_disengage(
        self,
        guerrilla_unit_id: str,
        casualties_fraction: float,
        in_populated_area: bool,
        *,
        disengage_threshold: float | None = None,
    ) -> tuple[bool, float]:
        """Decide whether a guerrilla unit should disengage.

        Parameters
        ----------
        guerrilla_unit_id : str
            ID of the guerrilla unit.
        casualties_fraction : float
            Fraction of unit lost 0--1.
        in_populated_area : bool
            Whether the unit is in a populated area (can blend in).

        Returns
        -------
        tuple[bool, float]
            ``(should_disengage, blend_probability)``
        """
        cfg = self._cfg_guer
        threshold = (
            cfg.disengage_threshold
            if disengage_threshold is None
            else float(disengage_threshold)
        )
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("guerrilla disengage threshold must be within [0, 1]")
        should_disengage = casualties_fraction > threshold
        blend_prob = cfg.blend_probability if in_populated_area else 0.0
        logger.debug(
            "Guerrilla %s disengage eval: cas=%.2f thr=%.2f -> disengage=%s blend=%.2f",
            guerrilla_unit_id,
            casualties_fraction,
            threshold,
            should_disengage,
            blend_prob,
        )
        return should_disengage, blend_prob

    # ------------------------------------------------------------------
    # Human shields
    # ------------------------------------------------------------------

    def evaluate_human_shield(
        self,
        target_position: Position,
        civilian_density: float,
    ) -> float:
        """Evaluate civilian proximity value for ROE constraint."""
        return min(1.0, max(0.0, civilian_density))

    # ------------------------------------------------------------------
    # State persistence (TYPED_ATOMIC)
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        """Serialize complete unconventional warfare and concealment state."""
        return {
            "schema_version": 1,
            "next_id": self._next_id,
            "ieds": {
                oid: {
                    "position": [
                        float(rec["position"].easting),
                        float(rec["position"].northing),
                        float(rec["position"].altitude),
                    ],
                    "subtype": str(rec["subtype"]),
                    "blast_radius_m": float(rec["blast_radius_m"]),
                    "concealment": float(rec["concealment"]),
                    "emplaced_by": str(rec["emplaced_by"]),
                    "active": bool(rec["active"]),
                }
                for oid, rec in sorted(self._ieds.items())
            },
            "concealment": self._concealment.get_state(),
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_morale_state_names: Mapping[str, str] | None = None,
        expected_elapsed_s: float | None = None,
        population_manager: PopulationManager | None = None,
        allow_legacy_state: bool = False,
    ) -> UnconventionalRestorePlan:
        """Strictly validate checkpoint state without mutating the live owner."""
        if not isinstance(state, Mapping):
            raise ValueError("UnconventionalWarfareEngine checkpoint state must be a mapping")

        keys = set(state)
        is_legacy = allow_legacy_state and keys == {"next_id", "ieds"}
        if not is_legacy:
            if keys != {"schema_version", "next_id", "ieds", "concealment"}:
                raise ValueError(
                    "UnconventionalWarfareEngine checkpoint state has invalid key topology",
                )
            raw_ver = state["schema_version"]
            if type(raw_ver) is not int or raw_ver != 1:
                raise ValueError(
                    f"Unsupported UnconventionalWarfareEngine schema_version {raw_ver!r}",
                )
        elif self.concealment_enabled:
            raise ValueError(
                "Legacy unconventional_engine state cannot restore an enabled "
                "guerrilla concealment runtime",
            )

        raw_next_id = state["next_id"]
        if type(raw_next_id) is not int or raw_next_id < 0:
            raise ValueError("unconventional_engine.next_id must be a non-negative strict integer")

        raw_ieds = state["ieds"]
        if not isinstance(raw_ieds, Mapping):
            raise ValueError("unconventional_engine.ieds must be a mapping")

        staged_ieds: list[tuple[str, dict[str, Any]]] = []
        for oid, raw_ied in sorted(raw_ieds.items()):
            if type(oid) is not str or not oid or oid != oid.strip():
                raise ValueError("unconventional_engine IED key must be a non-empty trimmed string")
            if not isinstance(raw_ied, Mapping) or set(raw_ied) != _IED_RECORD_KEYS:
                raise ValueError(
                    f"unconventional_engine IED {oid!r} has invalid key topology",
                )
            raw_pos = raw_ied["position"]
            if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
                raise ValueError(f"unconventional_engine IED {oid!r} position must have length 3")
            coords: list[float] = []
            for idx, val in enumerate(raw_pos):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    raise ValueError(
                        f"unconventional_engine IED {oid!r} position[{idx}] must be finite",
                    )
                coords.append(float(val))
            subtype = raw_ied["subtype"]
            if type(subtype) is not str or not subtype:
                raise ValueError(f"unconventional_engine IED {oid!r} subtype must be a non-empty string")
            blast_r = raw_ied["blast_radius_m"]
            if isinstance(blast_r, bool) or not isinstance(blast_r, (int, float)) or not math.isfinite(float(blast_r)) or float(blast_r) <= 0.0:
                raise ValueError(
                    f"unconventional_engine IED {oid!r} blast_radius_m must be finite and positive",
                )
            conceal = raw_ied["concealment"]
            if isinstance(conceal, bool) or not isinstance(conceal, (int, float)) or not math.isfinite(float(conceal)) or not (0.0 <= float(conceal) <= 1.0):
                raise ValueError(
                    f"unconventional_engine IED {oid!r} concealment must be within [0, 1]",
                )
            emplaced_by = raw_ied["emplaced_by"]
            if type(emplaced_by) is not str or not emplaced_by:
                raise ValueError(
                    f"unconventional_engine IED {oid!r} emplaced_by must be a non-empty string",
                )
            active = raw_ied["active"]
            if type(active) is not bool:
                raise ValueError(f"unconventional_engine IED {oid!r} active must be a strict boolean")
            staged_ieds.append(
                (
                    oid,
                    {
                        "position": Position(coords[0], coords[1], coords[2]),
                        "subtype": subtype,
                        "blast_radius_m": float(blast_r),
                        "concealment": float(conceal),
                        "emplaced_by": emplaced_by,
                        "active": active,
                    },
                )
            )

        if raw_next_id < len(staged_ieds):
            raise ValueError(
                f"unconventional_engine.next_id ({raw_next_id}) cannot be less than "
                f"stored IED count ({len(staged_ieds)})",
            )

        raw_concealment = (
            {
                "enabled": False,
                "config_fingerprint": self._concealment.config_fingerprint(),
                "records": {},
            }
            if is_legacy
            else state["concealment"]
        )
        concealment_plan = self._concealment.stage_state(
            raw_concealment,
            expected_units=expected_units,
            expected_morale_state_names=expected_morale_state_names,
            expected_elapsed_s=expected_elapsed_s,
            population_manager=population_manager,
        )
        return UnconventionalRestorePlan(
            owner_id=id(self),
            next_id=raw_next_id,
            ieds=tuple(staged_ieds),
            concealment_plan=concealment_plan,
        )

    def commit_state(self, plan: UnconventionalRestorePlan) -> None:
        """Atomically commit a validated :class:`UnconventionalRestorePlan`."""
        if not isinstance(plan, UnconventionalRestorePlan) or plan.owner_id != id(self):
            raise ValueError("UnconventionalRestorePlan belongs to another runtime")
        self._concealment.commit_state(plan.concealment_plan)
        self._next_id = plan.next_id
        self._ieds = {
            oid: dict(rec)
            for oid, rec in plan.ieds
        }

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_morale_state_names: Mapping[str, str] | None = None,
        expected_elapsed_s: float | None = None,
        population_manager: PopulationManager | None = None,
        allow_legacy_state: bool = False,
    ) -> None:
        """Validate and atomically restore state from checkpoint."""
        self.commit_state(
            self.stage_state(
                state,
                expected_units=expected_units,
                expected_morale_state_names=expected_morale_state_names,
                expected_elapsed_s=expected_elapsed_s,
                population_manager=population_manager,
                allow_legacy_state=allow_legacy_state,
            )
        )
