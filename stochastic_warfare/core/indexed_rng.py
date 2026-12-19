"""Identity-addressed random decisions for fog-of-war adjudication.

This module implements the Phase 118 ``FOW_DETECTION`` random-access
boundary.  It deliberately does not expose a mutable ``Generator`` to
consumers: callers receive one four-lane Philox decision whose lane use is
validated and whose successful interval is committed to a rolling transcript.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from enum import IntEnum
import functools
import hashlib
import math
from operator import attrgetter, itemgetter
import struct
import threading
from typing import Any, Final, Sequence

import numpy as np

from stochastic_warfare.core.types import ModuleId


INDEXED_FOW_ALGORITHM: Final = "numpy-philox-4x64"
INDEXED_FOW_SCHEMA_VERSION: Final = 1
INDEXED_FOW_NAMESPACE: Final = "FOW_DETECTION"

_KEY_DOMAIN: Final = b"stochastic-warfare/indexed-philox-key/v1\x00"
_DECISION_DOMAIN: Final = b"stochastic-warfare/fow-decision/v1\x00"
_TRANSCRIPT_INITIAL_DOMAIN: Final = b"stochastic-warfare/fow-transcript/v1\x00"
_TRANSCRIPT_RECORD_DOMAIN: Final = b"stochastic-warfare/fow-transcript-record/v1\x00"
_TRANSCRIPT_FOLD_DOMAIN: Final = b"stochastic-warfare/fow-transcript-fold/v1\x00"
_MAX_U8: Final = (1 << 8) - 1
_MAX_U16: Final = (1 << 16) - 1
_MAX_U32: Final = (1 << 32) - 1
_MAX_U64: Final = (1 << 64) - 1
_MASK_U64: Final = (1 << 64) - 1
_INV_2_53: Final = 2.0**-53
_PACK_U32: Final = struct.Struct(">I").pack
_PACK_U64: Final = struct.Struct(">Q").pack
_UNPACK_4U64_BE: Final = struct.Struct(">QQQQ").unpack
_PACK_4U64_NATIVE: Final = struct.Struct("=4Q").pack_into
_DECISION_PREFIX: Final = _DECISION_DOMAIN + INDEXED_FOW_SCHEMA_VERSION.to_bytes(2, "big")
_U32_ZERO: Final = b"\x00\x00\x00\x00"
_MASK_BYTES: Final[dict[int, bytes]] = {1: b"\x01", 3: b"\x03"}
_GET_COUNTER: Final = attrgetter("counter")
_GET_FIRST: Final = itemgetter(0)
_SHA256: Final = hashlib.sha256


def _default_decision_digest(preimage: bytes) -> bytes:
    return _SHA256(preimage).digest()[:24]


class IndexedRNGValidationError(ValueError):
    """An indexed-RNG value or persisted state violates the contract."""


class IndexedRNGLifecycleError(RuntimeError):
    """An indexed-RNG allocation was used outside its valid lifecycle."""


class FOWTargetKind(IntEnum):
    """Closed target-kind codec for indexed fog-of-war decisions."""

    UNIT = 1
    DECOY = 2


_TARGET_KIND_BYTES: Final[dict[FOWTargetKind, bytes]] = {
    FOWTargetKind.UNIT: b"\x01",
    FOWTargetKind.DECOY: b"\x02",
}


class FOWDecisionLane(IntEnum):
    """The only consumer-visible lanes in one Philox decision block."""

    DETECTION = 0
    IDENTIFICATION = 1


@dataclass(frozen=True, slots=True)
class FOWDecisionIdentity:
    """Complete typed identity of one potential stochastic opportunity."""

    engine_tick: int
    reporting_side: str
    observer_unit_id: str
    source_equipment_index: int
    sensor_id: str
    modeled_role: str
    target_kind: FOWTargetKind
    target_id: str
    opportunity_ordinal: int = 0
    schema_version: int = INDEXED_FOW_SCHEMA_VERSION
    namespace: str = INDEXED_FOW_NAMESPACE


@dataclass(frozen=True, slots=True)
class _FOWDecisionIdentitySnapshot:
    """Compact immutable issuance seal for one validated decision identity."""

    engine_tick: int
    reporting_side: str
    observer_unit_id: str
    source_equipment_index: int
    sensor_id: str
    modeled_role: str
    target_kind: FOWTargetKind
    target_id: str
    opportunity_ordinal: int
    schema_version: int
    namespace_type: type[object]


@dataclass(frozen=True, slots=True)
class FOWIndexedEntry:
    """One committed decision entry, including exact evidence material."""

    reporting_side: str
    decision_preimage: bytes
    counter: bytes
    raw_lanes: tuple[int, int, int, int]
    consumed_lane_mask: int


@dataclass(frozen=True, slots=True)
class FOWDetectionAdjudication:
    """Modeled probability and outcome for one indexed detection lane."""

    reporting_side: str
    decision_preimage: bytes
    counter: bytes
    probability: float
    detected: bool


@dataclass(frozen=True, slots=True)
class FOWIndexedIntervalRecord:
    """Canonical raw record and resulting rolling-transcript state."""

    engine_tick: int
    reporting_sides: tuple[str, ...]
    entries: Sequence[FOWIndexedEntry]
    adjudications: Sequence[FOWDetectionAdjudication]
    record_bytes: bytes
    previous_digest_hex: str
    transcript_digest_hex: str
    committed_interval_count: int
    committed_entry_count: int
    complete_from_tick_zero: bool


_NEW_OBJ: Final = object.__new__
_ID_SET_TICK: Final = FOWDecisionIdentity.engine_tick.__set__
_ID_SET_SIDE: Final = FOWDecisionIdentity.reporting_side.__set__
_ID_SET_OBS: Final = FOWDecisionIdentity.observer_unit_id.__set__
_ID_SET_SRC: Final = FOWDecisionIdentity.source_equipment_index.__set__
_ID_SET_SEN: Final = FOWDecisionIdentity.sensor_id.__set__
_ID_SET_ROLE: Final = FOWDecisionIdentity.modeled_role.__set__
_ID_SET_KIND: Final = FOWDecisionIdentity.target_kind.__set__
_ID_SET_TGT: Final = FOWDecisionIdentity.target_id.__set__
_ID_SET_OPP: Final = FOWDecisionIdentity.opportunity_ordinal.__set__
_ID_SET_VER: Final = FOWDecisionIdentity.schema_version.__set__
_ID_SET_NS: Final = FOWDecisionIdentity.namespace.__set__

_ENT_SET_SIDE: Final = FOWIndexedEntry.reporting_side.__set__
_ENT_SET_PRE: Final = FOWIndexedEntry.decision_preimage.__set__
_ENT_SET_CTR: Final = FOWIndexedEntry.counter.__set__
_ENT_SET_LANES: Final = FOWIndexedEntry.raw_lanes.__set__
_ENT_SET_MASK: Final = FOWIndexedEntry.consumed_lane_mask.__set__

_ADJ_SET_SIDE: Final = FOWDetectionAdjudication.reporting_side.__set__
_ADJ_SET_PRE: Final = FOWDetectionAdjudication.decision_preimage.__set__
_ADJ_SET_CTR: Final = FOWDetectionAdjudication.counter.__set__
_ADJ_SET_PROB: Final = FOWDetectionAdjudication.probability.__set__
_ADJ_SET_DET: Final = FOWDetectionAdjudication.detected.__set__


def _make_entry(
    reporting_side: str,
    decision_preimage: bytes,
    counter: bytes,
    raw_lanes: tuple[int, int, int, int],
    consumed_lane_mask: int,
) -> FOWIndexedEntry:
    entry = _NEW_OBJ(FOWIndexedEntry)
    _ENT_SET_SIDE(entry, reporting_side)
    _ENT_SET_PRE(entry, decision_preimage)
    _ENT_SET_CTR(entry, counter)
    _ENT_SET_LANES(entry, raw_lanes)
    _ENT_SET_MASK(entry, consumed_lane_mask)
    return entry


def _make_adjudication(
    reporting_side: str,
    decision_preimage: bytes,
    counter: bytes,
    probability: float,
    detected: bool,
) -> FOWDetectionAdjudication:
    adj = _NEW_OBJ(FOWDetectionAdjudication)
    _ADJ_SET_SIDE(adj, reporting_side)
    _ADJ_SET_PRE(adj, decision_preimage)
    _ADJ_SET_CTR(adj, counter)
    _ADJ_SET_PROB(adj, probability)
    _ADJ_SET_DET(adj, detected)
    return adj


# Row tuple layout for lazy committed interval records:
# (counter, reporting_side, decision_preimage, raw_lanes, consumed_lane_mask, probability, detected)
_LazyIntervalRow = tuple[bytes, str, bytes, tuple[int, int, int, int], int, float, bool]


class _LazyIndexedEntries(Sequence[FOWIndexedEntry]):
    """Immutable on-demand sequence of ``FOWIndexedEntry`` backed by sorted raw rows."""

    __slots__ = ("_cached", "_rows")

    def __init__(self, rows: tuple[_LazyIntervalRow, ...]) -> None:
        self._rows = rows
        self._cached: tuple[FOWIndexedEntry, ...] | None = None

    def _materialize(self) -> tuple[FOWIndexedEntry, ...]:
        cached = self._cached
        if cached is None:
            cached = tuple(_make_entry(r[1], r[2], r[0], r[3], r[4]) for r in self._rows)
            self._cached = cached
        return cached

    def __len__(self) -> int:
        return len(self._rows)

    def __bool__(self) -> bool:
        return bool(self._rows)

    def __getitem__(self, index: int | slice) -> Any:
        if type(index) is int:
            cached = self._cached
            if cached is not None:
                return cached[index]
            r = self._rows[index]
            return _make_entry(r[1], r[2], r[0], r[3], r[4])
        return self._materialize()[index]

    def __iter__(self):
        return iter(self._materialize())

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LazyIndexedEntries):
            return self._materialize() == other._materialize()
        if isinstance(other, tuple):
            return self._materialize() == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._materialize())

    def __repr__(self) -> str:
        return repr(self._materialize())


class _LazyIndexedAdjudications(Sequence[FOWDetectionAdjudication]):
    """Immutable on-demand sequence of ``FOWDetectionAdjudication`` backed by sorted raw rows."""

    __slots__ = ("_cached", "_rows")

    def __init__(self, rows: tuple[_LazyIntervalRow, ...]) -> None:
        self._rows = rows
        self._cached: tuple[FOWDetectionAdjudication, ...] | None = None

    def _materialize(self) -> tuple[FOWDetectionAdjudication, ...]:
        cached = self._cached
        if cached is None:
            cached = tuple(_make_adjudication(r[1], r[2], r[0], r[5], r[6]) for r in self._rows)
            self._cached = cached
        return cached

    def __len__(self) -> int:
        return len(self._rows)

    def __bool__(self) -> bool:
        return bool(self._rows)

    def __getitem__(self, index: int | slice) -> Any:
        if type(index) is int:
            cached = self._cached
            if cached is not None:
                return cached[index]
            r = self._rows[index]
            return _make_adjudication(r[1], r[2], r[0], r[5], r[6])
        return self._materialize()[index]

    def __iter__(self):
        return iter(self._materialize())

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LazyIndexedAdjudications):
            return self._materialize() == other._materialize()
        if isinstance(other, tuple):
            return self._materialize() == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._materialize())

    def __repr__(self) -> str:
        return repr(self._materialize())


@dataclass(frozen=True, slots=True)
class FOWIndexedCommitPlan:
    """Owner-bound, fully prepared indexed-transcript publication."""

    record: FOWIndexedIntervalRecord
    _allocation: FOWIndexedAllocation
    _next_digest: bytes
    _owner_token: object


def _strict_uint(value: object, *, bits: int, label: str) -> int:
    if type(value) is not int:
        raise IndexedRNGValidationError(f"{label} must be a strict integer")
    maximum = (1 << bits) - 1
    if value < 0 or value > maximum:
        raise IndexedRNGValidationError(f"{label} must be in [0, {maximum}]")
    return value


def _strict_master_seed(value: object) -> int:
    if type(value) is not int or value < 0:
        raise IndexedRNGValidationError("master_seed must be a strict non-negative Python integer")
    return value


def _u8(value: int) -> bytes:
    return _strict_uint(value, bits=8, label="u8 value").to_bytes(1, "big")


def _u16(value: int) -> bytes:
    return _strict_uint(value, bits=16, label="u16 value").to_bytes(2, "big")


def _u32(value: int) -> bytes:
    return _strict_uint(value, bits=32, label="u32 value").to_bytes(4, "big")


def _u64(value: int) -> bytes:
    return _strict_uint(value, bits=64, label="u64 value").to_bytes(8, "big")


@functools.lru_cache(maxsize=16384)
def _cached_exact_text_bytes(value: str) -> bytes:
    encoded = value.encode("utf-8")
    length = len(encoded)
    if length > _MAX_U32:
        raise OverflowError
    return _PACK_U32(length) + encoded


def _text_bytes(value: object, *, label: str) -> bytes:
    if type(value) is not str or not value or value.strip() != value:
        raise IndexedRNGValidationError(f"{label} must be a non-empty, trimmed string")
    try:
        return _cached_exact_text_bytes(value)
    except UnicodeEncodeError as exc:
        raise IndexedRNGValidationError(f"{label} must be valid UTF-8 text") from exc
    except OverflowError as exc:
        raise IndexedRNGValidationError(f"{label} exceeds the u32 UTF-8 byte-length bound") from exc


def _handle_text_bytes(cache: dict[str, bytes], value: object, label: str) -> bytes:
    if type(value) is str:
        cached = cache.get(value)
        if cached is not None:
            return cached
        result = _text_bytes(value, label=label)
        cache[value] = result
        return result
    return _text_bytes(value, label=label)


def _canonical_reporting_sides(
    reporting_sides: Sequence[str],
) -> tuple[str, ...]:
    if isinstance(reporting_sides, (str, bytes)):
        raise IndexedRNGValidationError("reporting_sides must be an ordered side sequence")
    try:
        sides = tuple(reporting_sides)
    except TypeError as exc:
        raise IndexedRNGValidationError("reporting_sides must be an ordered side sequence") from exc
    if not sides:
        raise IndexedRNGValidationError("reporting_sides must contain the complete non-empty side set")
    if len(sides) > _MAX_U32:
        raise IndexedRNGValidationError("reporting_sides exceeds the u32 side-count bound")
    encoded: list[bytes] = []
    for index, side in enumerate(sides):
        value = _text_bytes(side, label=f"reporting_sides[{index}]")
        encoded.append(value[4:])
    if len(set(sides)) != len(sides):
        raise IndexedRNGValidationError("reporting_sides contains a duplicate")
    if encoded != sorted(encoded):
        raise IndexedRNGValidationError("reporting_sides must be in ascending UTF-8 byte order")
    return sides


def derive_indexed_fow_key(master_seed: int) -> tuple[bytes, bytes, bytes]:
    """Return the exact key, key preimage, and preimage digest."""
    seed = _strict_master_seed(master_seed)
    seed_size = max(1, (seed.bit_length() + 7) // 8)
    if seed_size > _MAX_U32:
        raise IndexedRNGValidationError("master_seed minimal byte representation exceeds u32")
    seed_bytes = seed.to_bytes(seed_size, "big")
    preimage = _KEY_DOMAIN + _u32(seed_size) + seed_bytes
    preimage_digest = hashlib.sha256(preimage).digest()
    return preimage_digest[:16], preimage, preimage_digest


def encode_fow_decision(identity: FOWDecisionIdentity) -> bytes:
    """Encode the exact non-tick decision preimage from the Phase 118 spec."""
    if type(identity) is not FOWDecisionIdentity:
        raise IndexedRNGValidationError("identity must be an exact FOWDecisionIdentity")
    engine_tick = identity.engine_tick
    if type(engine_tick) is not int or engine_tick < 0 or engine_tick > _MAX_U64:
        _strict_uint(engine_tick, bits=64, label="engine_tick")
    if type(identity.schema_version) is not int or identity.schema_version != INDEXED_FOW_SCHEMA_VERSION:
        raise IndexedRNGValidationError("identity schema_version is not supported")
    if identity.namespace != INDEXED_FOW_NAMESPACE:
        raise IndexedRNGValidationError("identity namespace is not supported")
    target_kind = identity.target_kind
    if type(target_kind) is not FOWTargetKind:
        raise IndexedRNGValidationError("target_kind must be an exact FOWTargetKind")
    source_index = identity.source_equipment_index
    if type(source_index) is not int or source_index < 0 or source_index > _MAX_U64:
        _strict_uint(source_index, bits=64, label="source_equipment_index")
    opp_ordinal = identity.opportunity_ordinal
    if type(opp_ordinal) is not int or opp_ordinal < 0 or opp_ordinal > _MAX_U32:
        _strict_uint(opp_ordinal, bits=32, label="opportunity_ordinal")
    return b"".join(
        (
            _DECISION_PREFIX,
            _text_bytes(identity.reporting_side, label="reporting_side"),
            _text_bytes(identity.observer_unit_id, label="observer_unit_id"),
            _PACK_U64(source_index),
            _text_bytes(identity.sensor_id, label="sensor_id"),
            _text_bytes(identity.modeled_role, label="modeled_role"),
            _TARGET_KIND_BYTES[target_kind],
            _text_bytes(identity.target_id, label="target_id"),
            _U32_ZERO if opp_ordinal == 0 else _PACK_U32(opp_ordinal),
        )
    )


def _fow_decision_identity_snapshot(
    identity: FOWDecisionIdentity,
) -> _FOWDecisionIdentitySnapshot:
    """Capture validated scalar values without retaining mutable namespace state."""
    return _FOWDecisionIdentitySnapshot(
        engine_tick=identity.engine_tick,
        reporting_side=identity.reporting_side,
        observer_unit_id=identity.observer_unit_id,
        source_equipment_index=identity.source_equipment_index,
        sensor_id=identity.sensor_id,
        modeled_role=identity.modeled_role,
        target_kind=identity.target_kind,
        target_id=identity.target_id,
        opportunity_ordinal=identity.opportunity_ordinal,
        schema_version=identity.schema_version,
        namespace_type=type(identity.namespace),
    )


def _fow_decision_identity_prefix_matches_snapshot(
    identity: FOWDecisionIdentity,
    snapshot: _FOWDecisionIdentitySnapshot,
) -> bool:
    """Check fields observed before the encoder's namespace comparison."""
    return not (
        type(identity.engine_tick) is not int
        or identity.engine_tick != snapshot.engine_tick
        or type(identity.schema_version) is not int
        or identity.schema_version != snapshot.schema_version
        or type(identity.namespace) is not snapshot.namespace_type
    )


