"""Communications engine — loaded C2 topology, channel reliability, EMCON, jamming, and routing.

Grounded in FM 6-02 (Signal Support to Operations), ATP 6-02.53 (Techniques for
Tactical Radios and Retransmission), JP 6-0 (Joint Communications System),
ITU-R P.526-15 (knife-edge diffraction), and spread-spectrum EW jamming models
(Adamy 2001; Poisel 2011).

Each hop transmission is a deterministic Bernoulli trial on the ``ModuleId.C2``
RNG stream:
``P(success) = base_reliability × env_factor × range_factor × emcon_factor × jam_factor × los_factor × congestion_factor × satcom_factor × em_factor``
"""

from __future__ import annotations

import enum
import heapq
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator

from stochastic_warfare.c2.events import (
    CommsLostEvent,
    CommsRestoredEvent,
    EmconStateChangeEvent,
    MultiHopMessageEvent,
)
from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.runtime_failure import (
    RuntimeFailureHandler,
    RuntimeFailurePolicyBinding,
)
from stochastic_warfare.core.types import ModuleId, Position

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Enums & Events
# ---------------------------------------------------------------------------


class CommType(enum.IntEnum):
    """Communication equipment types."""

    RADIO_VHF = 0
    RADIO_HF = 1
    RADIO_UHF = 2
    WIRE = 3
    MESSENGER = 4
    DATA_LINK = 5
    SATELLITE = 6
    VLF = 7
    ELF = 8


class EmconState(enum.IntEnum):
    """Emission control state."""

    RADIATE = 0   # Normal operations — all emitters active
    MINIMIZE = 1  # Reduce non-essential emissions
    SILENT = 2    # No electromagnetic emissions


@dataclass(frozen=True)
class CommsInterceptedEvent(Event):
    """Published when an RF or courier transmission is intercepted."""

    from_unit_id: str
    to_unit_id: str
    link_id: str
    equipment_id: str
    channel_type: int  # CommType value
    intercept_risk: float


# Map comm_type string from YAML to CommType enum
_COMM_TYPE_MAP: dict[str, CommType] = {
    "RADIO_VHF": CommType.RADIO_VHF,
    "RADIO_HF": CommType.RADIO_HF,
    "RADIO_UHF": CommType.RADIO_UHF,
    "WIRE": CommType.WIRE,
    "MESSENGER": CommType.MESSENGER,
    "DATA_LINK": CommType.DATA_LINK,
    "SATELLITE": CommType.SATELLITE,
    "VLF": CommType.VLF,
    "ELF": CommType.ELF,
}

# Types that are electromagnetic emitters (blocked by EMCON SILENT)
_EMITTING_TYPES: frozenset[CommType] = frozenset({
    CommType.RADIO_VHF,
    CommType.RADIO_HF,
    CommType.RADIO_UHF,
    CommType.DATA_LINK,
    CommType.SATELLITE,
})

# Types partially restricted by EMCON MINIMIZE
_MINIMIZE_RESTRICTED: frozenset[CommType] = frozenset({
    CommType.RADIO_VHF,
    CommType.RADIO_HF,
    CommType.RADIO_UHF,
})

# Phase 52c / ITU-R P.526: comm types exempt from terrain LOS (skywave/satellite/non-RF)
_LOS_EXEMPT_TYPES: frozenset[CommType] = frozenset({
    CommType.RADIO_HF,
    CommType.SATELLITE,
    CommType.VLF,
    CommType.ELF,
    CommType.WIRE,
    CommType.MESSENGER,
})

_NON_RF_TYPES: frozenset[CommType] = frozenset({
    CommType.WIRE,
    CommType.MESSENGER,
})

_VALID_ROLES: frozenset[str] = frozenset({"hq", "relay", "subordinate"})
_VALID_NET_TYPES: frozenset[str] = frozenset({"command", "operations", "fires", "sustainment", "data_link"})
_VALID_COURIER_TYPES: frozenset[str] = frozenset({"MOUNTED_ADC", "GALLOPER", "FOOT_MESSENGER", "DRUM_BUGLE"})
_VALID_SIGNAL_TYPES: frozenset[str] = frozenset({"BANNER", "HORN", "RUNNER", "FIRE_BEACON"})

_CHECKPOINT_TOP_KEYS: frozenset[str] = frozenset({
    "topology_enabled",
    "enable_multi_hop",
    "max_relay_hops",
    "enable_network_degradation",
    "require_acknowledgement",
    "allow_interception",
    "units",
    "links",
    "nets",
    "jamming_zones",
    "network_loads",
    "env_factor",
    "satcom_reliability_factor",
})


# ---------------------------------------------------------------------------
# Strict validation helpers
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
    max_value: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be a strict integer")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}")
    return value


