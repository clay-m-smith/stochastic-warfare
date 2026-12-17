"""Deception operations — decoys, camouflage, feints, false emissions.

Decoys generate false signatures and persist their complete canonical state
(including immutable :class:`SignatureProfile`, position, type, effectiveness,
degradation rate, active disposition, deployment time, and monotonic ID
topology) without duplicating ``DETECTION`` RNG ownership.  ``RNGManager``
remains the sole authoritative ``DETECTION`` RNG owner.
"""

from __future__ import annotations

import copy
import enum
import hashlib
import json
import math
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Any

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Position
from stochastic_warfare.detection.signatures import (
    EMSignature,
    RadarSignature,
    SignatureProfile,
    ThermalSignature,
    VisualSignature,
    signature_profile_from_state,
    signature_profile_to_state,
    validate_signature_profile,
)

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Enums & canonical ID helpers
# ---------------------------------------------------------------------------


class DeceptionType(enum.IntEnum):
    DECOY_VISUAL = 0
    DECOY_THERMAL = 1
    DECOY_RADAR = 2
    DECOY_ACOUSTIC = 3
    FEINT = 4
    FALSE_EMISSIONS = 5
    CAMOUFLAGE = 6


_DECOY_ID_PREFIX = "decoy-"
_DECOY_ID_MIN_WIDTH = 4

_DECOY_STATE_KEYS: frozenset[str] = frozenset({
    "decoy_id",
    "position",
    "deception_type",
    "signature",
    "effectiveness",
    "active",
    "deploy_time",
    "degradation_rate",
})

_DECEPTION_STATE_KEYS: frozenset[str] = frozenset({
    "decoys",
    "decoy_counter",
})