def _fow_decision_identity_suffix_matches_snapshot(
    identity: FOWDecisionIdentity,
    snapshot: _FOWDecisionIdentitySnapshot,
) -> bool:
    """Check the remaining strict fields after namespace validation."""
    return (
        type(identity.target_kind) is FOWTargetKind
        and identity.target_kind is snapshot.target_kind
        and type(identity.reporting_side) is str
        and identity.reporting_side == snapshot.reporting_side
        and type(identity.observer_unit_id) is str
        and identity.observer_unit_id == snapshot.observer_unit_id
        and type(identity.source_equipment_index) is int
        and identity.source_equipment_index == snapshot.source_equipment_index
        and type(identity.sensor_id) is str
        and identity.sensor_id == snapshot.sensor_id
        and type(identity.modeled_role) is str
        and identity.modeled_role == snapshot.modeled_role
        and type(identity.target_id) is str
        and identity.target_id == snapshot.target_id
        and type(identity.opportunity_ordinal) is int
        and identity.opportunity_ordinal == snapshot.opportunity_ordinal
    )


def _fow_decision_identity_strict_fields_match_snapshot(
    identity: FOWDecisionIdentity,
    snapshot: _FOWDecisionIdentitySnapshot,
) -> bool:
    """Check all non-callback identity fields without observing namespace."""
    return _fow_decision_identity_prefix_matches_snapshot(
        identity,
        snapshot,
    ) and _fow_decision_identity_suffix_matches_snapshot(identity, snapshot)


def _fow_decision_identity_matches_snapshot(
    identity: FOWDecisionIdentity,
    snapshot: _FOWDecisionIdentitySnapshot,
) -> bool:
    """Compare one issued identity in encoder order without allocating."""
    if not _fow_decision_identity_prefix_matches_snapshot(identity, snapshot):
        return False
    namespace = identity.namespace
    try:
        if namespace != INDEXED_FOW_NAMESPACE:
            return False
    except Exception:  # An accepted comparator that now fails is tampering.
        return False
    return identity.namespace is namespace and _fow_decision_identity_strict_fields_match_snapshot(
        identity,
        snapshot,
    )


def raw_u64_to_uniform(raw: int) -> float:
    """Convert a raw unsigned lane to binary64 without a distribution API."""
    if type(raw) is int and 0 <= raw <= _MAX_U64:
        return (raw >> 11) * _INV_2_53
    value = _strict_uint(raw, bits=64, label="raw Philox lane")
    return (value >> 11) * _INV_2_53


def _strict_detection_probability(value: object) -> float:
    if type(value) is float and 0.0 <= value <= 1.0:
        return value
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= 1.0
    ):
        raise IndexedRNGValidationError(
            "detection probability must be finite in [0, 1]",
        )
    return float(value)