def _require_finite_float(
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
            raise ValueError(f"{field_name} must be > {min_value:g}")
        if not min_exclusive and normalized < min_value:
            raise ValueError(f"{field_name} must be >= {min_value:g}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{field_name} must be <= {max_value:g}")
    return normalized


# ---------------------------------------------------------------------------
# YAML-loaded equipment definition
# ---------------------------------------------------------------------------


class CommEquipmentDefinition(BaseModel):
    """Communication equipment specification loaded from YAML."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    comm_id: str
    comm_type: str  # String key → CommType via _COMM_TYPE_MAP
    display_name: str
    max_range_m: float
    bandwidth_bps: float
    base_latency_s: float
    base_reliability: float  # 0.0–1.0
    intercept_risk: float  # 0.0–1.0
    jam_resistance: float  # 0.0–1.0
    requires_los: bool

    @field_validator("comm_id", "display_name", mode="before")
    @classmethod
    def _valid_strings(cls, value: object, info: ValidationInfo) -> str:
        return _require_trimmed_str(value, info.field_name or "field")

    @field_validator("comm_type", mode="before")
    @classmethod
    def _valid_comm_type(cls, value: object) -> str:
        name = _require_trimmed_str(value, "comm_type")
        if name not in _COMM_TYPE_MAP:
            raise ValueError(
                f"Unknown comm_type {name!r}; expected one of {sorted(_COMM_TYPE_MAP)}",
            )
        return name

    @field_validator("max_range_m", mode="before")
    @classmethod
    def _valid_max_range(cls, value: object) -> float:
        return _require_finite_float(value, "max_range_m", min_value=0.0, min_exclusive=True)

    @field_validator("bandwidth_bps", "base_latency_s", mode="before")
    @classmethod
    def _valid_non_negative(cls, value: object, info: ValidationInfo) -> float:
        return _require_finite_float(value, info.field_name or "field", min_value=0.0)

    @field_validator("base_reliability", "intercept_risk", "jam_resistance", mode="before")
    @classmethod
    def _valid_unit_interval(cls, value: object, info: ValidationInfo) -> float:
        return _require_finite_float(value, info.field_name or "field", min_value=0.0, max_value=1.0)

    @field_validator("requires_los", mode="before")
    @classmethod
    def _valid_requires_los(cls, value: object) -> bool:
        return _require_strict_bool(value, "requires_los")

    @property
    def comm_type_enum(self) -> CommType:
        """Resolve string comm_type to enum."""
        return _COMM_TYPE_MAP[self.comm_type]


class CommEquipmentLoader:
    """Load communication equipment definitions from YAML files."""

    def __init__(self, data_dir: Path | None = None) -> None:
        if data_dir is None:
            data_dir = Path(__file__).resolve().parents[2] / "data" / "comms"
        self._data_dir = data_dir
        self._definitions: dict[str, CommEquipmentDefinition] = {}

    def load_definition(self, path: Path) -> CommEquipmentDefinition:
        """Load a single YAML file."""
        import yaml

        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        defn = CommEquipmentDefinition.model_validate(data)
        self._definitions[defn.comm_id] = defn
        return defn

    def load_all(self) -> None:
        """Load all *.yaml files in the data directory."""
        if not self._data_dir.is_dir():
            return
        seen: set[str] = set()
        for path in sorted(self._data_dir.rglob("*.yaml")):
            defn = self.load_definition(path)
            if defn.comm_id in seen:
                raise ValueError(
                    f"Duplicate comm_id {defn.comm_id!r} in {self._data_dir}",
                )
            seen.add(defn.comm_id)

    @classmethod
    def load_for_era(cls, data_root: Path, era: str = "modern") -> CommEquipmentLoader:
        """Load base ``data/comms/*.yaml`` plus era-specific ``data/eras/{era}/comms/*.yaml``."""
        loader = cls(data_root / "comms")
        loader.load_all()
        if era != "modern":
            era_comms_dir = data_root / "eras" / era / "comms"
            if era_comms_dir.is_dir():
                era_loader = cls(era_comms_dir)
                era_loader.load_all()
                loader._definitions.update(era_loader._definitions)
        return loader

    def has_definition(self, comm_id: str) -> bool:
        """Return whether ``comm_id`` is loaded."""
        return comm_id in self._definitions

    def get_definition(self, comm_id: str) -> CommEquipmentDefinition:
        """Return definition by comm_id."""
        return self._definitions[comm_id]

    def definitions(self) -> dict[str, CommEquipmentDefinition]:
        """Return a shallow copy of all loaded definitions."""
        return dict(self._definitions)

    def available_equipment(self) -> list[str]:
        """Return all loaded comm_ids."""
        return sorted(self._definitions.keys())


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class CommunicationsConfig(BaseModel):
    """Tuning parameters for the communications engine."""

    env_factor_default: float = 1.0  # Environment degradation (1.0 = clear)
    messenger_speed_mps: float = 1.5  # Walking speed for messengers

    # 12a-1: Multi-hop message propagation
    enable_multi_hop: bool = False
    max_relay_hops: int = 5

    # 12a-2: Terrain-based comms LOS
    # Injected via los_engine parameter, no config needed

    # 12a-3: Network degradation model
    enable_network_degradation: bool = False
    congestion_threshold_low: float = 0.5
    congestion_threshold_high: float = 0.9
    congestion_latency_mult: float = 3.0
    bandwidth_decay_rate: float = 0.1  # per-second exponential decay


# ---------------------------------------------------------------------------
# Topology records & restore plan
# ---------------------------------------------------------------------------


@dataclass
class _JammingZone:
    """Active jamming affecting a geographic area."""

    center: Position
    radius_m: float
    band: CommType  # Which comm type is jammed
    strength: float  # 0.0–1.0
    zone_id: str = ""


@dataclass
class _UnitCommsState:
    """Communication state for a single unit."""

    unit_id: str
    equipment_ids: list[str]
    emcon_state: EmconState = EmconState.RADIATE
    side: str = ""
    role: str = "subordinate"
    hq_id: str | None = None
    courier_type: str | None = None
    signal_type: str | None = None
    operational: bool = True


@dataclass
class CommLink:
    """Explicit unit-to-unit communications link backed by catalog equipment."""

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


@dataclass(frozen=True)
class CommNet:
    """Named tactical communications net anchored on an HQ unit."""

    net_id: str
    side: str
    net_type: str
    equipment_id: str
    hq_unit_id: str
    member_unit_ids: tuple[str, ...]
    bidirectional: bool = True


@dataclass(frozen=True)
class CommRouteHop:
    """One resolved physical hop in a communications route."""

    from_unit_id: str
    to_unit_id: str
    link_id: str
    equipment_id: str
    channel_type: int
    reliability: float
    latency_s: float
    jam_factor: float


@dataclass(frozen=True)
class CommDeliveryResult:
    """Outcome of a topology-routed message or acknowledgement delivery."""

    success: bool
    latency_s: float
    reliability: float
    route: tuple[str, ...]
    link_ids: tuple[str, ...]
    equipment_ids: tuple[str, ...]
    hop_count: int
    intercepted: bool
    failure_cause: str
    degraded: bool


@dataclass(frozen=True)
class CommunicationsRestorePlan:
    """Owner-bound validated restore plan for atomic checkpoint commit."""

    owner_id: int
    topology_enabled: bool
    enable_multi_hop: bool
    max_relay_hops: int
    enable_network_degradation: bool
    require_acknowledgement: bool
    allow_interception: bool
    units: tuple[
        tuple[str, str, str, str | None, tuple[str, ...], EmconState, str | None, str | None, bool],
        ...,
    ]
    links: tuple[
        tuple[str, str, str, str, str, bool, bool, float | None, float | None, float | None],
        ...,
    ]
    nets: tuple[CommNet, ...]
    jamming_zones: tuple[tuple[str, Position, float, CommType, float], ...]
    network_loads: tuple[tuple[int, float], ...]
    env_factor: float
    satcom_reliability_factor: float


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class CommunicationsEngine:
    """Manages loaded C2 communications topology, channels, EMCON, and jamming.

    Parameters
    ----------
    event_bus : EventBus
        Publishes ``CommsLostEvent``, ``CommsRestoredEvent``,
        ``EmconStateChangeEvent``, ``CommsInterceptedEvent``, and
        ``MultiHopMessageEvent``.
    rng : numpy.random.Generator
        Deterministic PRNG stream (``ModuleId.C2``).
    equipment_loader : CommEquipmentLoader | None
        Pre-loaded equipment definitions. If ``None``, creates an empty loader.
    config : CommunicationsConfig | None
        Tuning parameters.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        equipment_loader: CommEquipmentLoader | None = None,
        config: CommunicationsConfig | None = None,
        hierarchy: Any | None = None,
        los_engine: Any | None = None,
        courier_engine: Any | None = None,
        visual_signals_engine: Any | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        self._loader = equipment_loader or CommEquipmentLoader()
        self._config = config or CommunicationsConfig()
        self._units: dict[str, _UnitCommsState] = {}
        self._links: dict[str, CommLink] = {}
        self._nets: dict[str, CommNet] = {}
        self._jamming_zones: list[_JammingZone] = []
        self._env_factor: float = self._config.env_factor_default
        self._topology_enabled: bool = False
        self._require_acknowledgement: bool = True
        self._allow_interception: bool = True
        # 12a-1: hierarchy for legacy relay path finding
        self._hierarchy = hierarchy
        # 12a-2: LOS engine for terrain-based comm checks
        self._los_engine = los_engine
        # 12a-3: network load tracking (per CommType band)
        self._network_loads: dict[int, float] = {}
        # Phase 17: SATCOM reliability factor from space constellation health
        self._satcom_reliability_factor: float = 1.0
        # Phase 61: EM environment for HF quality, radio horizon, rain atten
        self._em_environment: Any | None = None
        # Phase 123: era messenger / visual-signal bindings
        self._courier_engine: Any | None = courier_engine
        self._visual_signals_engine: Any | None = visual_signals_engine
        self._runtime_failure_handler: RuntimeFailurePolicyBinding | None = None

    def bind_runtime_failure_handler(
        self,
        handler: RuntimeFailureHandler,
    ) -> None:
        """Bind the production strict/degraded failure-policy owner."""
        binding = RuntimeFailurePolicyBinding(handler)
        existing = (
            self._runtime_failure_handler.resolve()
            if self._runtime_failure_handler is not None
            else None
        )
        if existing is not None and existing != handler:
            raise RuntimeError(
                "CommunicationsEngine already has a different runtime "
                "failure-policy owner",
            )
        self._runtime_failure_handler = binding

    def validate_runtime_failure_handler(
        self,
        handler: RuntimeFailureHandler,
    ) -> None:
        """Reject failure-policy owner drift after runtime construction."""
        bound = (
            self._runtime_failure_handler.resolve()
            if self._runtime_failure_handler is not None
            else None
        )
        if bound != handler:
            raise RuntimeError(
                "CommunicationsEngine runtime failure-policy binding changed",
            )

    # -- Properties & topology queries --------------------------------------

    @property
    def topology_enabled(self) -> bool:
        """Return whether a scenario-loaded C2 communications topology is active."""
        return self._topology_enabled

    @property
    def require_acknowledgement(self) -> bool:
        """Return whether order delivery requests return-path acknowledgement."""
        return self._require_acknowledgement

    @property
    def allow_interception(self) -> bool:
        """Return whether transmission interception checks are active."""
        return self._allow_interception

    @property
    def equipment_loader(self) -> CommEquipmentLoader:
        """Return the active communications equipment catalog loader."""
        return self._loader

    def set_courier_engine(self, courier_engine: Any | None) -> None:
        """Bind era courier engine for ``MESSENGER`` courier links."""
        self._courier_engine = courier_engine

    def set_visual_signals_engine(self, visual_signals_engine: Any | None) -> None:
        """Bind era visual-signal engine for ``MESSENGER`` visual/audible links."""
        self._visual_signals_engine = visual_signals_engine

    def has_side_topology(self, side: str) -> bool:
        """Return True if topology is enabled and at least one unit on ``side`` is assigned."""
        if not self._topology_enabled:
            return False
        return any(state.side == side for state in self._units.values())

    def side_hq_ids(self, side: str) -> tuple[str, ...]:
        """Return canonically sorted registered HQ unit IDs belonging to ``side``."""
        return tuple(
            uid
            for uid, state in sorted(self._units.items())
            if state.side == side and state.role == "hq"
        )

    def get_unit_hq(self, unit_id: str) -> str | None:
        """Return assigned commanding HQ unit ID for ``unit_id``, or ``None``."""
        state = self._units.get(unit_id)
        return None if state is None else state.hq_id

    def get_unit_role(self, unit_id: str) -> str | None:
        """Return assigned communications role for ``unit_id``, or ``None``."""
        state = self._units.get(unit_id)
        return None if state is None else state.role

    def get_unit_side(self, unit_id: str) -> str | None:
        """Return assigned owner side for ``unit_id``, or ``None``."""
        state = self._units.get(unit_id)
        return None if state is None or not state.side else state.side

    def is_unit_registered(self, unit_id: str) -> bool:
        """Return whether ``unit_id`` has registered communications state."""
        return unit_id in self._units

    def is_unit_operational(self, unit_id: str) -> bool:
        """Return whether ``unit_id`` is registered and operational."""
        state = self._units.get(unit_id)
        return state is not None and state.operational

    def get_subordinates(self, hq_id: str) -> tuple[str, ...]:
        """Return canonically sorted direct subordinates assigned to ``hq_id``."""
        return tuple(
            uid
            for uid, state in sorted(self._units.items())
            if state.hq_id == hq_id
        )

    def get_link(self, link_id: str) -> CommLink | None:
        """Return link record by ``link_id``, or ``None``."""
        return self._links.get(link_id)

    def link_ids(self) -> tuple[str, ...]:
        """Return canonically sorted link identifiers."""
        return tuple(sorted(self._links))

    def net_ids(self) -> tuple[str, ...]:
        """Return canonically sorted tactical net identifiers."""
        return tuple(sorted(self._nets))

    # -- Registration & Topology Loading ------------------------------------

    def register_unit(
        self,
        unit_id: str,
        equipment_ids: list[str],
        *,
        side: str = "",
        role: str = "subordinate",
        hq_id: str | None = None,
        emcon_state: EmconState = EmconState.RADIATE,
        courier_type: str | None = None,
        signal_type: str | None = None,
        operational: bool = True,
    ) -> None:
        """Register a unit with its communication equipment and optional topology metadata."""
        if role not in _VALID_ROLES:
            raise ValueError(f"Unknown communications role {role!r}")
        self._units[unit_id] = _UnitCommsState(
            unit_id=unit_id,
            equipment_ids=list(equipment_ids),
            emcon_state=emcon_state,
            side=side,
            role=role,
            hq_id=hq_id,
            courier_type=courier_type,
            signal_type=signal_type,
            operational=bool(operational),
        )

    def configure_topology(
        self,
        *,
        units: Mapping[str, _UnitCommsState] | Iterable[_UnitCommsState],
        links: Iterable[CommLink],
        nets: Iterable[CommNet] = (),
        jamming_zones: Iterable[_JammingZone] = (),
        enable_multi_hop: bool = True,
        max_relay_hops: int = 5,
        enable_network_degradation: bool = False,
        env_factor: float = 1.0,
        require_acknowledgement: bool = True,
        allow_interception: bool = True,
    ) -> None:
        """Atomically install a pre-validated production communications topology."""
        unit_list = list(units.values()) if isinstance(units, Mapping) else list(units)
        link_list = list(links)
        net_list = list(nets)
        zone_list = list(jamming_zones)

        staged_units: dict[str, _UnitCommsState] = {}
        for u in unit_list:
            staged_units[u.unit_id] = _UnitCommsState(
                unit_id=u.unit_id,
                equipment_ids=list(u.equipment_ids),
                emcon_state=u.emcon_state,
                side=u.side,
                role=u.role,
                hq_id=u.hq_id,
                courier_type=u.courier_type,
                signal_type=u.signal_type,
                operational=bool(u.operational),
            )
        staged_links: dict[str, CommLink] = {}
        for link in link_list:
            staged_links[link.link_id] = CommLink(
                link_id=link.link_id,
                side=link.side,
                from_unit_id=link.from_unit_id,
                to_unit_id=link.to_unit_id,
                equipment_id=link.equipment_id,
                bidirectional=bool(link.bidirectional),
                operational=bool(link.operational),
                max_range_m=link.max_range_m,
                latency_s=link.latency_s,
                reliability=link.reliability,
            )
        staged_nets: dict[str, CommNet] = {net.net_id: net for net in net_list}
        staged_zones = [
            _JammingZone(
                center=jz.center,
                radius_m=float(jz.radius_m),
                band=jz.band,
                strength=float(jz.strength),
                zone_id=jz.zone_id,
            )
            for jz in zone_list
        ]

        # Validate complete staged graph through the canonical state validator
        raw_state = {
            "topology_enabled": True,
            "enable_multi_hop": bool(enable_multi_hop),
            "max_relay_hops": int(max_relay_hops),
            "enable_network_degradation": bool(enable_network_degradation),
            "require_acknowledgement": bool(require_acknowledgement),
            "allow_interception": bool(allow_interception),
            "units": {
                uid: {
                    "unit_id": s.unit_id,
                    "side": s.side,
                    "role": s.role,
                    "hq_id": s.hq_id,
                    "equipment_ids": list(s.equipment_ids),
                    "emcon_state": int(s.emcon_state),
                    "courier_type": s.courier_type,
                    "signal_type": s.signal_type,
                    "operational": bool(s.operational),
                }
                for uid, s in sorted(staged_units.items())
            },
            "links": {
                lid: {
                    "link_id": lnk.link_id,
                    "side": lnk.side,
                    "from_unit_id": lnk.from_unit_id,
                    "to_unit_id": lnk.to_unit_id,
                    "equipment_id": lnk.equipment_id,
                    "bidirectional": bool(lnk.bidirectional),
                    "operational": bool(lnk.operational),
                    "max_range_m": lnk.max_range_m,
                    "latency_s": lnk.latency_s,
                    "reliability": lnk.reliability,
                }
                for lid, lnk in sorted(staged_links.items())
            },
            "nets": {
                nid: {
                    "net_id": net.net_id,
                    "side": net.side,
                    "net_type": net.net_type,
                    "equipment_id": net.equipment_id,
                    "hq_unit_id": net.hq_unit_id,
                    "member_unit_ids": list(net.member_unit_ids),
                    "bidirectional": bool(net.bidirectional),
                }
                for nid, net in sorted(staged_nets.items())
            },
            "jamming_zones": [
                {
                    "zone_id": jz.zone_id,
                    "center": [
                        float(jz.center.easting),
                        float(jz.center.northing),
                        float(jz.center.altitude),
                    ],
                    "radius_m": float(jz.radius_m),
                    "band": int(jz.band),
                    "strength": float(jz.strength),
                }
                for jz in staged_zones
            ],
            "network_loads": {},
            "env_factor": float(env_factor),
            "satcom_reliability_factor": float(self._satcom_reliability_factor),
        }
        plan = self.stage_state(raw_state)
        self.commit_state(plan)

    # -- Dynamic link / node operational state ------------------------------

    def set_link_operational(
        self,
        link_id: str,
        operational: bool,
        *,
        timestamp: datetime,
        cause: str = "link_destroyed",
    ) -> None:
        """Enable or disable a declared communications link, publishing events."""
        link = self._links.get(link_id)
        if link is None:
            raise KeyError(f"Unknown communications link {link_id!r}")
        new_op = bool(operational)
        if link.operational == new_op:
            return
        link.operational = new_op
        ts = timestamp
        channel_type = -1
        if self._loader.has_definition(link.equipment_id):
            channel_type = int(self._loader.get_definition(link.equipment_id).comm_type_enum)
        if not new_op:
            self._event_bus.publish(CommsLostEvent(
                timestamp=ts,
                source=ModuleId.C2,
                from_unit_id=link.from_unit_id,
                to_unit_id=link.to_unit_id,
                channel_type=channel_type,
                cause=cause,
            ))
        else:
            self._event_bus.publish(CommsRestoredEvent(
                timestamp=ts,
                source=ModuleId.C2,
                from_unit_id=link.from_unit_id,
                to_unit_id=link.to_unit_id,
                channel_type=channel_type,
            ))

    def destroy_link(
        self,
        link_id: str,
        *,
        timestamp: datetime,
    ) -> None:
        """Mark a declared communications link destroyed (non-operational)."""
        self.set_link_operational(link_id, False, timestamp=timestamp, cause="link_destroyed")

    def set_unit_operational(
        self,
        unit_id: str,
        operational: bool,
        *,
        timestamp: datetime,
        cause: str = "node_destroyed",
    ) -> None:
        """Update a unit's comms node operational status and publish link events."""
        state = self._units.get(unit_id)
        if state is None:
            raise KeyError(f"Unknown communications unit {unit_id!r}")
        new_op = bool(operational)
        if state.operational == new_op:
            return
        state.operational = new_op
        ts = timestamp
        for _link_id, link in sorted(self._links.items()):
            if not link.operational:
                continue
            if link.from_unit_id != unit_id and link.to_unit_id != unit_id:
                continue
            channel_type = (
                int(self._loader.get_definition(link.equipment_id).comm_type_enum)
                if self._loader.has_definition(link.equipment_id)
                else -1
            )
            if not new_op:
                self._event_bus.publish(CommsLostEvent(
                    timestamp=ts,
                    source=ModuleId.C2,
                    from_unit_id=link.from_unit_id,
                    to_unit_id=link.to_unit_id,
                    channel_type=channel_type,
                    cause=cause,
                ))
            else:
                other_id = link.to_unit_id if link.from_unit_id == unit_id else link.from_unit_id
                other = self._units.get(other_id)
                if other is not None and other.operational:
                    self._event_bus.publish(CommsRestoredEvent(
                        timestamp=ts,
                        source=ModuleId.C2,
                        from_unit_id=link.from_unit_id,
                        to_unit_id=link.to_unit_id,
                        channel_type=channel_type,
                    ))

    def sync_unit_statuses(
        self,
        units: Iterable[Any],
        *,
        timestamp: datetime,
    ) -> None:
        """Synchronize topology node availability with live unit ACTIVE status."""
        if not self._topology_enabled:
            return
        unit_map = {
            u.entity_id: u
            for u in units
            if getattr(u, "entity_id", None) in self._units
        }
        for uid in sorted(unit_map):
            unit = unit_map[uid]
            status_name = unit.status.name if hasattr(unit.status, "name") else str(unit.status)
            if status_name != "ACTIVE" and self._units[uid].operational:
                self.set_unit_operational(
                    uid,
                    False,
                    timestamp=timestamp,
                    cause="node_destroyed",
                )

    # -- EMCON --------------------------------------------------------------

    def set_emcon(
        self,
        unit_id: str,
        state: EmconState,
        timestamp: datetime | None = None,
    ) -> None:
        """Set emission control state for a unit."""
        s = self._units[unit_id]
        old = s.emcon_state
        if old == state:
            return
        s.emcon_state = state
        ts = timestamp or datetime.now(tz=timezone.utc)
        self._event_bus.publish(EmconStateChangeEvent(
            timestamp=ts, source=ModuleId.C2,
            unit_id=unit_id, old_state=int(old), new_state=int(state),
        ))

    def get_emcon(self, unit_id: str) -> EmconState:
        """Return current EMCON state."""
        return self._units[unit_id].emcon_state

    # -- Environment --------------------------------------------------------

    def set_environment_factor(self, factor: float) -> None:
        """Set global environment degradation factor (0.0–1.0)."""
        self._env_factor = max(0.0, min(1.0, float(factor)))

    def set_satcom_reliability(self, factor: float) -> None:
        """Set SATCOM reliability factor from space constellation health [0.0-1.0]."""
        self._satcom_reliability_factor = max(0.0, min(1.0, float(factor)))

    def set_em_environment(self, em_env: Any) -> None:
        """Set EM environment for HF quality, radio horizon, rain attenuation."""
        self._em_environment = em_env

    # -- Jamming ------------------------------------------------------------

    def apply_jamming(
        self,
        center: Position,
        radius_m: float,
        band: CommType,
        strength: float,
        *,
        zone_id: str = "",
    ) -> None:
        """Add a jamming zone affecting a specific comm band."""
        self._jamming_zones.append(_JammingZone(
            center=center,
            radius_m=float(radius_m),
            band=band,
            strength=float(strength),
            zone_id=zone_id,
        ))

    def clear_jamming(self) -> None:
        """Remove all active jamming zones."""
        self._jamming_zones.clear()

    # -- Channel queries ----------------------------------------------------

    def _get_equipment(self, unit_id: str) -> list[CommEquipmentDefinition]:
        """Return all equipment definitions for a unit."""
        s = self._units[unit_id]
        result = []
        for eid in s.equipment_ids:
            try:
                result.append(self._loader.get_definition(eid))
            except KeyError:
                if self._topology_enabled:
                    raise
        return result

    def _compute_range(self, from_pos: Position, to_pos: Position) -> float:
        """Euclidean distance between two ENU positions in meters."""
        dx = to_pos.easting - from_pos.easting
        dy = to_pos.northing - from_pos.northing
        dz = to_pos.altitude - from_pos.altitude
        return math.sqrt(dx * dx + dy * dy + dz * dz)

    def _range_factor(self, distance: float, max_range: float) -> float:
        """Reliability degradation due to range (linear falloff in final 20%)."""
        if distance > max_range:
            return 0.0
        threshold = max_range * 0.8
        if distance <= threshold:
            return 1.0
        return 1.0 - (distance - threshold) / (max_range - threshold)

    def _emcon_factor(self, equip: CommEquipmentDefinition, emcon: EmconState) -> float:
        """EMCON effect on this equipment type."""
        ct = equip.comm_type_enum
        if emcon == EmconState.SILENT and ct in _EMITTING_TYPES:
            return 0.0  # Cannot transmit
        if emcon == EmconState.MINIMIZE and ct in _MINIMIZE_RESTRICTED:
            return 0.5  # Reduced reliability
        return 1.0

    def _jam_factor(self, equip: CommEquipmentDefinition, pos: Position) -> float:
        """Jamming effect on this equipment at ``pos``."""
        ct = equip.comm_type_enum
        if ct in _NON_RF_TYPES:
            return 1.0
        worst = 1.0
        for jz in self._jamming_zones:
            if jz.band != ct:
                continue
            dist = self._compute_range(pos, jz.center)
            if dist <= jz.radius_m:
                # Jamming effectiveness: full inside zone, mitigated by processing gain
                jam_effect = jz.strength * (1.0 - equip.jam_resistance)
                factor = 1.0 - jam_effect
                worst = min(worst, factor)
        return max(0.0, min(1.0, worst))

    def _link_jam_factor(
        self,
        equip: CommEquipmentDefinition,
        from_pos: Position,
        to_pos: Position,
    ) -> float:
        """Jamming factor across both transmitter and receiver positions."""
        return min(
            self._jam_factor(equip, from_pos),
            self._jam_factor(equip, to_pos),
        )

    def _los_factor(
        self,
        equip: CommEquipmentDefinition,
        from_pos: Position,
        to_pos: Position,
    ) -> float:
        """Phase 52c / ITU-R P.526: terrain LOS factor with grazing diffraction loss.

        Returns 1.0 for clear LOS or exempt comm types, 0.25 (~6 dB
        single-obstruction knife-edge diffraction loss) when terrain blocks LOS.
        """
        if self._los_engine is None:
            return 1.0
        try:
            if equip.comm_type_enum in _LOS_EXEMPT_TYPES:
                return 1.0
        except (KeyError, AttributeError):
            pass
        if not equip.requires_los:
            return 1.0
        result = self._los_engine.check_los(from_pos, to_pos)
        if result.visible:
            return 1.0
        return 0.25

    def _congestion_factor(self, equip: CommEquipmentDefinition) -> tuple[float, float]:
        """12a-3: network congestion effect — (reliability_mult, latency_mult).

        Returns (1.0, 1.0) when disabled or load is below threshold.
        """
        if not self._config.enable_network_degradation:
            return 1.0, 1.0
        band = int(equip.comm_type_enum)
        load = self._network_loads.get(band, 0.0)
        cfg = self._config
        if load < cfg.congestion_threshold_low:
            return 1.0, 1.0
        if load > cfg.congestion_threshold_high:
            return 0.0, cfg.congestion_latency_mult  # message loss
        frac = (load - cfg.congestion_threshold_low) / (
            cfg.congestion_threshold_high - cfg.congestion_threshold_low
        )
        reliability_mult = 1.0 - frac
        latency_mult = 1.0 + frac * (cfg.congestion_latency_mult - 1.0)
        return reliability_mult, latency_mult

    def add_network_load(self, band: CommType, load: float) -> None:
        """Add load to a comm band (for network degradation model)."""
        key = int(band)
        self._network_loads[key] = self._network_loads.get(key, 0.0) + float(load)

    def get_network_load(self, band: CommType) -> float:
        """Return current network load for a band."""
        return self._network_loads.get(int(band), 0.0)

    def _find_relay_path(
        self,
        from_id: str,
        to_id: str,
        unit_positions: dict[str, Position],
    ) -> list[str] | None:
        """12a-1: find relay path through hierarchy (LCA algorithm)."""
        if self._hierarchy is None:
            return None

        from_chain: list[str] = []
        node = from_id
        while node:
            from_chain.append(node)
            parent = self._hierarchy.get_parent(node)
            if parent is None:
                break
            node = parent

        to_chain: list[str] = []
        node = to_id
        while node:
            to_chain.append(node)
            parent = self._hierarchy.get_parent(node)
            if parent is None:
                break
            node = parent

        to_set = set(to_chain)
        lca = None
        lca_idx_from = -1
        for i, uid in enumerate(from_chain):
            if uid in to_set:
                lca = uid
                lca_idx_from = i
                break

        if lca is None:
            return None

        lca_idx_to = to_chain.index(lca)
        path = from_chain[: lca_idx_from + 1]
        path += list(reversed(to_chain[:lca_idx_to]))

        if len(path) - 1 > self._config.max_relay_hops:
            return None

        for uid in path:
            if uid not in unit_positions and uid not in self._units:
                return None

        return path

    def _channel_reliability(
        self,
        equip: CommEquipmentDefinition,
        from_pos: Position,
        to_pos: Position,
        sender_emcon: EmconState,
        *,
        max_range_override: float | None = None,
        reliability_override: float | None = None,
    ) -> float:
        """Compute overall reliability for a channel."""
        distance = self._compute_range(from_pos, to_pos)
        effective_max_range = (
            max_range_override if max_range_override is not None else equip.max_range_m
        )
        r = reliability_override if reliability_override is not None else equip.base_reliability
        r *= self._env_factor
        r *= self._range_factor(distance, effective_max_range)
        r *= self._emcon_factor(equip, sender_emcon)
        r *= self._link_jam_factor(equip, from_pos, to_pos)
        r *= self._los_factor(equip, from_pos, to_pos)
        cong_rel, _cong_lat = self._congestion_factor(equip)
        r *= cong_rel
        # Phase 17: SATCOM reliability degradation from constellation health
        if equip.comm_type_enum == CommType.SATELLITE:
            r *= self._satcom_reliability_factor

        # Phase 61c: EM propagation effects on comms reliability
        if self._em_environment is not None:
            try:
                ct = equip.comm_type_enum
                if ct == CommType.RADIO_HF:
                    r *= self._em_environment.hf_propagation_quality()
                elif ct in (CommType.RADIO_VHF, CommType.RADIO_UHF, CommType.DATA_LINK):
                    _ant_h = max(2.0, from_pos.altitude)
                    _radio_hz = self._em_environment.radar_horizon(_ant_h)
                    _rx_h = max(2.0, to_pos.altitude)
                    _radio_hz += self._em_environment.radar_horizon(_rx_h)
                    if distance > _radio_hz:
                        r *= 0.1  # beyond radio horizon
            except Exception as exc:
                binding = getattr(
                    self,
                    "_runtime_failure_handler",
                    None,
                )
                handler = (
                    binding.resolve()
                    if binding is not None
                    else None
                )
                if handler is None or not handler(
                    "c2.communications",
                    "apply_em_propagation",
                    exc,
                ):
                    raise

        return max(0.0, min(1.0, r))

    def _channel_latency(
        self,
        equip: CommEquipmentDefinition,
        from_pos: Position,
        to_pos: Position,
        message_size_bits: int,
        *,
        latency_override: float | None = None,
    ) -> float:
        """Compute total latency for a message over this channel."""
        ct = equip.comm_type_enum
        if ct == CommType.MESSENGER:
            if latency_override is not None:
                return latency_override
            distance = self._compute_range(from_pos, to_pos)
            return distance / self._config.messenger_speed_mps
        transmission_time = message_size_bits / equip.bandwidth_bps if equip.bandwidth_bps > 0 else 0.0
        base_lat = latency_override if latency_override is not None else equip.base_latency_s
        base_latency = base_lat + transmission_time
        _cong_rel, cong_lat = self._congestion_factor(equip)
        return base_latency * cong_lat

    # -- Topology-aware link evaluation & routing ---------------------------

    def _link_supports_direction(
        self,
        link: CommLink,
        from_id: str,
        to_id: str,
    ) -> bool:
        if link.from_unit_id == from_id and link.to_unit_id == to_id:
            return True
        return link.bidirectional and link.from_unit_id == to_id and link.to_unit_id == from_id

    def _evaluate_link_hop(
        self,
        link: CommLink,
        from_id: str,
        to_id: str,
        from_pos: Position,
        to_pos: Position,
        message_size_bits: int,
    ) -> tuple[float, float, float, str]:
        """Evaluate one directed hop over ``link``.

        Returns ``(reliability, latency_s, jam_factor, failure_cause)``.
        """
        if not link.operational:
            return 0.0, 0.0, 1.0, "link_down"
        sender = self._units.get(from_id)
        receiver = self._units.get(to_id)
        if sender is None or receiver is None:
            return 0.0, 0.0, 1.0, "no_channel"
        if not sender.operational or not receiver.operational:
            return 0.0, 0.0, 1.0, "node_destroyed"

        equip = self._loader.get_definition(link.equipment_id)
        distance = self._compute_range(from_pos, to_pos)
        effective_max_range = (
            link.max_range_m if link.max_range_m is not None else equip.max_range_m
        )

        # Era courier / visual-signal binding checks for MESSENGER equipment
        if equip.comm_type_enum == CommType.MESSENGER:
            if sender.courier_type is not None:
                if self._courier_engine is None:
                    raise RuntimeError(
                        f"Unit {from_id!r} declares courier_type={sender.courier_type!r} "
                        "without a bound CourierEngine",
                    )
                from stochastic_warfare.c2.courier import CourierType

                ctype = CourierType[sender.courier_type]
                travel_s = self._courier_engine.compute_travel_time(distance, ctype)
                if not math.isfinite(travel_s) or distance > effective_max_range:
                    return 0.0, 0.0, 1.0, "out_of_range"
                if self._courier_engine.available_couriers(from_id) <= 0:
                    return 0.0, 0.0, 1.0, "no_courier"
                base_rel = link.reliability if link.reliability is not None else equip.base_reliability
                rel = max(0.0, min(1.0, base_rel * self._env_factor * self._range_factor(distance, effective_max_range)))
                lat = link.latency_s if link.latency_s is not None else travel_s
                return rel, lat, 1.0, ("" if rel > 0.0 else "out_of_range")

            if sender.signal_type is not None:
                if self._visual_signals_engine is None:
                    raise RuntimeError(
                        f"Unit {from_id!r} declares signal_type={sender.signal_type!r} "
                        "without a bound VisualSignalEngine",
                    )
                from stochastic_warfare.c2.visual_signals import SignalType

                stype = SignalType[sender.signal_type]
                if not self._visual_signals_engine.check_range(stype, distance) or distance > effective_max_range:
                    return 0.0, 0.0, 1.0, "out_of_range"
                has_los = True
                if self._visual_signals_engine._requires_los(stype) and self._los_engine is not None:
                    has_los = bool(self._los_engine.check_los(from_pos, to_pos).visible)
                if self._visual_signals_engine._requires_los(stype) and not has_los:
                    return 0.0, 0.0, 1.0, "no_los"
                sig_rel = self._visual_signals_engine._config.signal_reliability.get(int(stype), equip.base_reliability)
                if link.reliability is not None:
                    sig_rel = min(sig_rel, link.reliability)
                rel = max(0.0, min(1.0, sig_rel * self._env_factor))
                if stype == SignalType.RUNNER:
                    speed = self._visual_signals_engine._config.runner_speed_mps
                    if speed <= 0.0:
                        return 0.0, 0.0, 1.0, "no_channel"
                    lat = link.latency_s if link.latency_s is not None else (distance / speed)
                else:
                    lat = link.latency_s if link.latency_s is not None else equip.base_latency_s
                return rel, lat, 1.0, ("" if rel > 0.0 else "signal_failed")

        emcon_f = self._emcon_factor(equip, sender.emcon_state)
        if emcon_f <= 0.0:
            return 0.0, 0.0, 1.0, "emcon_silent"
        range_f = self._range_factor(distance, effective_max_range)
        if range_f <= 0.0:
            return 0.0, 0.0, 1.0, "out_of_range"
        jam_f = self._link_jam_factor(equip, from_pos, to_pos)
        if jam_f <= 0.0:
            return 0.0, 0.0, 0.0, "jammed"
        cong_rel, _ = self._congestion_factor(equip)
        if cong_rel <= 0.0:
            return 0.0, 0.0, jam_f, "congestion"

        rel = self._channel_reliability(
            equip,
            from_pos,
            to_pos,
            sender.emcon_state,
            max_range_override=link.max_range_m,
            reliability_override=link.reliability,
        )
        if rel <= 0.0:
            return 0.0, 0.0, jam_f, "no_channel"
        lat = self._channel_latency(
            equip,
            from_pos,
            to_pos,
            message_size_bits,
            latency_override=link.latency_s,
        )
        return rel, lat, jam_f, ""

    def find_best_route(
        self,
        from_id: str,
        to_id: str,
        unit_positions: Mapping[str, Position],
        *,
        message_size_bits: int = 2000,
    ) -> tuple[tuple[CommRouteHop, ...], float, float] | None:
        """Find the highest-reliability operational route from ``from_id`` to ``to_id``.

        Uses deterministic Dijkstra over ``-log(reliability)`` with lexical
        tie-breaking by ``(hop_count, route_unit_ids, link_ids)``.
        Returns ``(hops, total_reliability, total_latency_s)`` or ``None``.
        """
        if from_id == to_id:
            return None
        sender = self._units.get(from_id)
        receiver = self._units.get(to_id)
        if sender is None or receiver is None:
            return None
        if not sender.operational or not receiver.operational:
            return None
        if sender.side and receiver.side and sender.side != receiver.side:
            return None
        if from_id not in unit_positions or to_id not in unit_positions:
            return None

        max_hops = self._config.max_relay_hops if self._config.enable_multi_hop else 1
        side = sender.side

        # Build canonical adjacency list of operational links
        outgoing: dict[str, list[tuple[str, CommLink]]] = {}
        for _link_id, link in sorted(self._links.items()):
            if not link.operational:
                continue
            if side and link.side != side:
                continue
            outgoing.setdefault(link.from_unit_id, []).append((link.to_unit_id, link))
            if link.bidirectional:
                outgoing.setdefault(link.to_unit_id, []).append((link.from_unit_id, link))

        # Heap entries: (cost, hop_count, route_units, link_ids, current_node, hops, rel, lat)
        heap: list[
            tuple[
                float,
                int,
                tuple[str, ...],
                tuple[str, ...],
                str,
                tuple[CommRouteHop, ...],
                float,
                float,
            ]
        ] = [(0.0, 0, (from_id,), (), from_id, (), 1.0, 0.0)]
        best_cost_at_node_hop: dict[tuple[str, int], float] = {(from_id, 0): 0.0}

        while heap:
            cost, hop_count, route_units, route_links, current, hops, prod_rel, sum_lat = (
                heapq.heappop(heap)
            )
            if current == to_id:
                return hops, prod_rel, sum_lat
            if hop_count >= max_hops:
                continue
            if cost > best_cost_at_node_hop.get((current, hop_count), float("inf")) + 1e-12:
                continue

            current_pos = unit_positions.get(current)
            if current_pos is None:
                continue

            for neighbor, link in outgoing.get(current, ()):
                if neighbor in route_units:
                    continue
                neighbor_state = self._units.get(neighbor)
                if neighbor_state is None or not neighbor_state.operational:
                    continue
                if neighbor != to_id and neighbor_state.role not in ("relay", "hq"):
                    continue
                neighbor_pos = unit_positions.get(neighbor)
                if neighbor_pos is None:
                    continue

                hop_rel, hop_lat, hop_jam, cause = self._evaluate_link_hop(
                    link,
                    current,
                    neighbor,
                    current_pos,
                    neighbor_pos,
                    message_size_bits,
                )
                if cause or hop_rel <= 0.0:
                    continue

                equip = self._loader.get_definition(link.equipment_id)
                step_cost = -math.log(max(hop_rel, 1e-12))
                new_cost = cost + step_cost
                new_hop_count = hop_count + 1
                state_key = (neighbor, new_hop_count)
                if new_cost >= best_cost_at_node_hop.get(state_key, float("inf")) - 1e-12:
                    continue
                best_cost_at_node_hop[state_key] = new_cost

                hop_obj = CommRouteHop(
                    from_unit_id=current,
                    to_unit_id=neighbor,
                    link_id=link.link_id,
                    equipment_id=link.equipment_id,
                    channel_type=int(equip.comm_type_enum),
                    reliability=hop_rel,
                    latency_s=hop_lat,
                    jam_factor=hop_jam,
                )
                heapq.heappush(
                    heap,
                    (
                        new_cost,
                        new_hop_count,
                        route_units + (neighbor,),
                        route_links + (link.link_id,),
                        neighbor,
                        hops + (hop_obj,),
                        prod_rel * hop_rel,
                        sum_lat + hop_lat,
                    ),
                )

        return None

    def _diagnose_no_route_cause(
        self,
        from_id: str,
        to_id: str,
        unit_positions: Mapping[str, Position],
        *,
        message_size_bits: int = 2000,
    ) -> tuple[str, int]:
        """Return ``(failure_cause, channel_type)`` when no operational route exists."""
        sender = self._units.get(from_id)
        receiver = self._units.get(to_id)
        if sender is None or receiver is None:
            return "no_equipment", -1
        if not sender.operational or from_id not in unit_positions:
            return "node_destroyed", -1
        if not receiver.operational or to_id not in unit_positions:
            return "node_destroyed", -1

        direct_links = [
            link
            for _lid, link in sorted(self._links.items())
            if self._link_supports_direction(link, from_id, to_id)
        ]
        if direct_links:
            from_pos = unit_positions[from_id]
            to_pos = unit_positions[to_id]
            for link in direct_links:
                channel_type = (
                    int(self._loader.get_definition(link.equipment_id).comm_type_enum)
                    if self._loader.has_definition(link.equipment_id)
                    else -1
                )
                _r, _l, _j, cause = self._evaluate_link_hop(
                    link,
                    from_id,
                    to_id,
                    from_pos,
                    to_pos,
                    message_size_bits,
                )
                if cause:
                    return cause, channel_type

        # Check if a reverse-only (unidirectional) link exists between endpoints
        reverse_links = [
            link
            for _lid, link in sorted(self._links.items())
            if self._link_supports_direction(link, to_id, from_id)
        ]
        if reverse_links and not direct_links:
            link = reverse_links[0]
            channel_type = (
                int(self._loader.get_definition(link.equipment_id).comm_type_enum)
                if self._loader.has_definition(link.equipment_id)
                else -1
            )
            return "unidirectional", channel_type

        # Check if any non-operational link or destroyed relay existed on the side
        side_links = [
            link
            for _lid, link in sorted(self._links.items())
            if not sender.side or link.side == sender.side
        ]
        if any(
            not link.operational
            and (
                from_id in (link.from_unit_id, link.to_unit_id)
                or to_id in (link.from_unit_id, link.to_unit_id)
            )
            for link in side_links
        ):
            return "link_down", -1
        if any(
            not u.operational and u.role in ("relay", "hq") and u.side == sender.side
            for u in self._units.values()
        ):
            return "node_destroyed", -1
        if sender.emcon_state == EmconState.SILENT:
            return "emcon_silent", -1
        return "no_route", -1

    def send_topology_message(
        self,
        from_id: str,
        to_id: str,
        unit_positions: Mapping[str, Position],
        *,
        message_size_bits: int = 2000,
        timestamp: datetime,
        elapsed_s: float = 0.0,
        message_id: str = "",
        cause_prefix: str = "",
    ) -> CommDeliveryResult:
        """Route and transmit a message strictly through the loaded topology."""
        resolved = self.find_best_route(
            from_id,
            to_id,
            unit_positions,
            message_size_bits=message_size_bits,
        )
        if resolved is None:
            raw_cause, channel_type = self._diagnose_no_route_cause(
                from_id,
                to_id,
                unit_positions,
                message_size_bits=message_size_bits,
            )
            cause = f"{cause_prefix}{raw_cause}"
            self._event_bus.publish(CommsLostEvent(
                timestamp=timestamp,
                source=ModuleId.C2,
                from_unit_id=from_id,
                to_unit_id=to_id,
                channel_type=channel_type,
                cause=cause,
            ))
            return CommDeliveryResult(
                success=False,
                latency_s=0.0,
                reliability=0.0,
                route=(),
                link_ids=(),
                equipment_ids=(),
                hop_count=0,
                intercepted=False,
                failure_cause=cause,
                degraded=True,
            )

        hops, route_reliability, _est_latency = resolved
        route_nodes: list[str] = [from_id]
        link_ids: list[str] = []
        equipment_ids: list[str] = []
        total_latency = 0.0
        intercepted_any = False
        degraded_any = False

        for hop_index, hop in enumerate(hops):
            route_nodes.append(hop.to_unit_id)
            link_ids.append(hop.link_id)
            equipment_ids.append(hop.equipment_id)

            equip = self._loader.get_definition(hop.equipment_id)
            sender = self._units[hop.from_unit_id]
            from_pos = unit_positions[hop.from_unit_id]
            to_pos = unit_positions[hop.to_unit_id]

            if self._config.enable_network_degradation and equip.comm_type_enum not in _NON_RF_TYPES:
                load_delta = min(0.25, message_size_bits / max(equip.bandwidth_bps, 100.0))
                self.add_network_load(equip.comm_type_enum, load_delta)

            if hop.jam_factor < 1.0 or sender.emcon_state == EmconState.MINIMIZE or hop.reliability < equip.base_reliability - 1e-9:
                degraded_any = True

            # Route MESSENGER links through era CourierEngine or VisualSignalEngine if configured
            if equip.comm_type_enum == CommType.MESSENGER and sender.courier_type is not None:
                if self._courier_engine is None:
                    raise RuntimeError(
                        f"Unit {hop.from_unit_id!r} declares courier_type={sender.courier_type!r} "
                        "without a bound CourierEngine",
                    )
                from stochastic_warfare.c2.courier import CourierType

                ctype = CourierType[sender.courier_type]
                cid = f"{message_id or 'msg'}_hop{hop_index}"
                dist_km = self._compute_range(from_pos, to_pos) / 1000.0
                enemy_km = dist_km * equip.intercept_risk if self._allow_interception else 0.0
                courier_msg = self._courier_engine.dispatch_courier(
                    cid,
                    ctype,
                    (from_pos.easting, from_pos.northing),
                    (to_pos.easting, to_pos.northing),
                    enemy_km=enemy_km,
                    sim_time_s=elapsed_s,
                    hq_id=hop.from_unit_id,
                )
                if courier_msg is None:
                    cause = f"{cause_prefix}no_courier"
                    self._event_bus.publish(CommsLostEvent(
                        timestamp=timestamp,
                        source=ModuleId.C2,
                        from_unit_id=hop.from_unit_id,
                        to_unit_id=hop.to_unit_id,
                        channel_type=hop.channel_type,
                        cause=cause,
                    ))
                    if len(hops) > 1:
                        self._event_bus.publish(MultiHopMessageEvent(
                            timestamp=timestamp,
                            source=ModuleId.C2,
                            from_unit_id=from_id,
                            to_unit_id=to_id,
                            hop_count=hop_index + 1,
                            total_latency_s=total_latency,
                            success=False,
                        ))
                    return CommDeliveryResult(
                        success=False,
                        latency_s=total_latency,
                        reliability=route_reliability,
                        route=tuple(route_nodes),
                        link_ids=tuple(link_ids),
                        equipment_ids=tuple(equipment_ids),
                        hop_count=hop_index + 1,
                        intercepted=intercepted_any,
                        failure_cause=cause,
                        degraded=True,
                    )
                hop_latency = max(0.0, courier_msg.arrival_time_s - courier_msg.depart_time_s)
                total_latency += hop_latency
                if self._allow_interception and courier_msg.intercepted:
                    intercepted_any = True
                    self._event_bus.publish(CommsInterceptedEvent(
                        timestamp=timestamp,
                        source=ModuleId.C2,
                        from_unit_id=hop.from_unit_id,
                        to_unit_id=hop.to_unit_id,
                        link_id=hop.link_id,
                        equipment_id=hop.equipment_id,
                        channel_type=hop.channel_type,
                        intercept_risk=equip.intercept_risk,
                    ))
                    cause = f"{cause_prefix}courier_intercepted"
                    self._event_bus.publish(CommsLostEvent(
                        timestamp=timestamp,
                        source=ModuleId.C2,
                        from_unit_id=hop.from_unit_id,
                        to_unit_id=hop.to_unit_id,
                        channel_type=hop.channel_type,
                        cause=cause,
                    ))
                    if len(hops) > 1:
                        self._event_bus.publish(MultiHopMessageEvent(
                            timestamp=timestamp,
                            source=ModuleId.C2,
                            from_unit_id=from_id,
                            to_unit_id=to_id,
                            hop_count=hop_index + 1,
                            total_latency_s=total_latency,
                            success=False,
                        ))
                    return CommDeliveryResult(
                        success=False,
                        latency_s=total_latency,
                        reliability=route_reliability,
                        route=tuple(route_nodes),
                        link_ids=tuple(link_ids),
                        equipment_ids=tuple(equipment_ids),
                        hop_count=hop_index + 1,
                        intercepted=True,
                        failure_cause=cause,
                        degraded=True,
                    )
                continue

            if equip.comm_type_enum == CommType.MESSENGER and sender.signal_type is not None:
                if self._visual_signals_engine is None:
                    raise RuntimeError(
                        f"Unit {hop.from_unit_id!r} declares signal_type={sender.signal_type!r} "
                        "without a bound VisualSignalEngine",
                    )
                from stochastic_warfare.c2.visual_signals import SignalType

                stype = SignalType[sender.signal_type]
                has_los = True
                if self._visual_signals_engine._requires_los(stype) and self._los_engine is not None:
                    has_los = bool(self._los_engine.check_los(from_pos, to_pos).visible)
                sig_msg = self._visual_signals_engine.send_signal(
                    stype,
                    (from_pos.easting, from_pos.northing),
                    (to_pos.easting, to_pos.northing),
                    has_los=has_los,
                    sim_time_s=elapsed_s,
                )
                if sig_msg is None:
                    cause = f"{cause_prefix}signal_failed"
                    self._event_bus.publish(CommsLostEvent(
                        timestamp=timestamp,
                        source=ModuleId.C2,
                        from_unit_id=hop.from_unit_id,
                        to_unit_id=hop.to_unit_id,
                        channel_type=hop.channel_type,
                        cause=cause,
                    ))
                    if len(hops) > 1:
                        self._event_bus.publish(MultiHopMessageEvent(
                            timestamp=timestamp,
                            source=ModuleId.C2,
                            from_unit_id=from_id,
                            to_unit_id=to_id,
                            hop_count=hop_index + 1,
                            total_latency_s=total_latency,
                            success=False,
                        ))
                    return CommDeliveryResult(
                        success=False,
                        latency_s=total_latency,
                        reliability=route_reliability,
                        route=tuple(route_nodes),
                        link_ids=tuple(link_ids),
                        equipment_ids=tuple(equipment_ids),
                        hop_count=hop_index + 1,
                        intercepted=intercepted_any,
                        failure_cause=cause,
                        degraded=True,
                    )
                hop_latency = (
                    max(0.0, sig_msg.received_time_s - sig_msg.sent_time_s)
                    if sig_msg.received_time_s is not None
                    else hop.latency_s
                )
                total_latency += hop_latency
                continue

            # Standard RF / wire / data-link / SATCOM / VLF / ELF hop trial
            total_latency += hop.latency_s
            hop_success = bool(self._rng.random() < hop.reliability)

            # RF/EM interception check (emitted wave may be intercepted by SIGINT)
            if (
                self._allow_interception
                and equip.intercept_risk > 0.0
                and sender.emcon_state != EmconState.SILENT
            ):
                emcon_int_mult = 0.5 if sender.emcon_state == EmconState.MINIMIZE else 1.0
                q_intercept = max(0.0, min(1.0, equip.intercept_risk * emcon_int_mult))
                if bool(self._rng.random() < q_intercept):
                    intercepted_any = True
                    self._event_bus.publish(CommsInterceptedEvent(
                        timestamp=timestamp,
                        source=ModuleId.C2,
                        from_unit_id=hop.from_unit_id,
                        to_unit_id=hop.to_unit_id,
                        link_id=hop.link_id,
                        equipment_id=hop.equipment_id,
                        channel_type=hop.channel_type,
                        intercept_risk=q_intercept,
                    ))

            if not hop_success:
                raw_fail = "jammed" if hop.jam_factor < 1.0 else "reliability_failure"
                cause = f"{cause_prefix}{raw_fail}"
                self._event_bus.publish(CommsLostEvent(
                    timestamp=timestamp,
                    source=ModuleId.C2,
                    from_unit_id=hop.from_unit_id,
                    to_unit_id=hop.to_unit_id,
                    channel_type=hop.channel_type,
                    cause=cause,
                ))
                if len(hops) > 1:
                    self._event_bus.publish(MultiHopMessageEvent(
                        timestamp=timestamp,
                        source=ModuleId.C2,
                        from_unit_id=from_id,
                        to_unit_id=to_id,
                        hop_count=hop_index + 1,
                        total_latency_s=total_latency,
                        success=False,
                    ))
                return CommDeliveryResult(
                    success=False,
                    latency_s=total_latency,
                    reliability=route_reliability,
                    route=tuple(route_nodes),
                    link_ids=tuple(link_ids),
                    equipment_ids=tuple(equipment_ids),
                    hop_count=hop_index + 1,
                    intercepted=intercepted_any,
                    failure_cause=cause,
                    degraded=True,
                )

        if len(hops) > 1:
            self._event_bus.publish(MultiHopMessageEvent(
                timestamp=timestamp,
                source=ModuleId.C2,
                from_unit_id=from_id,
                to_unit_id=to_id,
                hop_count=len(hops),
                total_latency_s=total_latency,
                success=True,
            ))

        return CommDeliveryResult(
            success=True,
            latency_s=total_latency,
            reliability=route_reliability,
            route=tuple(route_nodes),
            link_ids=tuple(link_ids),
            equipment_ids=tuple(equipment_ids),
            hop_count=len(hops),
            intercepted=intercepted_any,
            failure_cause="",
            degraded=degraded_any,
        )

    def send_acknowledgement(
        self,
        from_id: str,
        to_id: str,
        unit_positions: Mapping[str, Position],
        *,
        timestamp: datetime,
        elapsed_s: float = 0.0,
        message_id: str = "",
    ) -> CommDeliveryResult:
        """Send a compact return-path acknowledgement (256 bits) via loaded topology."""
        return self.send_topology_message(
            from_id,
            to_id,
            unit_positions,
            message_size_bits=256,
            timestamp=timestamp,
            elapsed_s=elapsed_s,
            message_id=f"ack_{message_id}" if message_id else "ack",
            cause_prefix="ack_",
        )

    # -- Legacy & direct point-to-point channel API -------------------------

    def can_communicate(
        self,
        from_id: str,
        to_id: str,
        from_pos: Position,
        to_pos: Position,
    ) -> bool:
        """Check if any communication channel exists between two units."""
        if self._topology_enabled:
            return (
                self.find_best_route(
                    from_id,
                    to_id,
                    {from_id: from_pos, to_id: to_pos},
                )
                is not None
            )
        return self.get_best_channel(from_id, to_id, from_pos, to_pos) is not None

    def get_best_channel(
        self,
        from_id: str,
        to_id: str,
        from_pos: Position,
        to_pos: Position,
    ) -> CommEquipmentDefinition | None:
        """Return the highest-reliability channel between two units."""
        if self._topology_enabled:
            resolved = self.find_best_route(
                from_id,
                to_id,
                {from_id: from_pos, to_id: to_pos},
            )
            if resolved is None:
                return None
            hops, _rel, _lat = resolved
            return self._loader.get_definition(hops[0].equipment_id)

        sender = self._units.get(from_id)
        if sender is None or to_id not in self._units:
            return None
        sender_emcon = sender.emcon_state
        sender_equip = self._get_equipment(from_id)
        receiver_equip = self._get_equipment(to_id)

        if not sender_equip or not receiver_equip:
            return None

        receiver_types = {e.comm_type_enum for e in receiver_equip}

        best: CommEquipmentDefinition | None = None
        best_reliability = -1.0

        for equip in sender_equip:
            if equip.comm_type_enum not in receiver_types:
                continue
            rel = self._channel_reliability(equip, from_pos, to_pos, sender_emcon)
            if rel > 0 and rel > best_reliability:
                best = equip
                best_reliability = rel

        return best

    def send_message(
        self,
        from_id: str,
        to_id: str,
        from_pos: Position,
        to_pos: Position,
        message_size_bits: int = 1000,
        timestamp: datetime | None = None,
    ) -> tuple[bool, float]:
        """Attempt to send a message. Returns (success, latency_s)."""
        ts = timestamp or datetime.now(tz=timezone.utc)
        if self._topology_enabled:
            res = self.send_topology_message(
                from_id,
                to_id,
                {from_id: from_pos, to_id: to_pos},
                message_size_bits=message_size_bits,
                timestamp=ts,
            )
            return res.success, res.latency_s

        channel = self.get_best_channel(from_id, to_id, from_pos, to_pos)

        if channel is None:
            self._event_bus.publish(CommsLostEvent(
                timestamp=ts, source=ModuleId.C2,
                from_unit_id=from_id, to_unit_id=to_id,
                channel_type=-1, cause="no_channel",
            ))
            return False, 0.0

        sender_emcon = self._units[from_id].emcon_state
        reliability = self._channel_reliability(
            channel, from_pos, to_pos, sender_emcon,
        )
        latency = self._channel_latency(channel, from_pos, to_pos, message_size_bits)

        success = bool(self._rng.random() < reliability)

        if not success:
            self._event_bus.publish(CommsLostEvent(
                timestamp=ts, source=ModuleId.C2,
                from_unit_id=from_id, to_unit_id=to_id,
                channel_type=int(channel.comm_type_enum),
                cause="reliability_failure",
            ))

        return success, latency

    def send_message_multi_hop(
        self,
        from_id: str,
        to_id: str,
        unit_positions: dict[str, Position],
        message_size_bits: int = 1000,
        timestamp: datetime | None = None,
    ) -> tuple[bool, float, int]:
        """12a-1: Send message via relay path. Returns (success, latency, hops)."""
        ts = timestamp or datetime.now(tz=timezone.utc)

        if self._topology_enabled:
            res = self.send_topology_message(
                from_id,
                to_id,
                unit_positions,
                message_size_bits=message_size_bits,
                timestamp=ts,
            )
            return res.success, res.latency_s, res.hop_count

        if not self._config.enable_multi_hop or self._hierarchy is None:
            from_pos = unit_positions.get(from_id)
            to_pos = unit_positions.get(to_id)
            if from_pos is None or to_pos is None:
                return False, 0.0, 0
            success, latency = self.send_message(
                from_id, to_id, from_pos, to_pos, message_size_bits, ts,
            )
            return success, latency, 1 if success else 0

        path = self._find_relay_path(from_id, to_id, unit_positions)
        if path is None or len(path) < 2:
            from_pos = unit_positions.get(from_id)
            to_pos = unit_positions.get(to_id)
            if from_pos is None or to_pos is None:
                return False, 0.0, 0
            success, latency = self.send_message(
                from_id, to_id, from_pos, to_pos, message_size_bits, ts,
            )
            return success, latency, 1 if success else 0

        total_latency = 0.0
        hop_count = 0
        for i in range(len(path) - 1):
            hop_from = path[i]
            hop_to = path[i + 1]
            from_pos = unit_positions.get(hop_from)
            to_pos = unit_positions.get(hop_to)
            if from_pos is None or to_pos is None:
                self._event_bus.publish(MultiHopMessageEvent(
                    timestamp=ts, source=ModuleId.C2,
                    from_unit_id=from_id, to_unit_id=to_id,
                    hop_count=hop_count, total_latency_s=total_latency,
                    success=False,
                ))
                return False, total_latency, hop_count

            success, latency = self.send_message(
                hop_from, hop_to, from_pos, to_pos, message_size_bits, ts,
            )
            total_latency += latency
            hop_count += 1

            if not success:
                self._event_bus.publish(MultiHopMessageEvent(
                    timestamp=ts, source=ModuleId.C2,
                    from_unit_id=from_id, to_unit_id=to_id,
                    hop_count=hop_count, total_latency_s=total_latency,
                    success=False,
                ))
                return False, total_latency, hop_count

        self._event_bus.publish(MultiHopMessageEvent(
            timestamp=ts, source=ModuleId.C2,
            from_unit_id=from_id, to_unit_id=to_id,
            hop_count=hop_count, total_latency_s=total_latency,
            success=True,
        ))
        return True, total_latency, hop_count

    # -- C2 effectiveness ---------------------------------------------------

    def compute_c2_effectiveness(
        self,
        unit_id: str,
        unit_positions: Mapping[str, Position],
        min_effectiveness: float = 0.3,
    ) -> float:
        """Compute C2 effectiveness for a unit based on comms connectivity.

        When a loaded communications topology is active (``topology_enabled``),
        effectiveness reflects exact operational HQ→relay→subordinate route
        reliability in ``[0.0, 1.0]`` with **no** artificial floor or ``1.0``
        fallback when disconnected or destroyed.
        """
        if self._topology_enabled:
            unit_state = self._units.get(unit_id)
            if unit_state is None or not unit_state.operational:
                return 0.0
            if not unit_positions or unit_id not in unit_positions:
                return 0.0

            if unit_state.hq_id is not None:
                resolved = self.find_best_route(
                    unit_state.hq_id,
                    unit_id,
                    unit_positions,
                )
                return 0.0 if resolved is None else resolved[1]

            if unit_state.role != "hq":
                return 0.0

            # Top-level HQ: mean connectivity to assigned subordinates
            subordinates = self.get_subordinates(unit_id)
            if not subordinates:
                return 1.0 if unit_state.equipment_ids else 0.0
            reliabilities = [
                (
                    resolved[1]
                    if (resolved := self.find_best_route(unit_id, sub_id, unit_positions)) is not None
                    else 0.0
                )
                for sub_id in subordinates
            ]
            return sum(reliabilities) / len(reliabilities)

        # Disabled / legacy standalone mode
        if unit_id not in self._units or not unit_positions:
            return 1.0
        from_pos = unit_positions.get(unit_id)
        if from_pos is None:
            return 1.0

        sender_emcon = self._units[unit_id].emcon_state
        reliabilities_legacy: list[float] = []
        for other_id in sorted(unit_positions):
            if other_id == unit_id:
                continue
            if other_id not in self._units:
                continue
            other_pos = unit_positions[other_id]
            channel = self.get_best_channel(unit_id, other_id, from_pos, other_pos)
            if channel is not None:
                rel = self._channel_reliability(
                    channel, from_pos, other_pos, sender_emcon,
                )
                reliabilities_legacy.append(rel)

        if not reliabilities_legacy:
            return min_effectiveness
        return max(min_effectiveness, sum(reliabilities_legacy) / len(reliabilities_legacy))

    # -- Update -------------------------------------------------------------

    def update(self, dt_seconds: float) -> None:
        """Advance time — decay network loads deterministically."""
        if self._config.enable_network_degradation and self._network_loads:
            decay = math.exp(-self._config.bandwidth_decay_rate * dt_seconds)
            for band in sorted(self._network_loads):
                self._network_loads[band] *= decay
                if self._network_loads[band] < 0.001:
                    del self._network_loads[band]

    # -- TYPED_ATOMIC State protocol ----------------------------------------

    def get_state(self) -> dict[str, Any]:
        """Serialize complete mutable communications state canonically."""
        return {
            "topology_enabled": bool(self._topology_enabled),
            "enable_multi_hop": bool(self._config.enable_multi_hop),
            "max_relay_hops": int(self._config.max_relay_hops),
            "enable_network_degradation": bool(self._config.enable_network_degradation),
            "require_acknowledgement": bool(self._require_acknowledgement),
            "allow_interception": bool(self._allow_interception),
            "units": {
                uid: {
                    "unit_id": s.unit_id,
                    "side": s.side,
                    "role": s.role,
                    "hq_id": s.hq_id,
                    "equipment_ids": list(s.equipment_ids),
                    "emcon_state": int(s.emcon_state),
                    "courier_type": s.courier_type,
                    "signal_type": s.signal_type,
                    "operational": bool(s.operational),
                }
                for uid, s in sorted(self._units.items())
            },
            "links": {
                lid: {
                    "link_id": lnk.link_id,
                    "side": lnk.side,
                    "from_unit_id": lnk.from_unit_id,
                    "to_unit_id": lnk.to_unit_id,
                    "equipment_id": lnk.equipment_id,
                    "bidirectional": bool(lnk.bidirectional),
                    "operational": bool(lnk.operational),
                    "max_range_m": lnk.max_range_m,
                    "latency_s": lnk.latency_s,
                    "reliability": lnk.reliability,
                }
                for lid, lnk in sorted(self._links.items())
            },
            "nets": {
                nid: {
                    "net_id": net.net_id,
                    "side": net.side,
                    "net_type": net.net_type,
                    "equipment_id": net.equipment_id,
                    "hq_unit_id": net.hq_unit_id,
                    "member_unit_ids": list(net.member_unit_ids),
                    "bidirectional": bool(net.bidirectional),
                }
                for nid, net in sorted(self._nets.items())
            },
            "jamming_zones": [
                {
                    "zone_id": jz.zone_id,
                    "center": [
                        float(jz.center.easting),
                        float(jz.center.northing),
                        float(jz.center.altitude),
                    ],
                    "radius_m": float(jz.radius_m),
                    "band": int(jz.band),
                    "strength": float(jz.strength),
                }
                for jz in self._jamming_zones
            ],
            "network_loads": {
                str(int(band)): float(load)
                for band, load in sorted(self._network_loads.items())
            },
            "env_factor": float(self._env_factor),
            "satcom_reliability_factor": float(self._satcom_reliability_factor),
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_unit_sides: Mapping[str, str] | None = None,
        era_config: Any | None = None,
    ) -> CommunicationsRestorePlan:
        """Validate complete checkpoint state without mutating live comms state."""
        if not isinstance(state, Mapping):
            raise ValueError("Communications checkpoint state must be a mapping")
        if set(state) != _CHECKPOINT_TOP_KEYS:
            missing = sorted(_CHECKPOINT_TOP_KEYS - set(state))
            extra = sorted(set(state) - _CHECKPOINT_TOP_KEYS)
            raise ValueError(
                f"Communications checkpoint state has invalid key topology: "
                f"missing={missing!r}, extra={extra!r}",
            )

        topology_enabled = _require_strict_bool(state["topology_enabled"], "topology_enabled")
        enable_multi_hop = _require_strict_bool(state["enable_multi_hop"], "enable_multi_hop")
        max_relay_hops = _require_strict_int(state["max_relay_hops"], "max_relay_hops", min_value=1, max_value=16)
        enable_network_degradation = _require_strict_bool(
            state["enable_network_degradation"],
            "enable_network_degradation",
        )
        require_acknowledgement = _require_strict_bool(
            state["require_acknowledgement"],
            "require_acknowledgement",
        )
        allow_interception = _require_strict_bool(
            state["allow_interception"],
            "allow_interception",
        )
        env_factor = _require_finite_float(state["env_factor"], "env_factor", min_value=0.0, max_value=1.0)
        satcom_reliability_factor = _require_finite_float(
            state["satcom_reliability_factor"],
            "satcom_reliability_factor",
            min_value=0.0,
            max_value=1.0,
        )

        raw_units = state["units"]
        if not isinstance(raw_units, Mapping):
            raise ValueError("Communications checkpoint units must be a mapping")
        if topology_enabled and not raw_units:
            raise ValueError("Enabled communications checkpoint requires at least one unit")

        expected_unit_fields = {
            "unit_id",
            "side",
            "role",
            "hq_id",
            "equipment_ids",
            "emcon_state",
            "courier_type",
            "signal_type",
            "operational",
        }
        staged_units_map: dict[
            str,
            tuple[str, str, str, str | None, tuple[str, ...], EmconState, str | None, str | None, bool],
        ] = {}
        for uid_key, raw_u in sorted(raw_units.items()):
            uid = _require_trimmed_str(uid_key, "unit key")
            if not isinstance(raw_u, Mapping) or set(raw_u) != expected_unit_fields:
                raise ValueError(f"Communications checkpoint unit {uid!r} has invalid fields")
            if raw_u["unit_id"] != uid:
                raise ValueError(
                    f"Communications checkpoint unit key {uid!r} disagrees with unit_id {raw_u['unit_id']!r}",
                )
            side_raw = raw_u["side"]
            if type(side_raw) is not str:
                raise ValueError(f"Communications unit {uid!r} side must be a string")
            if topology_enabled:
                side = _require_trimmed_str(side_raw, f"unit {uid!r} side")
            else:
                if side_raw and side_raw != side_raw.strip():
                    raise ValueError(f"Communications unit {uid!r} side must be trimmed")
                side = side_raw
            if expected_unit_sides is not None:
                if uid not in expected_unit_sides:
                    raise ValueError(
                        f"Communications checkpoint references unknown roster unit {uid!r}",
                    )
                if side and expected_unit_sides[uid] != side:
                    raise ValueError(
                        f"Communications checkpoint unit {uid!r} side {side!r} "
                        f"disagrees with restored roster side {expected_unit_sides[uid]!r}",
                    )
            role = _require_trimmed_str(raw_u["role"], f"unit {uid!r} role")
            if role not in _VALID_ROLES:
                raise ValueError(f"Communications unit {uid!r} has invalid role {role!r}")
            hq_id_raw = raw_u["hq_id"]
            if hq_id_raw is None:
                hq_id: str | None = None
                if topology_enabled and role != "hq":
                    raise ValueError(
                        f"Topology unit {uid!r} with role {role!r} must specify hq_id",
                    )
            else:
                hq_id = _require_trimmed_str(hq_id_raw, f"unit {uid!r} hq_id")
                if hq_id == uid:
                    raise ValueError(f"Communications unit {uid!r} cannot reference itself as hq_id")
            raw_eq = raw_u["equipment_ids"]
            if not isinstance(raw_eq, (list, tuple)):
                raise ValueError(f"Communications unit {uid!r} equipment_ids must be a list")
            eq_tuple = tuple(
                _require_trimmed_str(eid, f"unit {uid!r} equipment_ids[{idx}]")
                for idx, eid in enumerate(raw_eq)
            )
            if len(eq_tuple) != len(set(eq_tuple)):
                raise ValueError(f"Communications unit {uid!r} has duplicate equipment_ids")
            if topology_enabled and not eq_tuple:
                raise ValueError(f"Topology unit {uid!r} requires at least one equipment_id")

            has_messenger = False
            for eid in eq_tuple:
                if topology_enabled or self._loader.available_equipment():
                    if not self._loader.has_definition(eid):
                        raise ValueError(
                            f"Communications unit {uid!r} references unknown equipment {eid!r}",
                        )
                    defn = self._loader.get_definition(eid)
                    if defn.comm_type_enum == CommType.MESSENGER:
                        has_messenger = True
                    if era_config is not None:
                        if defn.comm_type_enum == CommType.DATA_LINK and not era_config.feature_enabled("data_links"):
                            raise ValueError(
                                f"Communications unit {uid!r} uses era-forbidden data_links equipment {eid!r}",
                            )
                        if defn.comm_type_enum == CommType.SATELLITE and not era_config.feature_enabled("space"):
                            raise ValueError(
                                f"Communications unit {uid!r} uses era-forbidden satellite equipment {eid!r}",
                            )

            emcon_val = _require_strict_int(raw_u["emcon_state"], f"unit {uid!r} emcon_state")
            try:
                emcon = EmconState(emcon_val)
            except ValueError as exc:
                raise ValueError(f"Communications unit {uid!r} has invalid emcon_state {emcon_val!r}") from exc

            courier_raw = raw_u["courier_type"]
            if courier_raw is None:
                courier_type: str | None = None
            else:
                courier_type = _require_trimmed_str(courier_raw, f"unit {uid!r} courier_type")
                if courier_type not in _VALID_COURIER_TYPES:
                    raise ValueError(f"Communications unit {uid!r} has invalid courier_type {courier_type!r}")
            signal_raw = raw_u["signal_type"]
            if signal_raw is None:
                signal_type: str | None = None
            else:
                signal_type = _require_trimmed_str(signal_raw, f"unit {uid!r} signal_type")
                if signal_type not in _VALID_SIGNAL_TYPES:
                    raise ValueError(f"Communications unit {uid!r} has invalid signal_type {signal_type!r}")
            if courier_type is not None and signal_type is not None:
                raise ValueError(f"Communications unit {uid!r} cannot specify both courier_type and signal_type")
            if courier_type is not None:
                if era_config is not None and era_config.era.value != "napoleonic":
                    raise ValueError(
                        f"Communications unit {uid!r} courier_type {courier_type!r} is only "
                        f"supported in era 'napoleonic' (got {era_config.era.value!r})",
                    )
                if topology_enabled and self._courier_engine is None:
                    raise ValueError(
                        f"Topology unit {uid!r} declares courier_type {courier_type!r} "
                        "without a bound CourierEngine",
                    )
            if signal_type is not None:
                if era_config is not None and era_config.era.value != "ancient_medieval":
                    raise ValueError(
                        f"Communications unit {uid!r} signal_type {signal_type!r} is only "
                        f"supported in era 'ancient_medieval' (got {era_config.era.value!r})",
                    )
                if topology_enabled and self._visual_signals_engine is None:
                    raise ValueError(
                        f"Topology unit {uid!r} declares signal_type {signal_type!r} "
                        "without a bound VisualSignalEngine",
                    )
            if topology_enabled and (courier_type is not None or signal_type is not None) and not has_messenger:
                raise ValueError(
                    f"Communications unit {uid!r} courier_type/signal_type requires MESSENGER equipment",
                )
            operational = _require_strict_bool(raw_u["operational"], f"unit {uid!r} operational")

            staged_units_map[uid] = (
                uid,
                side,
                role,
                hq_id,
                eq_tuple,
                emcon,
                courier_type,
                signal_type,
                operational,
            )

        # Validate HQ references and acyclicity
        for uid, entry in sorted(staged_units_map.items()):
            _uid, side, _role, hq_id, *_rest = entry
            if hq_id is not None:
                hq_entry = staged_units_map.get(hq_id)
                if hq_entry is None:
                    raise ValueError(f"Communications unit {uid!r} references missing HQ {hq_id!r}")
                if hq_entry[1] != side:
                    raise ValueError(f"Communications unit {uid!r} HQ {hq_id!r} belongs to a different side")
                if hq_entry[2] != "hq":
                    raise ValueError(f"Communications unit {uid!r} HQ {hq_id!r} does not have role 'hq'")
        for uid in sorted(staged_units_map):
            visited = {uid}
            cursor = staged_units_map[uid][3]
            while cursor is not None:
                if cursor in visited:
                    raise ValueError(f"Communications checkpoint HQ hierarchy has cycle involving {uid!r}")
                visited.add(cursor)
                cursor = staged_units_map[cursor][3]

        # Validate links
        raw_links = state["links"]
        if not isinstance(raw_links, Mapping):
            raise ValueError("Communications checkpoint links must be a mapping")
        if not topology_enabled and raw_links:
            raise ValueError("Disabled communications checkpoint cannot contain links")

        expected_link_fields = {
            "link_id",
            "side",
            "from_unit_id",
            "to_unit_id",
            "equipment_id",
            "bidirectional",
            "operational",
            "max_range_m",
            "latency_s",
            "reliability",
        }
        staged_links: list[
            tuple[str, str, str, str, str, bool, bool, float | None, float | None, float | None]
        ] = []
        seen_edges: set[tuple[str, str, str]] = set()
        for lid_key, raw_l in sorted(raw_links.items()):
            lid = _require_trimmed_str(lid_key, "link key")
            if not isinstance(raw_l, Mapping) or set(raw_l) != expected_link_fields:
                raise ValueError(f"Communications checkpoint link {lid!r} has invalid fields")
            if raw_l["link_id"] != lid:
                raise ValueError(f"Communications checkpoint link key {lid!r} disagrees with link_id")
            l_side = _require_trimmed_str(raw_l["side"], f"link {lid!r} side")
            from_id = _require_trimmed_str(raw_l["from_unit_id"], f"link {lid!r} from_unit_id")
            to_id = _require_trimmed_str(raw_l["to_unit_id"], f"link {lid!r} to_unit_id")
            if from_id == to_id:
                raise ValueError(f"Communications checkpoint link {lid!r} is a self-link")
            eq_id = _require_trimmed_str(raw_l["equipment_id"], f"link {lid!r} equipment_id")
            bidirectional = _require_strict_bool(raw_l["bidirectional"], f"link {lid!r} bidirectional")
            operational = _require_strict_bool(raw_l["operational"], f"link {lid!r} operational")

            src = staged_units_map.get(from_id)
            dst = staged_units_map.get(to_id)
            if src is None or dst is None:
                raise ValueError(f"Communications checkpoint link {lid!r} references missing unit")
            if src[1] != l_side or dst[1] != l_side:
                raise ValueError(f"Communications checkpoint link {lid!r} crosses sides")
            if eq_id not in src[4] or eq_id not in dst[4]:
                raise ValueError(
                    f"Communications checkpoint link {lid!r} equipment {eq_id!r} missing on endpoint",
                )
            if not self._loader.has_definition(eq_id):
                raise ValueError(f"Communications checkpoint link {lid!r} unknown equipment {eq_id!r}")
            defn = self._loader.get_definition(eq_id)
            if era_config is not None:
                if defn.comm_type_enum == CommType.DATA_LINK and not era_config.feature_enabled("data_links"):
                    raise ValueError(f"Communications link {lid!r} uses era-forbidden data_links")
                if defn.comm_type_enum == CommType.SATELLITE and not era_config.feature_enabled("space"):
                    raise ValueError(f"Communications link {lid!r} uses era-forbidden satellite comms")

            max_range_m = (
                None
                if raw_l["max_range_m"] is None
                else _require_finite_float(
                    raw_l["max_range_m"],
                    f"link {lid!r} max_range_m",
                    min_value=0.0,
                    min_exclusive=True,
                    max_value=defn.max_range_m,
                )
            )
            latency_s = (
                None
                if raw_l["latency_s"] is None
                else _require_finite_float(
                    raw_l["latency_s"],
                    f"link {lid!r} latency_s",
                    min_value=defn.base_latency_s,
                )
            )
            reliability = (
                None
                if raw_l["reliability"] is None
                else _require_finite_float(
                    raw_l["reliability"],
                    f"link {lid!r} reliability",
                    min_value=0.0,
                    min_exclusive=True,
                    max_value=defn.base_reliability,
                )
            )
            fwd = (from_id, to_id, eq_id)
            rev = (to_id, from_id, eq_id)
            if fwd in seen_edges or (bidirectional and rev in seen_edges):
                raise ValueError(f"Communications checkpoint contains duplicate link edge for {lid!r}")
            seen_edges.add(fwd)
            if bidirectional:
                seen_edges.add(rev)

            staged_links.append((
                lid,
                l_side,
                from_id,
                to_id,
                eq_id,
                bidirectional,
                operational,
                max_range_m,
                latency_s,
                reliability,
            ))

        # Validate nets
        raw_nets = state["nets"]
        if not isinstance(raw_nets, Mapping):
            raise ValueError("Communications checkpoint nets must be a mapping")
        if not topology_enabled and raw_nets:
            raise ValueError("Disabled communications checkpoint cannot contain nets")

        expected_net_fields = {
            "net_id",
            "side",
            "net_type",
            "equipment_id",
            "hq_unit_id",
            "member_unit_ids",
            "bidirectional",
        }
        staged_nets: list[CommNet] = []
        for nid_key, raw_n in sorted(raw_nets.items()):
            nid = _require_trimmed_str(nid_key, "net key")
            if not isinstance(raw_n, Mapping) or set(raw_n) != expected_net_fields:
                raise ValueError(f"Communications checkpoint net {nid!r} has invalid fields")
            if raw_n["net_id"] != nid:
                raise ValueError(f"Communications checkpoint net key {nid!r} disagrees with net_id")
            n_side = _require_trimmed_str(raw_n["side"], f"net {nid!r} side")
            n_type = _require_trimmed_str(raw_n["net_type"], f"net {nid!r} net_type")
            if n_type not in _VALID_NET_TYPES:
                raise ValueError(f"Communications checkpoint net {nid!r} has invalid net_type {n_type!r}")
            n_eq = _require_trimmed_str(raw_n["equipment_id"], f"net {nid!r} equipment_id")
            n_hq = _require_trimmed_str(raw_n["hq_unit_id"], f"net {nid!r} hq_unit_id")
            n_bidir = _require_strict_bool(raw_n["bidirectional"], f"net {nid!r} bidirectional")
            raw_members = raw_n["member_unit_ids"]
            if not isinstance(raw_members, (list, tuple)) or not raw_members:
                raise ValueError(f"Communications checkpoint net {nid!r} member_unit_ids must be non-empty")
            members = tuple(
                _require_trimmed_str(m, f"net {nid!r} member[{idx}]")
                for idx, m in enumerate(raw_members)
            )
            if len(members) != len(set(members)) or n_hq in members:
                raise ValueError(f"Communications checkpoint net {nid!r} has invalid member list")
            hq_entry = staged_units_map.get(n_hq)
            if hq_entry is None or hq_entry[1] != n_side or hq_entry[2] != "hq" or n_eq not in hq_entry[4]:
                raise ValueError(f"Communications checkpoint net {nid!r} has invalid HQ {n_hq!r}")
            for member_id in members:
                m_entry = staged_units_map.get(member_id)
                if m_entry is None or m_entry[1] != n_side or n_eq not in m_entry[4]:
                    raise ValueError(
                        f"Communications checkpoint net {nid!r} has invalid member {member_id!r}",
                    )
            if not self._loader.has_definition(n_eq):
                raise ValueError(f"Communications checkpoint net {nid!r} unknown equipment {n_eq!r}")
            n_defn = self._loader.get_definition(n_eq)
            if n_type == "data_link" and n_defn.comm_type_enum != CommType.DATA_LINK:
                raise ValueError(f"Communications net {nid!r} of type 'data_link' requires DATA_LINK equipment")
            staged_nets.append(CommNet(
                net_id=nid,
                side=n_side,
                net_type=n_type,
                equipment_id=n_eq,
                hq_unit_id=n_hq,
                member_unit_ids=members,
                bidirectional=n_bidir,
            ))

        # Validate jamming zones
        raw_zones = state["jamming_zones"]
        if not isinstance(raw_zones, (list, tuple)):
            raise ValueError("Communications checkpoint jamming_zones must be a list")
        if raw_zones and era_config is not None and not era_config.feature_enabled("ew"):
            raise ValueError("Communications checkpoint jamming_zones forbidden in era with ew disabled")
        expected_zone_fields = {"zone_id", "center", "radius_m", "band", "strength"}
        staged_zones: list[tuple[str, Position, float, CommType, float]] = []
        seen_zone_ids: set[str] = set()
        for idx, raw_z in enumerate(raw_zones):
            if not isinstance(raw_z, Mapping) or set(raw_z) != expected_zone_fields:
                raise ValueError(f"Communications checkpoint jamming_zones[{idx}] has invalid fields")
            zid = raw_z["zone_id"]
            if type(zid) is not str or (zid and zid != zid.strip()):
                raise ValueError(f"Communications checkpoint jamming_zones[{idx}] zone_id must be a trimmed string")
            if zid:
                if zid in seen_zone_ids:
                    raise ValueError(f"Duplicate jamming zone_id {zid!r} in communications checkpoint")
                seen_zone_ids.add(zid)
            center = raw_z["center"]
            if not isinstance(center, (list, tuple)) or len(center) != 3:
                raise ValueError(f"Communications checkpoint jamming_zones[{idx}] center must have 3 coordinates")
            pos = Position(
                _require_finite_float(center[0], f"jamming_zones[{idx}].center[0]"),
                _require_finite_float(center[1], f"jamming_zones[{idx}].center[1]"),
                _require_finite_float(center[2], f"jamming_zones[{idx}].center[2]"),
            )
            radius_m = _require_finite_float(raw_z["radius_m"], f"jamming_zones[{idx}].radius_m", min_value=0.0, min_exclusive=True)
            band_val = _require_strict_int(raw_z["band"], f"jamming_zones[{idx}].band")
            try:
                band = CommType(band_val)
            except ValueError as exc:
                raise ValueError(f"Communications checkpoint jamming_zones[{idx}] invalid band {band_val!r}") from exc
            if band in _NON_RF_TYPES:
                raise ValueError(
                    f"Communications checkpoint jamming_zones[{idx}] cannot jam non-RF band {band.name!r}",
                )
            strength = _require_finite_float(raw_z["strength"], f"jamming_zones[{idx}].strength", min_value=0.0, min_exclusive=True, max_value=1.0)
            staged_zones.append((zid, pos, radius_m, band, strength))

        # Validate network loads
        raw_loads = state["network_loads"]
        if not isinstance(raw_loads, Mapping):
            raise ValueError("Communications checkpoint network_loads must be a mapping")
        staged_loads: list[tuple[int, float]] = []
        for band_key, load_val in sorted(raw_loads.items()):
            if type(band_key) is not str or not band_key.isdigit():
                raise ValueError(f"Communications network_loads key {band_key!r} must be a CommType integer string")
            band_int = int(band_key)
            try:
                CommType(band_int)
            except ValueError as exc:
                raise ValueError(f"Communications network_loads key {band_key!r} is not a valid CommType") from exc
            load_f = _require_finite_float(load_val, f"network_loads[{band_key!r}]", min_value=0.0)
            staged_loads.append((band_int, load_f))

        return CommunicationsRestorePlan(
            owner_id=id(self),
            topology_enabled=topology_enabled,
            enable_multi_hop=enable_multi_hop,
            max_relay_hops=max_relay_hops,
            enable_network_degradation=enable_network_degradation,
            require_acknowledgement=require_acknowledgement,
            allow_interception=allow_interception,
            units=tuple(staged_units_map[uid] for uid in sorted(staged_units_map)),
            links=tuple(staged_links),
            nets=tuple(staged_nets),
            jamming_zones=tuple(staged_zones),
            network_loads=tuple(staged_loads),
            env_factor=env_factor,
            satcom_reliability_factor=satcom_reliability_factor,
        )

    def commit_state(self, plan: CommunicationsRestorePlan) -> None:
        """Atomically publish a validated ``CommunicationsRestorePlan``."""
        if not isinstance(plan, CommunicationsRestorePlan) or plan.owner_id != id(self):
            raise ValueError("CommunicationsRestorePlan does not belong to this CommunicationsEngine")

        new_units = {
            uid: _UnitCommsState(
                unit_id=uid,
                equipment_ids=list(eq_ids),
                emcon_state=emcon,
                side=side,
                role=role,
                hq_id=hq_id,
                courier_type=courier_type,
                signal_type=signal_type,
                operational=operational,
            )
            for (
                uid,
                side,
                role,
                hq_id,
                eq_ids,
                emcon,
                courier_type,
                signal_type,
                operational,
            ) in plan.units
        }
        new_links = {
            lid: CommLink(
                link_id=lid,
                side=l_side,
                from_unit_id=from_id,
                to_unit_id=to_id,
                equipment_id=eq_id,
                bidirectional=bidirectional,
                operational=operational,
                max_range_m=max_range_m,
                latency_s=latency_s,
                reliability=reliability,
            )
            for (
                lid,
                l_side,
                from_id,
                to_id,
                eq_id,
                bidirectional,
                operational,
                max_range_m,
                latency_s,
                reliability,
            ) in plan.links
        }
        new_nets = {net.net_id: net for net in plan.nets}
        new_zones = [
            _JammingZone(
                center=pos,
                radius_m=radius_m,
                band=band,
                strength=strength,
                zone_id=zid,
            )
            for zid, pos, radius_m, band, strength in plan.jamming_zones
        ]
        new_loads = {band_int: load_f for band_int, load_f in plan.network_loads}

        # Non-throwing bounded swap
        self._topology_enabled = plan.topology_enabled
        self._config.enable_multi_hop = plan.enable_multi_hop
        self._config.max_relay_hops = plan.max_relay_hops
        self._config.enable_network_degradation = plan.enable_network_degradation
        self._require_acknowledgement = plan.require_acknowledgement
        self._allow_interception = plan.allow_interception
        self._units = new_units
        self._links = new_links
        self._nets = new_nets
        self._jamming_zones = new_zones
        self._network_loads = new_loads
        self._env_factor = plan.env_factor
        self._satcom_reliability_factor = plan.satcom_reliability_factor

    def set_state(self, state: Mapping[str, Any]) -> None:
        """Validate and atomically restore communications state."""
        self.commit_state(self.stage_state(state))