def _require_identifier(value: Any, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _decoy_ordinal(value: str) -> int | None:
    """Return the canonical positive ordinal for ``decoy-NNNN``, or ``None``."""
    suffix = value.removeprefix(_DECOY_ID_PREFIX)
    if not value.startswith(_DECOY_ID_PREFIX) or not suffix.isascii() or not suffix.isdigit():
        return None
    ordinal = int(suffix)
    if ordinal <= 0 or suffix != f"{ordinal:0{_DECOY_ID_MIN_WIDTH}d}":
        return None
    return ordinal


def format_decoy_id(ordinal: int) -> str:
    """Format one canonical decoy identifier from a positive integer ordinal."""
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal <= 0:
        raise ValueError("Decoy ordinal must be a positive integer")
    return f"{_DECOY_ID_PREFIX}{ordinal:0{_DECOY_ID_MIN_WIDTH}d}"


def validate_decoy_id(
    value: Any,
    *,
    field_name: str = "decoy_id",
) -> tuple[str, int]:
    """Validate one canonical ``decoy-NNNN`` ID and return ``(id, ordinal)``."""
    decoy_id = _require_identifier(value, field_name)
    ordinal = _decoy_ordinal(decoy_id)
    if ordinal is None:
        raise ValueError(
            f"{field_name} must be a canonical decoy ordinal ID (decoy-NNNN)",
        )
    return decoy_id, ordinal


def _require_finite_float(
    value: Any,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be a finite number")
    if strictly_positive and normalized <= 0.0:
        raise ValueError(f"{field_name} must be > 0.0")
    if min_value is not None and normalized < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}")
    return normalized


def _require_position(value: Any, field_name: str, *, allow_sequence: bool = False) -> Position:
    if isinstance(value, Position):
        coords: tuple[Any, ...] = (value.easting, value.northing, value.altitude)
    elif allow_sequence and type(value) in {list, tuple} and len(value) == 3:
        coords = tuple(value)
    else:
        raise ValueError(f"{field_name} must be a 3-element finite ENU Position")
    return Position(
        _require_finite_float(coords[0], f"{field_name}.easting"),
        _require_finite_float(coords[1], f"{field_name}.northing"),
        _require_finite_float(coords[2], f"{field_name}.altitude"),
    )


def _require_deception_type(value: Any, field_name: str) -> DeceptionType:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a valid DeceptionType")
    if type(value) is DeceptionType:
        return value
    if type(value) is int:
        try:
            return DeceptionType(value)
        except ValueError as exc:
            raise ValueError(f"{field_name} has unknown DeceptionType {value!r}") from exc
    raise ValueError(f"{field_name} must be a valid DeceptionType")


# ---------------------------------------------------------------------------
# Decoy
# ---------------------------------------------------------------------------


def _validate_decoy_fields(
    *,
    decoy_id: Any,
    position: Any,
    deception_type: Any,
    signature: Any,
    effectiveness: Any,
    active: Any,
    deploy_time: Any,
    degradation_rate: Any,
    require_canonical_id: bool = False,
    checkpoint_elapsed_s: float | None = None,
    allow_position_sequence: bool = False,
    allow_int_deception_type: bool = False,
    signature_from_state: bool = False,
) -> Decoy:
    """Validate all live or serialized decoy fields through one canonical boundary."""
    if require_canonical_id:
        normalized_id, _ = validate_decoy_id(decoy_id, field_name="decoy.decoy_id")
    else:
        normalized_id = _require_identifier(decoy_id, "decoy.decoy_id")
    normalized_position = _require_position(
        position,
        "decoy.position",
        allow_sequence=allow_position_sequence,
    )
    if allow_int_deception_type:
        normalized_type = _require_deception_type(deception_type, "decoy.deception_type")
    elif type(deception_type) is DeceptionType:
        normalized_type = deception_type
    else:
        raise ValueError("decoy.deception_type must be an exact DeceptionType enum")
    normalized_signature = (
        signature_profile_from_state(signature, field_name="decoy.signature")
        if signature_from_state
        else validate_signature_profile(signature, field_name="decoy.signature")
    )
    if type(active) is not bool:
        raise ValueError("decoy.active must be a strict boolean")
    normalized_effectiveness = _require_finite_float(
        effectiveness,
        "decoy.effectiveness",
        min_value=0.0,
        max_value=1.0,
    )
    if active and normalized_effectiveness <= 0.0:
        raise ValueError("Active decoy must have effectiveness > 0.0")
    normalized_deploy_time = _require_finite_float(
        deploy_time,
        "decoy.deploy_time",
        min_value=0.0,
    )
    if checkpoint_elapsed_s is not None and normalized_deploy_time > checkpoint_elapsed_s:
        raise ValueError("decoy.deploy_time cannot exceed checkpoint elapsed time")
    normalized_degradation = _require_finite_float(
        degradation_rate,
        "decoy.degradation_rate",
        min_value=0.0,
    )
    return Decoy(
        decoy_id=normalized_id,
        position=normalized_position,
        deception_type=normalized_type,
        signature=normalized_signature,
        effectiveness=normalized_effectiveness,
        active=active,
        deploy_time=normalized_deploy_time,
        degradation_rate=normalized_degradation,
    )


@dataclass
class Decoy:
    """A fake target that generates false signatures."""

    decoy_id: str
    position: Position
    deception_type: DeceptionType
    signature: SignatureProfile
    effectiveness: float = 1.0  # 0–1, degrades over time
    active: bool = True
    deploy_time: float = 0.0
    degradation_rate: float = 0.01  # per second

    def validate(
        self,
        *,
        require_canonical_id: bool = False,
        checkpoint_elapsed_s: float | None = None,
    ) -> Decoy:
        """Validate all live fields and return a normalized :class:`Decoy`."""
        return _validate_decoy_fields(
            decoy_id=self.decoy_id,
            position=self.position,
            deception_type=self.deception_type,
            signature=self.signature,
            effectiveness=self.effectiveness,
            active=self.active,
            deploy_time=self.deploy_time,
            degradation_rate=self.degradation_rate,
            require_canonical_id=require_canonical_id,
            checkpoint_elapsed_s=checkpoint_elapsed_s,
            allow_position_sequence=False,
            allow_int_deception_type=False,
            signature_from_state=False,
        )

    def get_state(self) -> dict[str, Any]:
        """Serialize complete canonical decoy state including its signature."""
        validated = self.validate()
        return {
            "decoy_id": validated.decoy_id,
            "position": [
                float(validated.position.easting),
                float(validated.position.northing),
                float(validated.position.altitude),
            ],
            "deception_type": int(validated.deception_type),
            "signature": signature_profile_to_state(validated.signature),
            "effectiveness": float(validated.effectiveness),
            "active": bool(validated.active),
            "deploy_time": float(validated.deploy_time),
            "degradation_rate": float(validated.degradation_rate),
        }

    @classmethod
    def from_state(
        cls,
        state: Any,
        *,
        require_canonical_id: bool = False,
        checkpoint_elapsed_s: float | None = None,
    ) -> Decoy:
        """Strictly construct a validated :class:`Decoy` from serialized state."""
        if type(state) is not dict or set(state) != _DECOY_STATE_KEYS:
            raise ValueError("Decoy state has invalid key topology")
        return _validate_decoy_fields(
            decoy_id=state["decoy_id"],
            position=state["position"],
            deception_type=state["deception_type"],
            signature=state["signature"],
            effectiveness=state["effectiveness"],
            active=state["active"],
            deploy_time=state["deploy_time"],
            degradation_rate=state["degradation_rate"],
            require_canonical_id=require_canonical_id,
            checkpoint_elapsed_s=checkpoint_elapsed_s,
            allow_position_sequence=True,
            allow_int_deception_type=True,
            signature_from_state=True,
        )

    def set_state(self, state: dict[str, Any]) -> None:
        """Atomically validate and restore all fields including signature."""
        staged = Decoy.from_state(state)
        self.decoy_id = staged.decoy_id
        self.position = staged.position
        self.deception_type = staged.deception_type
        self.signature = staged.signature
        self.effectiveness = staged.effectiveness
        self.active = staged.active
        self.deploy_time = staged.deploy_time
        self.degradation_rate = staged.degradation_rate


# ---------------------------------------------------------------------------
# Restore plan & fingerprinting
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeceptionRestorePlan:
    """Owner-bound, tamper-evident restore plan for :class:`DeceptionEngine`."""

    _decoys: dict[str, Decoy] = field(repr=False)
    _decoy_counter: int = field(repr=False)
    _owner_token: object = field(repr=False, compare=False)
    _structure_fingerprint: str = field(repr=False)
    _fingerprint: str = field(repr=False)

    @property
    def decoys(self) -> dict[str, Decoy]:
        """Return a defensive copy of staged decoys."""
        return copy.deepcopy(self._decoys)

    @property
    def decoy_counter(self) -> int:
        """Return the staged monotonic decoy counter."""
        return self._decoy_counter

    def to_state(self) -> dict[str, Any]:
        """Return canonical JSON-serializable state for this staged plan."""
        return _deception_plan_payload(self)


@dataclass(frozen=True, slots=True)
class _PreparedDeceptionCommit:
    """Detached, pre-verified publication payload for non-throwing commit."""

    decoys: dict[str, Decoy]
    decoy_counter: int


def _deception_type_name(value: Any) -> str:
    value_type = type(value)
    return f"{value_type.__module__}.{value_type.__qualname__}"


def _deception_structure(value: Any, *, references: dict[int, int]) -> Any:
    type_name = _deception_type_name(value)
    if value is None or type(value) in {bool, bytes, float, int, str}:
        return ["scalar", type_name]
    if isinstance(value, enum.Enum):
        return ["enum", type_name]

    identity = id(value)
    prior_ref = references.get(identity)
    if prior_ref is not None:
        return ["alias", prior_ref]
    references[identity] = len(references)

    if isinstance(value, dict):
        return [
            "mapping",
            type_name,
            [
                [
                    _deception_structure(k, references=references),
                    _deception_structure(v, references=references),
                ]
                for k, v in value.items()
            ],
        ]
    if isinstance(value, BaseModel):
        return [
            "pydantic-model",
            type_name,
            [
                [name, _deception_structure(getattr(value, name), references=references)]
                for name in type(value).model_fields
            ],
        ]
    if is_dataclass(value):
        return [
            "dataclass",
            type_name,
            [
                [
                    data_field.name,
                    _deception_structure(getattr(value, data_field.name), references=references),
                ]
                for data_field in fields(value)
            ],
        ]
    if isinstance(value, tuple) and hasattr(value, "_fields"):
        return [
            "named-tuple",
            type_name,
            [_deception_structure(item, references=references) for item in value],
        ]
    if isinstance(value, (list, tuple)):
        return [
            "sequence",
            type_name,
            [_deception_structure(item, references=references) for item in value],
        ]
    raise TypeError(f"Unsupported deception restore-plan structure {type_name}")


def _deception_plan_payload(plan: DeceptionRestorePlan) -> dict[str, Any]:
    return {
        "decoys": {
            did: decoy.get_state()
            for did, decoy in sorted(plan._decoys.items())
        },
        "decoy_counter": plan._decoy_counter,
    }


def _deception_plan_structure_fingerprint(plan: DeceptionRestorePlan) -> str:
    references: dict[int, int] = {}
    structure = [
        _deception_structure(plan._decoys, references=references),
        _deception_structure(plan._decoy_counter, references=references),
    ]
    encoded = json.dumps(
        structure,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _deception_plan_fingerprint(plan: DeceptionRestorePlan) -> str:
    encoded = json.dumps(
        _deception_plan_payload(plan),
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Deception engine
# ---------------------------------------------------------------------------


class DeceptionEngine:
    """Manages decoys, camouflage, and other deception operations.

    Parameters
    ----------
    rng:
        A ``numpy.random.Generator`` owned by ``RNGManager`` (``DETECTION``
        stream).  ``DeceptionEngine`` does not serialize or mutate its bit
        generator state; ``RNGManager`` remains the sole ``DETECTION`` RNG
        authority.
    """

    def __init__(self, rng: np.random.Generator) -> None:
        self._rng = rng
        self._decoys: dict[str, Decoy] = {}
        self._decoy_counter: int = 0
        self._plan_owner_token = object()

    # ------------------------------------------------------------------
    # Decoy management
    # ------------------------------------------------------------------

    @property
    def decoy_counter(self) -> int:
        """Return the monotonic decoy allocation counter."""
        return self._decoy_counter

    def deploy_decoy(
        self,
        position: Position,
        deception_type: DeceptionType | int,
        effectiveness: float = 1.0,
        signature: SignatureProfile | None = None,
        degradation_rate: float = 0.01,
        deploy_time: float = 0.0,
    ) -> Decoy:
        """Validate inputs and deploy a new active decoy at *position*."""
        normalized_position = _require_position(
            position,
            "decoy.position",
            allow_sequence=False,
        )
        normalized_type = _require_deception_type(
            deception_type,
            "decoy.deception_type",
        )
        normalized_effectiveness = _require_finite_float(
            effectiveness,
            "decoy.effectiveness",
            max_value=1.0,
            strictly_positive=True,
        )
        normalized_degradation = _require_finite_float(
            degradation_rate,
            "decoy.degradation_rate",
            min_value=0.0,
        )
        normalized_deploy_time = _require_finite_float(
            deploy_time,
            "decoy.deploy_time",
            min_value=0.0,
        )
        validated_signature = (
            validate_signature_profile(signature, field_name="decoy.signature")
            if signature is not None
            else None
        )

        next_counter = self._decoy_counter + 1
        decoy_id = format_decoy_id(next_counter)
        if validated_signature is None:
            validated_signature = SignatureProfile(
                profile_id=decoy_id,
                unit_type="decoy",
                visual=VisualSignature(cross_section_m2=5.0),
                thermal=ThermalSignature(heat_output_kw=200.0),
                radar=RadarSignature(
                    rcs_frontal_m2=10.0,
                    rcs_side_m2=10.0,
                    rcs_rear_m2=10.0,
                ),
            )

        decoy = Decoy(
            decoy_id=decoy_id,
            position=normalized_position,
            deception_type=normalized_type,
            signature=validated_signature,
            effectiveness=normalized_effectiveness,
            active=True,
            deploy_time=normalized_deploy_time,
            degradation_rate=normalized_degradation,
        )
        self._decoy_counter = next_counter
        self._decoys[decoy_id] = decoy
        return decoy

    def update_decoys(self, dt: float) -> None:
        """Degrade all active decoys deterministically over *dt* seconds."""
        step_dt = _require_finite_float(dt, "update_decoys dt", min_value=0.0)
        for _, decoy in sorted(self._decoys.items()):
            if decoy.active:
                decoy.effectiveness -= decoy.degradation_rate * step_dt
                if decoy.effectiveness <= 0.0:
                    decoy.effectiveness = 0.0
                    decoy.active = False

    def active_decoys(self) -> list[Decoy]:
        """Return all currently active decoys in canonical ID order."""
        return [d for _, d in sorted(self._decoys.items()) if d.active]

    def all_decoys(self) -> list[Decoy]:
        """Return all retained decoys (active and inactive) in canonical ID order."""
        return [d for _, d in sorted(self._decoys.items())]

    def remove_decoy(self, decoy_id: str) -> None:
        """Remove a decoy while keeping the allocation counter monotonic."""
        if decoy_id in self._decoys:
            del self._decoys[decoy_id]

    # ------------------------------------------------------------------
    # Camouflage
    # ------------------------------------------------------------------

    @staticmethod
    def camouflage_modifier(
        posture: int = 0,
        preparation_time_hours: float = 0.0,
        terrain_concealment: float = 0.0,
    ) -> float:
        """Return signature reduction factor (0.3–1.0) for camouflage.

        Depends on posture, time to prepare, and terrain concealment.
        """
        # Base modifier from posture (0=MOVING: 1.0, 4=FORTIFIED: 0.4)
        posture_mod = max(0.4, 1.0 - posture * 0.15)

        # Preparation time reduces signature (max benefit at 4+ hours)
        prep_mod = max(0.3, 1.0 - 0.15 * min(preparation_time_hours, 4.0))

        # Terrain concealment
        terrain_mod = 1.0 - terrain_concealment * 0.5

        return max(0.3, min(1.0, posture_mod * prep_mod * terrain_mod))

    # ------------------------------------------------------------------
    # False emission
    # ------------------------------------------------------------------

    def false_emission(
        self,
        position: Position,
        frequency_ghz: float,
        power_dbm: float,
    ) -> EMSignature:
        """Create a false EM emission to mislead ESM/SIGINT."""
        return EMSignature(
            emitting=True,
            power_dbm=power_dbm,
            frequency_ghz=frequency_ghz,
        )

    # ------------------------------------------------------------------
    # Feint assessment
    # ------------------------------------------------------------------

    @staticmethod
    def feint_assessment(
        unit_count: int,
        average_speed: float = 0.0,
        formation_coherence: float = 1.0,
    ) -> float:
        """How convincing is a force as a feint? 0–1 scale.

        Based on size, movement, and formation coherence.
        """
        # More units = more convincing
        size_score = min(1.0, unit_count / 10.0)
        # Movement makes it more convincing
        movement_score = min(1.0, average_speed / 5.0)
        # Formation coherence
        return min(1.0, (size_score * 0.4 + movement_score * 0.3 + formation_coherence * 0.3))

    # ------------------------------------------------------------------
    # State (TYPED_ATOMIC, zero duplicate RNG ownership)
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        """Serialize complete validated deception state without duplicating RNG."""
        if (
            isinstance(self._decoy_counter, bool)
            or not isinstance(self._decoy_counter, int)
            or self._decoy_counter < 0
        ):
            raise ValueError("DeceptionEngine decoy_counter must be a non-negative integer")
        if type(self._decoys) is not dict:
            raise ValueError("DeceptionEngine decoys store must be a dict")
        serialized_decoys: dict[str, dict[str, Any]] = {}
        for did, decoy in sorted(self._decoys.items()):
            canonical_id, ordinal = validate_decoy_id(did, field_name="deception decoy map key")
            if ordinal > self._decoy_counter:
                raise ValueError(
                    f"DeceptionEngine decoy {canonical_id!r} exceeds decoy_counter {self._decoy_counter}",
                )
            if type(decoy) is not Decoy:
                raise ValueError(f"DeceptionEngine entry {canonical_id!r} must be an exact Decoy")
            if decoy.decoy_id != canonical_id:
                raise ValueError(
                    f"DeceptionEngine map key {canonical_id!r} disagrees with decoy_id {decoy.decoy_id!r}",
                )
            serialized_decoys[canonical_id] = decoy.get_state()
        return {
            "decoys": serialized_decoys,
            "decoy_counter": int(self._decoy_counter),
        }

    def stage_state(
        self,
        state: dict[str, Any],
        *,
        checkpoint_elapsed_s: float | None = None,
    ) -> DeceptionRestorePlan:
        """Strictly validate deception state without mutating the live engine."""
        if not isinstance(state, dict):
            raise ValueError("Deception state must be a mapping")
        if "rng_state" in state:
            raise ValueError(
                "Deception state must not duplicate rng_state; RNGManager owns the DETECTION stream",
            )
        if set(state) != _DECEPTION_STATE_KEYS:
            raise ValueError("Deception state keys have invalid topology")

        elapsed: float | None = None
        if checkpoint_elapsed_s is not None:
            elapsed = _require_finite_float(
                checkpoint_elapsed_s,
                "Deception checkpoint elapsed time",
                min_value=0.0,
            )

        raw_counter = state["decoy_counter"]
        if isinstance(raw_counter, bool) or not isinstance(raw_counter, int) or raw_counter < 0:
            raise ValueError("Deception decoy_counter must be a non-negative integer")
        decoy_counter = int(raw_counter)

        raw_decoys = state["decoys"]
        if type(raw_decoys) is not dict:
            raise ValueError("Deception decoys must be a mapping")
        if tuple(raw_decoys) != tuple(sorted(raw_decoys)):
            raise ValueError("Deception decoys are not canonically ordered")

        staged_decoys: dict[str, Decoy] = {}
        seen_ordinals: set[int] = set()
        for did, raw_decoy in raw_decoys.items():
            canonical_id, ordinal = validate_decoy_id(did, field_name="deception decoy map key")
            if ordinal > decoy_counter:
                raise ValueError(
                    f"Deception decoy {canonical_id!r} exceeds monotonic decoy_counter {decoy_counter}",
                )
            if ordinal in seen_ordinals:
                raise ValueError(f"Duplicate deception decoy ordinal {ordinal}")
            seen_ordinals.add(ordinal)
            staged_decoy = Decoy.from_state(
                raw_decoy,
                require_canonical_id=True,
                checkpoint_elapsed_s=elapsed,
            )
            if staged_decoy.decoy_id != canonical_id:
                raise ValueError(
                    f"Deception decoy map key {canonical_id!r} disagrees with decoy_id {staged_decoy.decoy_id!r}",
                )
            staged_decoys[canonical_id] = staged_decoy

        plan = DeceptionRestorePlan(
            _decoys=staged_decoys,
            _decoy_counter=decoy_counter,
            _owner_token=self._plan_owner_token,
            _structure_fingerprint="",
            _fingerprint="",
        )
        plan = replace(
            plan,
            _structure_fingerprint=_deception_plan_structure_fingerprint(plan),
        )
        return replace(
            plan,
            _fingerprint=_deception_plan_fingerprint(plan),
        )

    def _prepare_commit_state(
        self,
        plan: DeceptionRestorePlan,
    ) -> _PreparedDeceptionCommit:
        """Verify ownership and integrity, returning a detached commit payload."""
        if type(plan) is not DeceptionRestorePlan:
            raise TypeError("plan must be a DeceptionRestorePlan")
        if (
            plan._owner_token is not self._plan_owner_token
            or type(plan._structure_fingerprint) is not str
            or type(plan._fingerprint) is not str
        ):
            raise ValueError("Deception restore plan is foreign or was mutated")
        try:
            structure_fp = _deception_plan_structure_fingerprint(plan)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("Deception restore plan is foreign or was mutated") from exc
        if plan._structure_fingerprint != structure_fp:
            raise ValueError("Deception restore plan is foreign or was mutated")
        try:
            decoys_copy, counter_copy = copy.deepcopy(
                (plan._decoys, plan._decoy_counter),
            )
            publication = replace(
                plan,
                _decoys=decoys_copy,
                _decoy_counter=counter_copy,
            )
            pub_structure_fp = _deception_plan_structure_fingerprint(publication)
            pub_fp = _deception_plan_fingerprint(publication)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("Deception restore plan is foreign or was mutated") from exc
        if (
            plan._structure_fingerprint != pub_structure_fp
            or plan._fingerprint != pub_fp
        ):
            raise ValueError("Deception restore plan is foreign or was mutated")
        return _PreparedDeceptionCommit(
            decoys=decoys_copy,
            decoy_counter=counter_copy,
        )

    def _commit_prevalidated_state(
        self,
        prepared: _PreparedDeceptionCommit,
    ) -> None:
        """Publish pre-verified deception state via bounded swaps only."""
        self._decoys = prepared.decoys
        self._decoy_counter = prepared.decoy_counter

    def commit_state(self, plan: DeceptionRestorePlan) -> None:
        """Atomically publish a validated restore plan without touching RNG."""
        prepared = self._prepare_commit_state(plan)
        self._commit_prevalidated_state(prepared)

    def set_state(self, state: dict[str, Any]) -> None:
        """Strictly validate and atomically restore deception state."""
        self.commit_state(self.stage_state(state))