class _ReusablePhilox:
    """One reusable Philox bit generator with an exact counter reset."""

    __slots__ = (
        "_bit_generator",
        "_counter_mv",
        "_counter_words",
        "_key",
        "_key_int",
        "_key_words",
        "_raw",
        "_state_template",
        "_zero_buffer",
    )

    def __init__(self, key: bytes) -> None:
        if type(key) is not bytes or len(key) != 16:
            raise IndexedRNGValidationError("Philox key must be exactly 16 bytes")
        self._key = key
        self._key_int = int.from_bytes(key, "big")
        self._bit_generator = np.random.Philox(counter=0, key=self._key_int)
        self._raw = self._bit_generator.random_raw
        self._key_words = self._words(self._key_int, 2)
        self._zero_buffer = np.zeros(4, dtype=np.uint64)
        self._counter_words = np.empty(4, dtype=np.uint64)
        self._counter_mv = memoryview(self._counter_words).cast("B")
        self._state_template: dict[str, object] = {
            "bit_generator": "Philox",
            "state": {
                "counter": self._counter_words,
                "key": self._key_words,
            },
            "buffer": self._zero_buffer,
            "buffer_pos": 4,
            "has_uint32": 0,
            "uinteger": 0,
        }

    @staticmethod
    def _words(value: int, count: int) -> np.ndarray:
        return np.array(
            [(value >> (64 * index)) & _MASK_U64 for index in range(count)],
            dtype=np.uint64,
        )

    def _draw_block_unchecked(self, counter: bytes) -> tuple[int, int, int, int]:
        """Reset Philox state for an already-validated 32-byte counter."""
        w3, w2, w1, w0 = _UNPACK_4U64_BE(counter)
        _PACK_4U64_NATIVE(self._counter_mv, 0, w0, w1, w2, w3)
        self._bit_generator.state = self._state_template
        raw = self._raw
        return (raw(), raw(), raw(), raw())

    def draw_block(self, counter: bytes) -> tuple[int, int, int, int]:
        """Reset all mutable Philox state and return one raw 4x64 block."""
        if type(counter) is not bytes or len(counter) != 32:
            raise IndexedRNGValidationError("Philox counter must be exactly 32 bytes")
        return self._draw_block_unchecked(counter)

    def get_state(self) -> dict[str, object]:
        """Return the complete mutable bit-generator state for parity tests."""
        return deepcopy(self._bit_generator.state)


class FOWIndexedDecision:
    """Lane-disciplined access to one identity-addressed Philox block."""

    __slots__ = (
        "_adjudication",
        "_committed_cache",
        "_counter",
        "_decision_preimage",
        "_entry_cache",
        "_handle",
        "_identity",
        "_identity_snapshot",
        "_mask",
        "_raw_lanes",
        "_reporting_side",
    )

    def __init__(
        self,
        handle: FOWIndexedSideHandle,
        identity: FOWDecisionIdentity,
        identity_snapshot: _FOWDecisionIdentitySnapshot | tuple[object, ...],
        entry: FOWIndexedEntry | None = None,
        *,
        reporting_side: str | None = None,
        decision_preimage: bytes | None = None,
        counter: bytes | None = None,
        raw_lanes: tuple[int, int, int, int] | None = None,
    ) -> None:
        self._handle = handle
        self._identity = identity
        self._identity_snapshot = identity_snapshot
        if entry is not None:
            self._entry_cache: FOWIndexedEntry | None = entry
            self._reporting_side = entry.reporting_side
            self._decision_preimage = entry.decision_preimage
            self._counter = entry.counter
            self._raw_lanes = entry.raw_lanes
        else:
            assert reporting_side is not None
            assert decision_preimage is not None
            assert counter is not None
            assert raw_lanes is not None
            self._entry_cache = None
            self._reporting_side = reporting_side
            self._decision_preimage = decision_preimage
            self._counter = counter
            self._raw_lanes = raw_lanes
        self._mask = 0
        self._adjudication: FOWDetectionAdjudication | None = None
        self._committed_cache: FOWIndexedEntry | None = None

    @property
    def _entry(self) -> FOWIndexedEntry:
        entry = self._entry_cache
        if entry is None:
            entry = FOWIndexedEntry(
                reporting_side=self._reporting_side,
                decision_preimage=self._decision_preimage,
                counter=self._counter,
                raw_lanes=self._raw_lanes,
                consumed_lane_mask=0,
            )
            self._entry_cache = entry
        return entry

    @property
    def counter(self) -> bytes:
        """Return the exact 256-bit counter bytes."""
        return self._counter

    @property
    def raw_lanes(self) -> tuple[int, int, int, int]:
        """Return all raw lanes for bounded evidence recording."""
        return self._raw_lanes

    @property
    def consumed_lane_mask(self) -> int:
        """Return the currently consumed lane mask (zero before detection)."""
        return self._mask

    def _issued_preimage(
        self,
        identity: FOWDecisionIdentity,
    ) -> bytes:
        """Return the preimage already validated for this exact identity."""
        handle = self._handle
        alloc = handle._allocation
        if (
            alloc._state == "active"
            and alloc._owner._active is alloc
            and not alloc._owner._poisoned
            and not handle._finished
            and identity is self._identity
        ):
            snap = self._identity_snapshot
            if type(snap) is tuple:
                ns = identity.namespace
                if (
                    type(identity.engine_tick) is int
                    and identity.engine_tick == snap[0]
                    and type(identity.schema_version) is int
                    and identity.schema_version == snap[9]
                    and type(ns) is str
                    and ns == INDEXED_FOW_NAMESPACE
                    and identity.target_kind is snap[6]
                    and type(identity.reporting_side) is str
                    and identity.reporting_side == snap[1]
                    and type(identity.observer_unit_id) is str
                    and identity.observer_unit_id == snap[2]
                    and type(identity.source_equipment_index) is int
                    and identity.source_equipment_index == snap[3]
                    and type(identity.sensor_id) is str
                    and identity.sensor_id == snap[4]
                    and type(identity.modeled_role) is str
                    and identity.modeled_role == snap[5]
                    and type(identity.target_id) is str
                    and identity.target_id == snap[7]
                    and type(identity.opportunity_ordinal) is int
                    and identity.opportunity_ordinal == snap[8]
                ):
                    return self._decision_preimage
        try:
            self._handle._require_open()
            if identity is not self._identity:
                raise IndexedRNGValidationError(
                    "indexed decision identity is not its issued identity",
                )
            snap = self._identity_snapshot
            if type(snap) is tuple:
                snap = _FOWDecisionIdentitySnapshot(
                    engine_tick=snap[0],  # type: ignore[arg-type]
                    reporting_side=snap[1],  # type: ignore[arg-type]
                    observer_unit_id=snap[2],  # type: ignore[arg-type]
                    source_equipment_index=snap[3],  # type: ignore[arg-type]
                    sensor_id=snap[4],  # type: ignore[arg-type]
                    modeled_role=snap[5],  # type: ignore[arg-type]
                    target_kind=snap[6],  # type: ignore[arg-type]
                    target_id=snap[7],  # type: ignore[arg-type]
                    opportunity_ordinal=snap[8],  # type: ignore[arg-type]
                    schema_version=snap[9],  # type: ignore[arg-type]
                    namespace_type=snap[10],  # type: ignore[arg-type]
                )
            if not _fow_decision_identity_matches_snapshot(
                identity,
                snap,
            ):
                raise IndexedRNGValidationError(
                    "indexed decision identity changed after issuance",
                )
            return self._decision_preimage
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            self._handle._allocation._poison()
            raise

    def detection_uniform(self, *, probability: float) -> float:
        """Consume lane zero and bind its exact modeled adjudication."""
        handle = self._handle
        alloc = handle._allocation
        if (
            alloc._state == "active"
            and alloc._owner._active is alloc
            and not alloc._owner._poisoned
            and not handle._finished
            and type(probability) is float
            and 0.0 <= probability <= 1.0
            and self._mask == 0
        ):
            self._mask = 1
            uniform = (self._raw_lanes[0] >> 11) * _INV_2_53
            self._adjudication = _make_adjudication(
                self._reporting_side,
                self._decision_preimage,
                self._counter,
                probability,
                uniform < probability,
            )
            return uniform
        try:
            modeled_probability = _strict_detection_probability(probability)
            uniform = self.consume_lane(FOWDecisionLane.DETECTION)
            self._adjudication = FOWDetectionAdjudication(
                reporting_side=self._reporting_side,
                decision_preimage=self._decision_preimage,
                counter=self._counter,
                probability=modeled_probability,
                detected=uniform < modeled_probability,
            )
            return uniform
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            self._handle._allocation._poison()
            raise

    @property
    def detection_succeeded(self) -> bool:
        """Return the bound lane-zero outcome after detection adjudication."""
        if self._adjudication is None:
            raise IndexedRNGLifecycleError(
                "detection outcome is unavailable before lane-zero adjudication",
            )
        return self._adjudication.detected

    def identification_uniform(self, *, detection_succeeded: bool) -> float:
        """Consume lane one after a successful detection only."""
        handle = self._handle
        alloc = handle._allocation
        if (
            alloc._state == "active"
            and alloc._owner._active is alloc
            and not alloc._owner._poisoned
            and not handle._finished
            and detection_succeeded is True
            and self._mask == 1
        ):
            adj = self._adjudication
            if adj is not None and adj.detected:
                self._mask = 3
                return (self._raw_lanes[1] >> 11) * _INV_2_53
        return self.consume_lane(
            FOWDecisionLane.IDENTIFICATION,
            detection_succeeded=detection_succeeded,
        )

    def consume_lane(
        self,
        lane: FOWDecisionLane,
        *,
        detection_succeeded: bool = False,
    ) -> float:
        """Consume a typed lane while enforcing the detection-first contract."""
        try:
            self._handle._require_open()
            if type(lane) is not FOWDecisionLane:
                raise IndexedRNGValidationError("lane must be an exact FOWDecisionLane")
            if type(detection_succeeded) is not bool:
                raise IndexedRNGValidationError("detection_succeeded must be a strict boolean")
            if lane is FOWDecisionLane.DETECTION:
                if detection_succeeded:
                    raise IndexedRNGValidationError("detection lane does not accept a success assertion")
                if self._mask != 0:
                    raise IndexedRNGLifecycleError("detection lane was already consumed")
                self._mask = 1
                return raw_u64_to_uniform(self._raw_lanes[0])
            if self._mask & 1 == 0:
                raise IndexedRNGLifecycleError("identification lane requires detection first")
            if not detection_succeeded:
                raise IndexedRNGLifecycleError("identification lane requires a successful detection")
            if self._adjudication is None or not self._adjudication.detected:
                raise IndexedRNGLifecycleError(
                    "identification lane disagrees with the indexed detection adjudication",
                )
            if self._mask & 2:
                raise IndexedRNGLifecycleError("identification lane was already consumed")
            self._mask |= 2
            return raw_u64_to_uniform(self._raw_lanes[1])
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            self._handle._allocation._poison()
            raise

    def _committed_entry(self) -> FOWIndexedEntry:
        mask = self._mask
        if mask != 1 and mask != 3:
            raise IndexedRNGLifecycleError("every issued block must consume the detection lane")
        if self._adjudication is None:
            raise IndexedRNGLifecycleError(
                "every issued block must retain its detection adjudication",
            )
        cached = self._committed_cache
        if (
            cached is not None
            and cached.consumed_lane_mask == mask
            and cached.counter is self._counter
            and cached.decision_preimage is self._decision_preimage
            and cached.raw_lanes is self._raw_lanes
            and cached.reporting_side is self._reporting_side
        ):
            return cached
        committed = FOWIndexedEntry(
            reporting_side=self._reporting_side,
            decision_preimage=self._decision_preimage,
            counter=self._counter,
            raw_lanes=self._raw_lanes,
            consumed_lane_mask=mask,
        )
        self._committed_cache = committed
        return committed

    def _committed_adjudication(self) -> FOWDetectionAdjudication:
        mask = self._mask
        if mask != 1 and mask != 3:
            raise IndexedRNGLifecycleError("every issued block must consume the detection lane")
        adjudication = self._adjudication
        if adjudication is None:
            raise IndexedRNGLifecycleError(
                "every issued block must retain its detection adjudication",
            )
        return adjudication


class FOWIndexedSideHandle:
    """One manager/module/tick/side-bound transactional Philox owner."""

    __slots__ = (
        "_allocation",
        "_attachment_prefix_cache",
        "_decisions",
        "_engine_tick",
        "_finished",
        "_last_kind",
        "_last_obs",
        "_last_prefix",
        "_last_role",
        "_last_sen",
        "_last_src",
        "_missed_append",
        "_missed_detections",
        "_owner",
        "_philox",
        "_philox_bg",
        "_philox_mv",
        "_philox_raw",
        "_philox_tpl",
        "_side",
        "_side_bytes",
        "_side_preimages",
        "_side_preimages_get",
        "_target_u32zero_cache",
        "_target_u32zero_get",
        "_text_cache",
        "_tick_bytes",
    )

    def __init__(
        self,
        allocation: FOWIndexedAllocation,
        side: str,
        key: bytes,
    ) -> None:
        self._allocation = allocation
        self._owner = allocation._owner
        self._engine_tick = allocation.engine_tick
        self._side = side
        philox = _ReusablePhilox(key)
        self._philox = philox
        self._philox_mv = philox._counter_mv
        self._philox_bg = philox._bit_generator
        self._philox_tpl = philox._state_template
        self._philox_raw = philox._raw
        self._decisions: list[FOWIndexedDecision] = []
        self._missed_detections: list[_LazyIntervalRow] = []
        self._missed_append = self._missed_detections.append
        self._finished = False
        self._tick_bytes = _PACK_U64(allocation.engine_tick)
        side_bytes = _text_bytes(side, label="reporting_side")
        self._side_bytes = side_bytes
        self._text_cache: dict[str, bytes] = {side: side_bytes}
        self._target_u32zero_cache: dict[str, bytes] = {}
        self._target_u32zero_get = self._target_u32zero_cache.get
        self._attachment_prefix_cache: dict[tuple[str, int, str, str, FOWTargetKind], bytes] = {}
        self._side_preimages: dict[bytes, bytes] = {}
        self._side_preimages_get = self._side_preimages.get
        self._last_obs: str | None = None
        self._last_src: int = -1
        self._last_sen: str | None = None
        self._last_role: str | None = None
        self._last_kind: FOWTargetKind | None = None
        self._last_prefix: bytes = b""

    @property
    def reporting_side(self) -> str:
        return self._side

    @property
    def engine_tick(self) -> int:
        return self._allocation.engine_tick

    def _require_open(self) -> None:
        self._allocation._require_active()
        if self._finished:
            raise IndexedRNGLifecycleError(f"indexed side handle {self._side!r} was already completed")

    def _encode_exact_namespace_identity(
        self,
        identity: FOWDecisionIdentity,
    ) -> bytes:
        engine_tick = identity.engine_tick
        if type(engine_tick) is not int or engine_tick < 0 or engine_tick > _MAX_U64:
            _strict_uint(engine_tick, bits=64, label="engine_tick")
        if type(identity.schema_version) is not int or identity.schema_version != INDEXED_FOW_SCHEMA_VERSION:
            raise IndexedRNGValidationError("identity schema_version is not supported")
        if identity.namespace != INDEXED_FOW_NAMESPACE:
            raise IndexedRNGValidationError("identity namespace is not supported")
        target_kind = identity.target_kind
        if type(target_kind) is not FOWTargetKind:
            raise IndexedRNGValidationError("target_kind must be an exact FOWTargetKind")
        source_index = identity.source_equipment_index
        if type(source_index) is not int or source_index < 0 or source_index > _MAX_U64:
            _strict_uint(source_index, bits=64, label="source_equipment_index")
        opp_ordinal = identity.opportunity_ordinal
        if type(opp_ordinal) is not int or opp_ordinal < 0 or opp_ordinal > _MAX_U32:
            _strict_uint(opp_ordinal, bits=32, label="opportunity_ordinal")

        reporting_side = identity.reporting_side
        observer_unit_id = identity.observer_unit_id
        sensor_id = identity.sensor_id
        modeled_role = identity.modeled_role
        target_id = identity.target_id
        cache = self._text_cache
        cache_get = cache.get

        if (
            type(reporting_side) is str
            and reporting_side == self._side
            and type(observer_unit_id) is str
            and type(sensor_id) is str
            and type(modeled_role) is str
            and type(target_id) is str
        ):
            prefix_key = (observer_unit_id, source_index, sensor_id, modeled_role, target_kind)
            prefix = self._attachment_prefix_cache.get(prefix_key)
            if prefix is None:
                obs_b = cache_get(observer_unit_id)
                if obs_b is None:
                    obs_b = _text_bytes(observer_unit_id, label="observer_unit_id")
                    cache[observer_unit_id] = obs_b
                sen_b = cache_get(sensor_id)
                if sen_b is None:
                    sen_b = _text_bytes(sensor_id, label="sensor_id")
                    cache[sensor_id] = sen_b
                role_b = cache_get(modeled_role)
                if role_b is None:
                    role_b = _text_bytes(modeled_role, label="modeled_role")
                    cache[modeled_role] = role_b
                prefix = (
                    _DECISION_PREFIX
                    + self._side_bytes
                    + obs_b
                    + _PACK_U64(source_index)
                    + sen_b
                    + role_b
                    + _TARGET_KIND_BYTES[target_kind]
                )
                self._attachment_prefix_cache[prefix_key] = prefix
            tgt_b = cache_get(target_id)
            if tgt_b is None:
                tgt_b = _text_bytes(target_id, label="target_id")
                cache[target_id] = tgt_b
            return prefix + tgt_b + (_U32_ZERO if opp_ordinal == 0 else _PACK_U32(opp_ordinal))

        return b"".join(
            (
                _DECISION_PREFIX,
                _handle_text_bytes(cache, reporting_side, "reporting_side"),
                _handle_text_bytes(cache, observer_unit_id, "observer_unit_id"),
                _PACK_U64(source_index),
                _handle_text_bytes(cache, sensor_id, "sensor_id"),
                _handle_text_bytes(cache, modeled_role, "modeled_role"),
                _TARGET_KIND_BYTES[target_kind],
                _handle_text_bytes(cache, target_id, "target_id"),
                _U32_ZERO if opp_ordinal == 0 else _PACK_U32(opp_ordinal),
            )
        )

    def issue(self, identity: FOWDecisionIdentity) -> FOWIndexedDecision:
        """Issue one unique block for a complete, handle-bound identity."""
        alloc = self._allocation
        owner = self._owner
        if (
            alloc._state == "active"
            and owner._active is alloc
            and not owner._poisoned
            and not self._finished
            and type(identity) is FOWDecisionIdentity
        ):
            engine_tick = identity.engine_tick
            schema_version = identity.schema_version
            issued_namespace = identity.namespace
            target_kind = identity.target_kind
            source_index = identity.source_equipment_index
            opp_ordinal = identity.opportunity_ordinal
            reporting_side = identity.reporting_side
            observer_unit_id = identity.observer_unit_id
            sensor_id = identity.sensor_id
            modeled_role = identity.modeled_role
            target_id = identity.target_id
            if (
                type(engine_tick) is int
                and engine_tick == self._engine_tick
                and type(schema_version) is int
                and schema_version == INDEXED_FOW_SCHEMA_VERSION
                and type(issued_namespace) is str
                and issued_namespace == INDEXED_FOW_NAMESPACE
                and type(target_kind) is FOWTargetKind
                and type(source_index) is int
                and 0 <= source_index <= _MAX_U64
                and type(opp_ordinal) is int
                and 0 <= opp_ordinal <= _MAX_U32
                and type(reporting_side) is str
                and reporting_side == self._side
                and type(observer_unit_id) is str
                and type(sensor_id) is str
                and type(modeled_role) is str
                and type(target_id) is str
            ):
                try:
                    if (
                        observer_unit_id is self._last_obs
                        and source_index == self._last_src
                        and sensor_id is self._last_sen
                        and modeled_role is self._last_role
                        and target_kind is self._last_kind
                    ):
                        prefix = self._last_prefix
                    else:
                        prefix_key = (observer_unit_id, source_index, sensor_id, modeled_role, target_kind)
                        prefix = self._attachment_prefix_cache.get(prefix_key)
                        if prefix is None:
                            text_cache = self._text_cache
                            obs_b = text_cache.get(observer_unit_id)
                            if obs_b is None:
                                obs_b = _text_bytes(observer_unit_id, label="observer_unit_id")
                                text_cache[observer_unit_id] = obs_b
                            sen_b = text_cache.get(sensor_id)
                            if sen_b is None:
                                sen_b = _text_bytes(sensor_id, label="sensor_id")
                                text_cache[sensor_id] = sen_b
                            role_b = text_cache.get(modeled_role)
                            if role_b is None:
                                role_b = _text_bytes(modeled_role, label="modeled_role")
                                text_cache[modeled_role] = role_b
                            prefix = (
                                _DECISION_PREFIX
                                + self._side_bytes
                                + obs_b
                                + _PACK_U64(source_index)
                                + sen_b
                                + role_b
                                + _TARGET_KIND_BYTES[target_kind]
                            )
                            self._attachment_prefix_cache[prefix_key] = prefix
                        self._last_obs = observer_unit_id
                        self._last_src = source_index
                        self._last_sen = sensor_id
                        self._last_role = modeled_role
                        self._last_kind = target_kind
                        self._last_prefix = prefix
                    if opp_ordinal == 0:
                        tgt_b0 = self._target_u32zero_cache.get(target_id)
                        if tgt_b0 is None:
                            text_cache = self._text_cache
                            tgt_b = text_cache.get(target_id)
                            if tgt_b is None:
                                tgt_b = _text_bytes(target_id, label="target_id")
                                text_cache[target_id] = tgt_b
                            tgt_b0 = tgt_b + _U32_ZERO
                            self._target_u32zero_cache[target_id] = tgt_b0
                        preimage = prefix + tgt_b0
                    else:
                        text_cache = self._text_cache
                        tgt_b = text_cache.get(target_id)
                        if tgt_b is None:
                            tgt_b = _text_bytes(target_id, label="target_id")
                            text_cache[target_id] = tgt_b
                        preimage = prefix + tgt_b + _PACK_U32(opp_ordinal)
                    if owner._decision_digest is _default_decision_digest:
                        digest = _SHA256(preimage).digest()[:24]
                        side_preimages = self._side_preimages
                        prior = side_preimages.get(digest)
                        if prior is None and alloc._preimages:
                            with alloc._lock:
                                prior = alloc._preimages.get(digest)
                        if prior is not None:
                            if prior == preimage:
                                raise IndexedRNGLifecycleError(
                                    "indexed decision identity was issued more than once",
                                )
                            raise IndexedRNGLifecycleError(
                                "distinct indexed decision preimages collided",
                            )
                        side_preimages[digest] = preimage
                        if alloc._state != "active" or owner._active is not alloc or owner._poisoned:
                            self._require_open()
                    else:
                        digest = alloc._register_preimage(preimage)
                    counter = digest + self._tick_bytes
                    raw_lanes = self._philox._draw_block_unchecked(counter)
                    snapshot_tuple = (
                        engine_tick,
                        reporting_side,
                        observer_unit_id,
                        source_index,
                        sensor_id,
                        modeled_role,
                        target_kind,
                        target_id,
                        opp_ordinal,
                        schema_version,
                        str,
                    )
                    decision = _NEW_OBJ(FOWIndexedDecision)
                    decision._handle = self
                    decision._identity = identity
                    decision._identity_snapshot = snapshot_tuple
                    decision._entry_cache = None
                    decision._reporting_side = self._side
                    decision._decision_preimage = preimage
                    decision._counter = counter
                    decision._raw_lanes = raw_lanes
                    decision._mask = 0
                    decision._adjudication = None
                    decision._committed_cache = None
                    self._decisions.append(decision)
                    return decision
                except (IndexedRNGLifecycleError, IndexedRNGValidationError):
                    alloc._poison()
                    raise

        try:
            self._require_open()
            if type(identity) is not FOWDecisionIdentity:
                raise IndexedRNGValidationError(
                    "identity must be an exact FOWDecisionIdentity",
                )
            identity_snapshot = _fow_decision_identity_snapshot(identity)
            issued_namespace = identity.namespace
            if type(issued_namespace) is str:
                preimage = self._encode_exact_namespace_identity(identity)
            else:
                preimage = encode_fow_decision(identity)
                if identity.namespace is not issued_namespace or not _fow_decision_identity_strict_fields_match_snapshot(
                    identity,
                    identity_snapshot,
                ):
                    raise IndexedRNGValidationError(
                        "indexed decision identity changed during issuance",
                    )
            if identity.engine_tick != self.engine_tick:
                raise IndexedRNGValidationError("identity engine_tick disagrees with its allocation")
            if identity.reporting_side != self._side:
                raise IndexedRNGValidationError("identity reporting_side disagrees with its handle")
            digest = alloc._register_preimage(preimage)
            counter = digest + self._tick_bytes
            raw_lanes = self._philox._draw_block_unchecked(counter)
            decision = FOWIndexedDecision(
                self,
                identity,
                identity_snapshot,
                reporting_side=self._side,
                decision_preimage=preimage,
                counter=counter,
                raw_lanes=raw_lanes,
            )
            self._decisions.append(decision)
            return decision
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            alloc._poison()
            raise

    def _issue_and_adjudicate_fow_detection(
        self,
        observer_unit_id: str,
        source_equipment_index: int,
        sensor_id: str,
        modeled_role: str,
        target_kind: FOWTargetKind,
        target_id: str,
        probability: float,
    ) -> tuple[FOWDecisionIdentity, FOWIndexedDecision, float] | None:
        """Issue and adjudicate lane zero without allocating objects on a miss.

        Returns ``None`` on a missed detection (recording exact raw evidence
        for commit) or ``(decision_identity, decision, uniform)`` on a hit.
        Falls back to standard ``issue`` + ``detection_uniform`` on any
        non-canonical field or overridden digest hook.
        """
        alloc = self._allocation
        owner = self._owner
        t = type
        str_ = str
        if (
            alloc._state == "active"
            and owner._active is alloc
            and not owner._poisoned
            and not self._finished
            and owner._decision_digest is _default_decision_digest
            and t(probability) is float
            and 0.0 <= probability <= 1.0
            and t(source_equipment_index) is int
            and 0 <= source_equipment_index <= _MAX_U64
            and t(target_kind) is FOWTargetKind
            and t(observer_unit_id) is str_
            and t(sensor_id) is str_
            and t(modeled_role) is str_
            and t(target_id) is str_
        ):
            try:
                if (
                    observer_unit_id is self._last_obs
                    and source_equipment_index == self._last_src
                    and sensor_id is self._last_sen
                    and modeled_role is self._last_role
                    and target_kind is self._last_kind
                ):
                    prefix = self._last_prefix
                else:
                    prefix_key = (
                        observer_unit_id,
                        source_equipment_index,
                        sensor_id,
                        modeled_role,
                        target_kind,
                    )
                    prefix = self._attachment_prefix_cache.get(prefix_key)
                    if prefix is None:
                        text_cache = self._text_cache
                        obs_b = text_cache.get(observer_unit_id)
                        if obs_b is None:
                            obs_b = _text_bytes(observer_unit_id, label="observer_unit_id")
                            text_cache[observer_unit_id] = obs_b
                        sen_b = text_cache.get(sensor_id)
                        if sen_b is None:
                            sen_b = _text_bytes(sensor_id, label="sensor_id")
                            text_cache[sensor_id] = sen_b
                        role_b = text_cache.get(modeled_role)
                        if role_b is None:
                            role_b = _text_bytes(modeled_role, label="modeled_role")
                            text_cache[modeled_role] = role_b
                        prefix = (
                            _DECISION_PREFIX
                            + self._side_bytes
                            + obs_b
                            + _PACK_U64(source_equipment_index)
                            + sen_b
                            + role_b
                            + _TARGET_KIND_BYTES[target_kind]
                        )
                        self._attachment_prefix_cache[prefix_key] = prefix
                    self._last_obs = observer_unit_id
                    self._last_src = source_equipment_index
                    self._last_sen = sensor_id
                    self._last_role = modeled_role
                    self._last_kind = target_kind
                    self._last_prefix = prefix
                tgt_b0 = self._target_u32zero_get(target_id)
                if tgt_b0 is None:
                    text_cache = self._text_cache
                    tgt_b = text_cache.get(target_id)
                    if tgt_b is None:
                        tgt_b = _text_bytes(target_id, label="target_id")
                        text_cache[target_id] = tgt_b
                    tgt_b0 = tgt_b + _U32_ZERO
                    self._target_u32zero_cache[target_id] = tgt_b0
                preimage = prefix + tgt_b0
                digest = _SHA256(preimage).digest()[:24]
                prior = self._side_preimages_get(digest)
                if prior is None and alloc._preimages:
                    with alloc._lock:
                        prior = alloc._preimages.get(digest)
                if prior is not None:
                    if prior == preimage:
                        raise IndexedRNGLifecycleError(
                            "indexed decision identity was issued more than once",
                        )
                    raise IndexedRNGLifecycleError(
                        "distinct indexed decision preimages collided",
                    )
                self._side_preimages[digest] = preimage
                if owner._poisoned or alloc._state != "active" or owner._active is not alloc:
                    self._require_open()
                counter = digest + self._tick_bytes
                w3, w2, w1, w0 = _UNPACK_4U64_BE(counter)
                _PACK_4U64_NATIVE(self._philox_mv, 0, w0, w1, w2, w3)
                self._philox_bg.state = self._philox_tpl
                raw = self._philox_raw
                r0 = raw()
                raw_lanes = (r0, raw(), raw(), raw())
                uniform = (r0 >> 11) * _INV_2_53
                if not (uniform < probability):
                    self._missed_append((counter, self._side, preimage, raw_lanes, 1, probability, False))
                    return None
                engine_tick = self._engine_tick
                side = self._side
                decision_identity = _NEW_OBJ(FOWDecisionIdentity)
                _ID_SET_TICK(decision_identity, engine_tick)
                _ID_SET_SIDE(decision_identity, side)
                _ID_SET_OBS(decision_identity, observer_unit_id)
                _ID_SET_SRC(decision_identity, source_equipment_index)
                _ID_SET_SEN(decision_identity, sensor_id)
                _ID_SET_ROLE(decision_identity, modeled_role)
                _ID_SET_KIND(decision_identity, target_kind)
                _ID_SET_TGT(decision_identity, target_id)
                _ID_SET_OPP(decision_identity, 0)
                _ID_SET_VER(decision_identity, INDEXED_FOW_SCHEMA_VERSION)
                _ID_SET_NS(decision_identity, INDEXED_FOW_NAMESPACE)
                snapshot_tuple = (
                    engine_tick,
                    side,
                    observer_unit_id,
                    source_equipment_index,
                    sensor_id,
                    modeled_role,
                    target_kind,
                    target_id,
                    0,
                    INDEXED_FOW_SCHEMA_VERSION,
                    str_,
                )
                decision = _NEW_OBJ(FOWIndexedDecision)
                decision._handle = self
                decision._identity = decision_identity
                decision._identity_snapshot = snapshot_tuple
                decision._entry_cache = None
                decision._reporting_side = side
                decision._decision_preimage = preimage
                decision._counter = counter
                decision._raw_lanes = raw_lanes
                decision._mask = 1
                decision._adjudication = _make_adjudication(
                    side,
                    preimage,
                    counter,
                    probability,
                    True,
                )
                decision._committed_cache = None
                self._decisions.append(decision)
                return (decision_identity, decision, uniform)
            except (IndexedRNGLifecycleError, IndexedRNGValidationError):
                alloc._poison()
                raise

        decision_identity = FOWDecisionIdentity(
            engine_tick=self._engine_tick,
            reporting_side=self._side,
            observer_unit_id=observer_unit_id,
            source_equipment_index=source_equipment_index,
            sensor_id=sensor_id,
            modeled_role=modeled_role,
            target_kind=target_kind,
            target_id=target_id,
        )
        decision = self.issue(decision_identity)
        uniform = decision.detection_uniform(probability=probability)
        if not decision.detection_succeeded:
            return None
        return (decision_identity, decision, uniform)

    def _complete_counts(self) -> tuple[int, int]:
        """Freeze this side handle and return ``(total_entries, identification_lanes)``."""
        try:
            self._require_open()
            id_lanes = 0
            for decision in self._decisions:
                mask = decision._mask
                if mask != 1 and mask != 3:
                    raise IndexedRNGLifecycleError("every issued block must consume the detection lane")
                if decision._adjudication is None:
                    raise IndexedRNGLifecycleError(
                        "every issued block must retain its detection adjudication",
                    )
                if mask == 3:
                    id_lanes += 1
            self._finished = True
            return (len(self._decisions) + len(self._missed_detections), id_lanes)
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            self._allocation._poison()
            raise

    def complete(self) -> tuple[FOWIndexedEntry, ...]:
        """Freeze this side's validated entries for coordinator commit."""
        try:
            self._require_open()
            decisions = self._decisions
            entries: list[FOWIndexedEntry] = []
            append_entry = entries.append
            for decision in decisions:
                mask = decision._mask
                if mask != 1 and mask != 3:
                    raise IndexedRNGLifecycleError("every issued block must consume the detection lane")
                if decision._adjudication is None:
                    raise IndexedRNGLifecycleError(
                        "every issued block must retain its detection adjudication",
                    )
                cached = decision._committed_cache
                if (
                    cached is not None
                    and cached.consumed_lane_mask == mask
                    and cached.counter is decision._counter
                    and cached.decision_preimage is decision._decision_preimage
                    and cached.raw_lanes is decision._raw_lanes
                    and cached.reporting_side is decision._reporting_side
                ):
                    append_entry(cached)
                else:
                    committed = _make_entry(
                        decision._reporting_side,
                        decision._decision_preimage,
                        decision._counter,
                        decision._raw_lanes,
                        mask,
                    )
                    decision._committed_cache = committed
                    append_entry(committed)
            for m_row in self._missed_detections:
                append_entry(_make_entry(m_row[1], m_row[2], m_row[0], m_row[3], m_row[4]))
            self._finished = True
            return tuple(entries)
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            self._allocation._poison()
            raise

    def _entries(self) -> tuple[FOWIndexedEntry, ...]:
        if not self._finished:
            raise IndexedRNGLifecycleError(f"indexed side handle {self._side!r} is incomplete")
        entries = [decision._committed_entry() for decision in self._decisions]
        for m_row in self._missed_detections:
            entries.append(_make_entry(m_row[1], m_row[2], m_row[0], m_row[3], m_row[4]))
        return tuple(entries)

    def _adjudications(self) -> tuple[FOWDetectionAdjudication, ...]:
        if not self._finished:
            raise IndexedRNGLifecycleError(
                f"indexed side handle {self._side!r} is incomplete",
            )
        adjs = [decision._committed_adjudication() for decision in self._decisions]
        for m_row in self._missed_detections:
            adjs.append(_make_adjudication(m_row[1], m_row[2], m_row[0], m_row[5], m_row[6]))
        return tuple(adjs)


class FOWIndexedAllocation:
    """One complete all-side fog-of-war RNG transaction."""

    __slots__ = (
        "_acquired",
        "_lock",
        "_owner",
        "_preimages",
        "_state",
        "engine_tick",
        "module",
        "reporting_sides",
    )

    def __init__(
        self,
        owner: IndexedFOWRNG,
        *,
        module: ModuleId,
        engine_tick: int,
        reporting_sides: tuple[str, ...],
    ) -> None:
        self._owner = owner
        self.module = module
        self.engine_tick = engine_tick
        self.reporting_sides = reporting_sides
        self._state = "active"
        self._acquired: dict[str, FOWIndexedSideHandle] = {}
        self._preimages: dict[bytes, bytes] = {}
        self._lock = threading.RLock()

    def _require_active(self) -> None:
        if self._state != "active" or self._owner._active is not self:
            raise IndexedRNGLifecycleError(f"indexed allocation is not active (state={self._state})")
        if self._owner._poisoned:
            raise IndexedRNGLifecycleError("indexed RNG owner is poisoned")

    def acquire_side(self, reporting_side: str) -> FOWIndexedSideHandle:
        """Acquire exactly one independently reusable handle for a listed side."""
        try:
            with self._lock:
                self._require_active()
                _text_bytes(reporting_side, label="reporting_side")
                if reporting_side not in self.reporting_sides:
                    raise IndexedRNGValidationError("reporting side is not in the allocated complete side set")
                if reporting_side in self._acquired:
                    raise IndexedRNGLifecycleError(f"reporting side {reporting_side!r} was already acquired")
                handle = FOWIndexedSideHandle(
                    self,
                    reporting_side,
                    self._owner.key,
                )
                self._acquired[reporting_side] = handle
                return handle
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            self._poison()
            raise

    def _register_preimage(self, preimage: bytes) -> bytes:
        with self._lock:
            self._require_active()
            digest = self._owner._decision_digest(preimage)
            if type(digest) is not bytes or len(digest) != 24:
                raise IndexedRNGValidationError("decision digest must be exactly 24 bytes")
            prior = self._preimages.get(digest)
            if prior is None:
                for handle in self._acquired.values():
                    prior = handle._side_preimages.get(digest)
                    if prior is not None:
                        break
            if prior is not None:
                if prior == preimage:
                    raise IndexedRNGLifecycleError("indexed decision identity was issued more than once")
                raise IndexedRNGLifecycleError("distinct indexed decision preimages collided")
            self._preimages[digest] = preimage
            return digest

    def _poison(self) -> None:
        with self._lock:
            if self._state == "committed":
                return
            self._state = "poisoned"
            self._owner._mark_poisoned(self)

    def abort(self) -> None:
        """Abort this interval and make incomplete evidence fail closed."""
        self._poison()


class IndexedFOWRNG:
    """Persisted indexed key/transcript owner used by :class:`RNGManager`."""

    def __init__(
        self,
        master_seed: int,
        *,
        complete_from_tick_zero: bool = True,
    ) -> None:
        if type(complete_from_tick_zero) is not bool:
            raise IndexedRNGValidationError("complete_from_tick_zero must be a strict boolean")
        key, _preimage, preimage_digest = derive_indexed_fow_key(master_seed)
        self._master_seed = master_seed
        self.key = key
        self._key_preimage_digest = preimage_digest
        self._transcript_digest = hashlib.sha256(_TRANSCRIPT_INITIAL_DOMAIN).digest()
        self._committed_interval_count = 0
        self._committed_entry_count = 0
        self._complete_from_tick_zero = complete_from_tick_zero
        self._active: FOWIndexedAllocation | None = None
        self._prepared_commit: FOWIndexedCommitPlan | None = None
        self._commit_owner_token = object()
        self._poisoned = False

    _decision_digest = staticmethod(_default_decision_digest)

    @property
    def complete_from_tick_zero(self) -> bool:
        return self._complete_from_tick_zero

    @property
    def committed_interval_count(self) -> int:
        return self._committed_interval_count

    @property
    def committed_entry_count(self) -> int:
        return self._committed_entry_count

    @property
    def transcript_digest_hex(self) -> str:
        return self._transcript_digest.hex()

    def begin_interval(
        self,
        *,
        module: ModuleId,
        engine_tick: int,
        reporting_sides: Sequence[str],
    ) -> FOWIndexedAllocation:
        """Begin the sole supported module/tick/ordered-side allocation."""
        if self._poisoned:
            raise IndexedRNGLifecycleError("indexed RNG owner is poisoned")
        if self._active is not None:
            raise IndexedRNGLifecycleError("an indexed FOW allocation is already active")
        if type(module) is not ModuleId or module is not ModuleId.DETECTION:
            raise IndexedRNGValidationError("indexed FOW allocation requires ModuleId.DETECTION")
        tick = _strict_uint(engine_tick, bits=64, label="engine_tick")
        sides = _canonical_reporting_sides(reporting_sides)
        allocation = FOWIndexedAllocation(
            self,
            module=module,
            engine_tick=tick,
            reporting_sides=sides,
        )
        self._active = allocation
        return allocation

    def _mark_poisoned(self, allocation: FOWIndexedAllocation) -> None:
        if self._active is allocation:
            self._active = None
        self._prepared_commit = None
        self._poisoned = True

    def abort_interval(self, allocation: FOWIndexedAllocation) -> None:
        """Reject wrong ownership and poison an in-flight interval."""
        if type(allocation) is not FOWIndexedAllocation:
            raise IndexedRNGValidationError("allocation must be an exact FOWIndexedAllocation")
        if allocation._owner is not self:
            allocation._poison()
            raise IndexedRNGLifecycleError("indexed allocation belongs to a different RNG manager")
        allocation.abort()

    def prepare_interval_commit(
        self,
        allocation: FOWIndexedAllocation,
    ) -> FOWIndexedCommitPlan:
        """Validate and freeze a complete interval without publishing it."""
        if type(allocation) is not FOWIndexedAllocation:
            raise IndexedRNGValidationError("allocation must be an exact FOWIndexedAllocation")
        if allocation._owner is not self:
            allocation._poison()
            raise IndexedRNGLifecycleError("indexed allocation belongs to a different RNG manager")
        try:
            allocation._require_active()
            if self._prepared_commit is not None:
                raise IndexedRNGLifecycleError("indexed allocation already has a prepared commit")
            if allocation.module is not ModuleId.DETECTION:
                raise IndexedRNGValidationError("indexed allocation module binding changed")
            if tuple(allocation._acquired) != allocation.reporting_sides:
                raise IndexedRNGLifecycleError("indexed allocation is missing a complete ordered side union")

            # Verify cross-side preimage uniqueness for lock-free side-local registrations.
            merged_preimages = allocation._preimages
            active_side_maps: list[dict[bytes, bytes]] = []
            expected_total = len(merged_preimages)
            for side in allocation.reporting_sides:
                side_map = allocation._acquired[side]._side_preimages
                if side_map:
                    active_side_maps.append(side_map)
                    expected_total += len(side_map)
            if active_side_maps:
                has_overlap = False
                if len(active_side_maps) == 2 and not merged_preimages:
                    has_overlap = not active_side_maps[0].keys().isdisjoint(active_side_maps[1])
                elif len(active_side_maps) > 1 or merged_preimages:
                    combined = dict(merged_preimages)
                    for side_map in active_side_maps:
                        combined.update(side_map)
                    has_overlap = len(combined) != expected_total
                if has_overlap:
                    seen = dict(merged_preimages)
                    for side_map in active_side_maps:
                        for dig, pre in side_map.items():
                            prior = seen.get(dig)
                            if prior is not None:
                                if prior == pre:
                                    raise IndexedRNGLifecycleError(
                                        "indexed decision identity was issued more than once",
                                    )
                                raise IndexedRNGLifecycleError(
                                    "distinct indexed decision preimages collided",
                                )
                            seen[dig] = pre

            any_missed = any(
                allocation._acquired[side]._missed_detections for side in allocation.reporting_sides
            )
            inv_2_53 = _INV_2_53
            max_u64 = _MAX_U64
            mask_get = _MASK_BYTES.get
            side_text_map = {
                side: _text_bytes(side, label="reporting_side")
                for side in allocation.reporting_sides
            }

            if any_missed:
                all_rows: list[_LazyIntervalRow] = []
                side_record_chunks: list[bytes] = []
                append_chunk = side_record_chunks.append
                mask1 = _MASK_BYTES[1]
                mask3 = _MASK_BYTES[3]
                side_uniform_all = True
                for side in allocation.reporting_sides:
                    handle = allocation._acquired[side]
                    if not handle._finished:
                        raise IndexedRNGLifecycleError(f"indexed side handle {side!r} is incomplete")
                    decisions = handle._decisions
                    missed = handle._missed_detections
                    if not decisions and not missed:
                        continue
                    side_rows: list[_LazyIntervalRow] = []
                    append_row = side_rows.append
                    for decision in decisions:
                        mask = decision._mask
                        if mask != 1 and mask != 3:
                            raise IndexedRNGLifecycleError("every issued block must consume the detection lane")
                        adjudication = decision._adjudication
                        if adjudication is None:
                            raise IndexedRNGLifecycleError(
                                "every issued block must retain its detection adjudication",
                            )
                        d_counter = decision._counter
                        d_preimage = decision._decision_preimage
                        d_raw_lanes = decision._raw_lanes
                        d_side = decision._reporting_side
                        if (
                            d_side != side
                            or adjudication.reporting_side != d_side
                            or adjudication.decision_preimage != d_preimage
                            or adjudication.counter != d_counter
                            or type(d_counter) is not bytes
                            or len(d_counter) != 32
                            or type(d_preimage) is not bytes
                            or not d_preimage
                            or type(d_raw_lanes) is not tuple
                            or len(d_raw_lanes) != 4
                        ):
                            side_uniform_all = False
                            break
                        dl0, dl1, dl2, dl3 = d_raw_lanes
                        if not (
                            type(dl0) is int
                            and 0 <= dl0 <= max_u64
                            and type(dl1) is int
                            and 0 <= dl1 <= max_u64
                            and type(dl2) is int
                            and 0 <= dl2 <= max_u64
                            and type(dl3) is int
                            and 0 <= dl3 <= max_u64
                        ):
                            side_uniform_all = False
                            break
                        prob = adjudication.probability
                        if type(prob) is float and 0.0 <= prob <= 1.0:
                            probability = prob
                        else:
                            probability = _strict_detection_probability(prob)
                        uniform0 = (dl0 >> 11) * inv_2_53
                        expected_detected = uniform0 < probability
                        adj_detected = adjudication.detected
                        if type(adj_detected) is not bool or adj_detected is not expected_detected:
                            raise IndexedRNGLifecycleError(
                                "indexed detection adjudication disagrees with lane zero",
                            )
                        if mask == 3 and not adj_detected:
                            raise IndexedRNGLifecycleError(
                                "indexed identification consumption requires detection success",
                            )
                        if type(mask) is not int or mask_get(mask) is None:
                            raise IndexedRNGLifecycleError("indexed entry has an invalid consumed-lane mask")
                        append_row((d_counter, d_side, d_preimage, d_raw_lanes, mask, probability, adj_detected))
                    if not side_uniform_all:
                        break
                    for m_row in missed:
                        if type(m_row) is not tuple or len(m_row) != 7:
                            raise IndexedRNGLifecycleError(
                                "missed indexed detection row has invalid structure",
                            )
                        m_counter, m_side, m_preimage, m_raw_lanes, m_mask, m_prob, m_detected = m_row
                        if (
                            m_side != side
                            or m_mask != 1
                            or m_detected is not False
                            or type(m_counter) is not bytes
                            or len(m_counter) != 32
                            or type(m_preimage) is not bytes
                            or not m_preimage
                            or type(m_raw_lanes) is not tuple
                            or len(m_raw_lanes) != 4
                        ):
                            side_uniform_all = False
                            break
                        ml0, ml1, ml2, ml3 = m_raw_lanes
                        if not (
                            type(ml0) is int
                            and 0 <= ml0 <= max_u64
                            and type(ml1) is int
                            and 0 <= ml1 <= max_u64
                            and type(ml2) is int
                            and 0 <= ml2 <= max_u64
                            and type(ml3) is int
                            and 0 <= ml3 <= max_u64
                        ):
                            side_uniform_all = False
                            break
                        if not (type(m_prob) is float and 0.0 <= m_prob <= 1.0):
                            _strict_detection_probability(m_prob)
                        uniform0 = (ml0 >> 11) * inv_2_53
                        if uniform0 < m_prob:
                            raise IndexedRNGLifecycleError(
                                "indexed detection adjudication disagrees with lane zero",
                            )
                    if not side_uniform_all:
                        break
                    side_rows.extend(missed)
                    side_rows.sort(key=_GET_FIRST)
                    all_rows.extend(side_rows)
                    cur_side_b = side_text_map[side]
                    for row in side_rows:
                        append_chunk(cur_side_b + row[0] + (mask1 if row[4] == 1 else mask3))

                if side_uniform_all:
                    total_entries = len(all_rows)
                    if total_entries > max_u64:
                        raise IndexedRNGValidationError("indexed interval entry count exceeds u64")
                    if self._committed_interval_count == max_u64:
                        raise IndexedRNGValidationError("indexed transcript interval count exceeds u64")
                    if self._committed_entry_count > max_u64 - total_entries:
                        raise IndexedRNGValidationError("indexed transcript entry count exceeds u64")
                    record_parts = [
                        _TRANSCRIPT_RECORD_DOMAIN,
                        _u16(INDEXED_FOW_SCHEMA_VERSION),
                        _PACK_U64(allocation.engine_tick),
                        _PACK_U32(len(allocation.reporting_sides)),
                    ]
                    record_parts.extend(side_text_map[s] for s in allocation.reporting_sides)
                    record_parts.append(_PACK_U64(total_entries))
                    record_parts.extend(side_record_chunks)
                    record = b"".join(record_parts)
                    if len(record) > max_u64:
                        raise IndexedRNGValidationError("indexed transcript record exceeds u64")
                    previous_digest = self._transcript_digest
                    next_digest = _SHA256(
                        _TRANSCRIPT_FOLD_DOMAIN + previous_digest + _u64(len(record)) + record
                    ).digest()
                    frozen_rows = tuple(all_rows)
                    prepared_record = FOWIndexedIntervalRecord(
                        engine_tick=allocation.engine_tick,
                        reporting_sides=allocation.reporting_sides,
                        entries=_LazyIndexedEntries(frozen_rows) if frozen_rows else (),
                        adjudications=_LazyIndexedAdjudications(frozen_rows) if frozen_rows else (),
                        record_bytes=record,
                        previous_digest_hex=previous_digest.hex(),
                        transcript_digest_hex=next_digest.hex(),
                        committed_interval_count=self._committed_interval_count + 1,
                        committed_entry_count=(self._committed_entry_count + total_entries),
                        complete_from_tick_zero=self._complete_from_tick_zero,
                    )
                    plan = FOWIndexedCommitPlan(
                        record=prepared_record,
                        _allocation=allocation,
                        _next_digest=next_digest,
                        _owner_token=self._commit_owner_token,
                    )
                    self._prepared_commit = plan
                    allocation._state = "prepared"
                    return plan

            per_side_entries: list[FOWIndexedEntry] = []
            per_side_adjudications: list[FOWDetectionAdjudication] = []
            need_global_sort = False
            for side in allocation.reporting_sides:
                handle = allocation._acquired[side]
                if not handle._finished:
                    raise IndexedRNGLifecycleError(f"indexed side handle {side!r} is incomplete")
                decisions = handle._decisions
                missed = handle._missed_detections
                if not decisions and not missed:
                    continue
                side_pairs: list[tuple[bytes, FOWIndexedEntry, FOWDetectionAdjudication]] = []
                append_pair = side_pairs.append
                side_uniform = True
                for decision in decisions:
                    mask = decision._mask
                    if mask != 1 and mask != 3:
                        raise IndexedRNGLifecycleError("every issued block must consume the detection lane")
                    adjudication = decision._adjudication
                    if adjudication is None:
                        raise IndexedRNGLifecycleError(
                            "every issued block must retain its detection adjudication",
                        )
                    cached = decision._committed_cache
                    d_counter = decision._counter
                    d_preimage = decision._decision_preimage
                    d_raw_lanes = decision._raw_lanes
                    d_side = decision._reporting_side
                    if (
                        cached is not None
                        and cached.consumed_lane_mask == mask
                        and cached.counter is d_counter
                        and cached.decision_preimage is d_preimage
                        and cached.raw_lanes is d_raw_lanes
                        and cached.reporting_side is d_side
                    ):
                        entry = cached
                    else:
                        entry = _make_entry(d_side, d_preimage, d_counter, d_raw_lanes, mask)
                        decision._committed_cache = entry
                    if (
                        entry.reporting_side != side
                        or adjudication.reporting_side != side
                        or adjudication.counter != entry.counter
                    ):
                        side_uniform = False
                    append_pair((entry.counter, entry, adjudication))
                for m_row in missed:
                    if type(m_row) is not tuple or len(m_row) != 7:
                        raise IndexedRNGLifecycleError(
                            "missed indexed detection row has invalid structure",
                        )
                    m_counter, m_side, m_preimage, m_raw_lanes, m_mask, m_prob, m_detected = m_row
                    if m_side != side:
                        raise IndexedRNGLifecycleError(
                            "missed indexed detection side disagrees with its handle",
                        )
                    if (
                        type(m_counter) is not bytes
                        or len(m_counter) != 32
                        or type(m_preimage) is not bytes
                        or not m_preimage
                        or type(m_raw_lanes) is not tuple
                        or len(m_raw_lanes) != 4
                        or not all(type(lane) is int and 0 <= lane <= max_u64 for lane in m_raw_lanes)
                    ):
                        raise IndexedRNGValidationError(
                            "missed indexed detection row has invalid counter, preimage, or lanes",
                        )
                    if m_mask != 1 or m_detected is not False:
                        side_uniform = False
                    entry = _make_entry(m_side, m_preimage, m_counter, m_raw_lanes, m_mask)
                    adj = _make_adjudication(m_side, m_preimage, m_counter, m_prob, m_detected)
                    append_pair((m_counter, entry, adj))
                if side_uniform:
                    side_pairs.sort(key=_GET_FIRST)
                    per_side_entries.extend(pair[1] for pair in side_pairs)
                    per_side_adjudications.extend(pair[2] for pair in side_pairs)
                else:
                    need_global_sort = True
                    per_side_entries.extend(pair[1] for pair in side_pairs)
                    per_side_adjudications.extend(pair[2] for pair in side_pairs)

            if need_global_sort:
                per_side_entries.sort(
                    key=lambda entry: (
                        entry.reporting_side.encode("utf-8"),
                        entry.counter,
                    ),
                )
                per_side_adjudications.sort(
                    key=lambda adjudication: (
                        adjudication.reporting_side.encode("utf-8"),
                        adjudication.counter,
                    ),
                )
            entries = tuple(per_side_entries)
            adjudications = tuple(per_side_adjudications)
            if len(adjudications) != len(entries):
                raise IndexedRNGLifecycleError(
                    "indexed entries and detection adjudications differ in count",
                )
            if len(entries) > max_u64:
                raise IndexedRNGValidationError("indexed interval entry count exceeds u64")
            if self._committed_interval_count == max_u64:
                raise IndexedRNGValidationError("indexed transcript interval count exceeds u64")
            if self._committed_entry_count > max_u64 - len(entries):
                raise IndexedRNGValidationError("indexed transcript entry count exceeds u64")

            record_parts = [
                _TRANSCRIPT_RECORD_DOMAIN,
                _u16(INDEXED_FOW_SCHEMA_VERSION),
                _PACK_U64(allocation.engine_tick),
                _PACK_U32(len(allocation.reporting_sides)),
            ]
            record_parts.extend(side_text_map[side] for side in allocation.reporting_sides)
            record_parts.append(_PACK_U64(len(entries)))
            append_part = record_parts.append
            side_get = side_text_map.get
            for entry, adjudication in zip(entries, adjudications, strict=True):
                e_side = entry.reporting_side
                e_counter = entry.counter
                if (
                    adjudication.reporting_side != e_side
                    or adjudication.decision_preimage != entry.decision_preimage
                    or adjudication.counter != e_counter
                ):
                    raise IndexedRNGLifecycleError(
                        "indexed entry and detection adjudication identities differ",
                    )
                prob = adjudication.probability
                if type(prob) is float and 0.0 <= prob <= 1.0:
                    probability = prob
                else:
                    probability = _strict_detection_probability(prob)
                lane0 = entry.raw_lanes[0]
                if type(lane0) is int and 0 <= lane0 <= max_u64:
                    uniform0 = (lane0 >> 11) * inv_2_53
                else:
                    uniform0 = raw_u64_to_uniform(lane0)
                expected_detected = uniform0 < probability
                adj_detected = adjudication.detected
                if type(adj_detected) is not bool or adj_detected is not expected_detected:
                    raise IndexedRNGLifecycleError(
                        "indexed detection adjudication disagrees with lane zero",
                    )
                e_mask = entry.consumed_lane_mask
                if e_mask == 3 and not adj_detected:
                    raise IndexedRNGLifecycleError(
                        "indexed identification consumption requires detection success",
                    )
                mask_byte = mask_get(e_mask)
                if mask_byte is None or type(e_mask) is not int:
                    raise IndexedRNGLifecycleError("indexed entry has an invalid consumed-lane mask")
                side_bytes = side_get(e_side) if type(e_side) is str else None
                if side_bytes is None:
                    side_bytes = _text_bytes(
                        e_side,
                        label="entry reporting_side",
                    )
                append_part(side_bytes + e_counter + mask_byte)
            record = b"".join(record_parts)
            if len(record) > _MAX_U64:
                raise IndexedRNGValidationError("indexed transcript record exceeds u64")
            previous_digest = self._transcript_digest
            next_digest = _SHA256(
                _TRANSCRIPT_FOLD_DOMAIN + previous_digest + _u64(len(record)) + record
            ).digest()
            prepared_record = FOWIndexedIntervalRecord(
                engine_tick=allocation.engine_tick,
                reporting_sides=allocation.reporting_sides,
                entries=entries,
                adjudications=adjudications,
                record_bytes=record,
                previous_digest_hex=previous_digest.hex(),
                transcript_digest_hex=next_digest.hex(),
                committed_interval_count=self._committed_interval_count + 1,
                committed_entry_count=(self._committed_entry_count + len(entries)),
                complete_from_tick_zero=self._complete_from_tick_zero,
            )
        except (IndexedRNGLifecycleError, IndexedRNGValidationError):
            allocation._poison()
            raise

        plan = FOWIndexedCommitPlan(
            record=prepared_record,
            _allocation=allocation,
            _next_digest=next_digest,
            _owner_token=self._commit_owner_token,
        )
        self._prepared_commit = plan
        allocation._state = "prepared"
        return plan

    def validate_prepared_interval_commit(
        self,
        plan: FOWIndexedCommitPlan,
    ) -> None:
        """Validate a prepared commit before an outer transaction publishes."""
        if type(plan) is not FOWIndexedCommitPlan:
            raise IndexedRNGValidationError("plan must be an exact FOWIndexedCommitPlan")
        if plan._owner_token is not self._commit_owner_token:
            raise IndexedRNGLifecycleError("indexed commit plan belongs to another RNG owner")
        if self._prepared_commit is not plan:
            raise IndexedRNGLifecycleError("indexed commit plan is stale or inactive")
        if self._active is not plan._allocation:
            raise IndexedRNGLifecycleError("indexed commit allocation is stale or inactive")
        if plan._allocation._state != "prepared" or self._poisoned:
            raise IndexedRNGLifecycleError("indexed commit allocation is not prepared")

    def _commit_prevalidated_interval(
        self,
        plan: FOWIndexedCommitPlan,
    ) -> FOWIndexedIntervalRecord:
        """Publish a previously validated plan using assignment-only swaps."""
        record = plan.record
        self._transcript_digest = plan._next_digest
        self._committed_interval_count = record.committed_interval_count
        self._committed_entry_count = record.committed_entry_count
        plan._allocation._state = "committed"
        self._active = None
        self._prepared_commit = None
        return record

    def commit_prepared_interval(
        self,
        plan: FOWIndexedCommitPlan,
    ) -> FOWIndexedIntervalRecord:
        """Validate and publish a prepared standalone-owner interval."""
        self.validate_prepared_interval_commit(plan)
        return self._commit_prevalidated_interval(plan)

    def commit_interval(
        self,
        allocation: FOWIndexedAllocation,
    ) -> FOWIndexedIntervalRecord:
        """Prepare and commit one standalone-owner interval."""
        return self.commit_prepared_interval(
            self.prepare_interval_commit(allocation),
        )

    def mark_history_incomplete(self) -> None:
        """Permanently qualify a legacy-derived transcript as incomplete."""
        if self._active is not None or self._poisoned:
            raise IndexedRNGLifecycleError("cannot change completeness during an invalid allocation state")
        self._complete_from_tick_zero = False

    def get_state(self) -> dict[str, object]:
        """Return strict JSON-safe key derivation and transcript state."""
        if self._active is not None:
            raise IndexedRNGLifecycleError("cannot checkpoint an active indexed FOW allocation")
        if self._poisoned:
            raise IndexedRNGLifecycleError("cannot checkpoint a poisoned indexed FOW allocation")
        return {
            "algorithm": INDEXED_FOW_ALGORITHM,
            "schema_version": INDEXED_FOW_SCHEMA_VERSION,
            "namespace": INDEXED_FOW_NAMESPACE,
            "key_hex": self.key.hex(),
            "key_preimage_sha256": self._key_preimage_digest.hex(),
            "complete_from_tick_zero": self._complete_from_tick_zero,
            "transcript": {
                "digest_hex": self._transcript_digest.hex(),
                "committed_interval_count": self._committed_interval_count,
                "committed_entry_count": self._committed_entry_count,
            },
        }

    @classmethod
    def from_state(
        cls,
        master_seed: int,
        state: object,
    ) -> IndexedFOWRNG:
        """Validate, rederive, and construct without partially mutating state."""
        seed = _strict_master_seed(master_seed)
        if type(state) is not dict:
            raise IndexedRNGValidationError("indexed_fow state must be an exact mapping")
        expected_keys = {
            "algorithm",
            "schema_version",
            "namespace",
            "key_hex",
            "key_preimage_sha256",
            "complete_from_tick_zero",
            "transcript",
        }
        if set(state) != expected_keys:
            raise IndexedRNGValidationError("indexed_fow state has invalid key topology")
        if type(state["algorithm"]) is not str or state["algorithm"] != INDEXED_FOW_ALGORITHM:
            raise IndexedRNGValidationError("indexed FOW algorithm mismatch")
        if type(state["schema_version"]) is not int or state["schema_version"] != INDEXED_FOW_SCHEMA_VERSION:
            raise IndexedRNGValidationError("indexed FOW schema mismatch")
        if type(state["namespace"]) is not str or state["namespace"] != INDEXED_FOW_NAMESPACE:
            raise IndexedRNGValidationError("indexed FOW namespace mismatch")
        derived = cls(seed)
        if state["key_hex"] != derived.key.hex():
            raise IndexedRNGValidationError("indexed FOW key derivation mismatch")
        if state["key_preimage_sha256"] != derived._key_preimage_digest.hex():
            raise IndexedRNGValidationError("indexed FOW key-preimage digest mismatch")
        complete = state["complete_from_tick_zero"]
        if type(complete) is not bool:
            raise IndexedRNGValidationError("complete_from_tick_zero must be a strict boolean")
        transcript = state["transcript"]
        if type(transcript) is not dict or set(transcript) != {
            "digest_hex",
            "committed_interval_count",
            "committed_entry_count",
        }:
            raise IndexedRNGValidationError("indexed FOW transcript has invalid key topology")
        digest_hex = transcript["digest_hex"]
        if type(digest_hex) is not str or len(digest_hex) != 64:
            raise IndexedRNGValidationError("indexed FOW transcript digest must be 32-byte lowercase hex")
        try:
            digest = bytes.fromhex(digest_hex)
        except ValueError as exc:
            raise IndexedRNGValidationError("indexed FOW transcript digest is not hexadecimal") from exc
        if digest.hex() != digest_hex:
            raise IndexedRNGValidationError("indexed FOW transcript digest must use lowercase hex")
        intervals = _strict_uint(
            transcript["committed_interval_count"],
            bits=64,
            label="committed_interval_count",
        )
        entries = _strict_uint(
            transcript["committed_entry_count"],
            bits=64,
            label="committed_entry_count",
        )
        initial_digest = hashlib.sha256(_TRANSCRIPT_INITIAL_DOMAIN).digest()
        if intervals == 0 and (entries != 0 or digest != initial_digest):
            raise IndexedRNGValidationError("empty indexed transcript counters and digest disagree")
        if entries > 0 and intervals == 0:
            raise IndexedRNGValidationError("indexed transcript entries require a committed interval")
        derived._transcript_digest = digest
        derived._committed_interval_count = intervals
        derived._committed_entry_count = entries
        derived._complete_from_tick_zero = complete
        return derived
