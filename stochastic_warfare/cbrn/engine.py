"""CBRN engine — top-level orchestrator and scheduled action owner.

Wraps all CBRN sub-engines (dispersal, contamination, protection, casualties,
decontamination, nuclear) and owns the typed, exact-once scheduled CBRN and
nuclear action lifecycle (Phase 124 / REM-037) with ``TYPED_ATOMIC``
checkpoint persistence (``get_state`` / ``stage_state`` / ``commit_state``).

References:
- Glasstone & Dolan, *The Effects of Nuclear Weapons*, 3rd ed. (1977)
- Turner, *Workbook of Atmospheric Dispersion Estimates* (EPA 999-AP-26, 1970)
- FM 3-11 / JP 3-11 (*Operations in CBRN Environments*)
- ATP 3-11.32 (*Multi-Service TTP for CBRN Protection*)
- JP 3-72 (*Nuclear Operations*)
"""

from __future__ import annotations

import copy
import enum
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, field_validator

from stochastic_warfare.cbrn.agents import AgentCategory, AgentRegistry
from stochastic_warfare.cbrn.casualties import CBRNCasualtyEngine
from stochastic_warfare.cbrn.config import (
    CBRNAgentReleaseActionConfig,
    CBRNDeliveryAssetConfig,
    CBRNScenarioConfig,
    ScheduledCBRNActionConfig,
    _require_finite_number,
    _require_strict_bool,
    _require_strict_int,
)
from stochastic_warfare.cbrn.contamination import ContaminationManager
from stochastic_warfare.cbrn.decontamination import DecontaminationEngine, DeconType
from stochastic_warfare.cbrn.dispersal import DispersalEngine, PuffState
from stochastic_warfare.cbrn.events import (
    CBRNActionExecutedEvent,
    CBRNActionFailedEvent,
    CBRNReleaseEvent,
    MOPPLevelChangedEvent,
)
from stochastic_warfare.cbrn.nuclear import (
    NuclearConfig,
    NuclearEffectsEngine,
    apply_unit_cbrn_casualties,
    unit_effective_personnel_count,
)
from stochastic_warfare.cbrn.protection import ProtectionConfig, ProtectionEngine
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import UnitStatus

logger = get_logger(__name__)

_CHECKPOINT_SCHEMA_VERSION = "cbrn_atomic_v1"

_CBRN_STATE_KEYS = frozenset(
    {
        "checkpoint_schema",
        "configuration_fingerprint",
        "config",
        "mopp_levels",
        "delivery_assets",
        "scheduled_actions",
        "dispersal",
        "contamination",
        "protection",
        "casualty",
        "decon",
        "nuclear",
    },
)

_CBRN_FAILURE_REASONS = frozenset(
    {
        "owner_unit_missing",
        "owner_unit_inactive",
        "delivery_weapon_missing",
        "delivery_weapon_inoperable",
        "authorization_revoked",
        "insufficient_delivery_inventory",
        "delivery_asset_reloading",
        "target_out_of_range",
    },
)


def _json_equal(left: Any, right: Any) -> bool:
    """Type-aware equality distinguishing booleans from integers."""
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(
            _json_equal(left[k], right[k]) for k in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


def _validate_finite_float(value: Any, label: str, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{label} must be finite")
    if not allow_negative and val < 0.0:
        raise ValueError(f"{label} must be non-negative")
    return val


def _validate_strict_int(value: Any, label: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a strict integer")
    if min_value is not None and value < min_value:
        raise ValueError(f"{label} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{label} must be <= {max_value}")
    return value


# ---------------------------------------------------------------------------
# Config & runtime lifecycle types
# ---------------------------------------------------------------------------


class CBRNConfig(BaseModel):
    """Top-level CBRN engine runtime configuration."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enable_cbrn: bool = False
    update_interval_s: float = 10.0
    auto_mopp_response: bool = True
    default_mopp_level: int = 0
    fallback_wind_speed_mps: float = 2.0
    fallback_wind_direction_rad: float = 0.0
    fallback_cloud_cover: float = 0.5

    @field_validator("enable_cbrn", "auto_mopp_response", mode="before")
    @classmethod
    def _strict_bools(cls, value: Any, info: Any) -> bool:
        return _require_strict_bool(value, info.field_name)

    @field_validator("default_mopp_level", mode="before")
    @classmethod
    def _strict_mopp(cls, value: Any) -> int:
        level = _require_strict_int(value, "default_mopp_level")
        if not 0 <= level <= 4:
            raise ValueError("default_mopp_level must be in [0, 4]")
        return level

    @field_validator(
        "update_interval_s",
        "fallback_wind_speed_mps",
        "fallback_wind_direction_rad",
        "fallback_cloud_cover",
        mode="before",
    )
    @classmethod
    def _strict_floats(cls, value: Any, info: Any) -> float:
        return _require_finite_number(value, info.field_name)

    @classmethod
    def from_scenario_config(cls, scenario_cfg: CBRNScenarioConfig) -> CBRNConfig:
        """Build engine runtime config from validated ``CBRNScenarioConfig``."""
        return cls(
            enable_cbrn=scenario_cfg.enable_cbrn,
            update_interval_s=scenario_cfg.update_interval_s,
            auto_mopp_response=scenario_cfg.auto_mopp_response,
            default_mopp_level=scenario_cfg.default_mopp_level,
            fallback_wind_speed_mps=scenario_cfg.fallback_wind_speed_mps,
            fallback_wind_direction_rad=scenario_cfg.fallback_wind_direction_rad,
            fallback_cloud_cover=scenario_cfg.fallback_cloud_cover,
        )


class CBRNActionDisposition(str, enum.Enum):
    """Terminal or pending lifecycle disposition of a scheduled CBRN action."""

    PENDING = "pending"
    EXECUTED = "executed"
    FAILED = "failed"


@dataclass
class _CBRNDeliveryAssetState:
    """Mutable runtime inventory and cooldown for one configured delivery asset."""

    config: CBRNDeliveryAssetConfig
    rounds_remaining: int
    ready_at_s: float = 0.0
    initial_radius_m: float = 50.0


@dataclass
class _ScheduledCBRNActionRecord:
    """Mutable execution lifecycle record for one scheduled CBRN action."""

    ordinal: int
    action: ScheduledCBRNActionConfig
    disposition: CBRNActionDisposition = CBRNActionDisposition.PENDING
    authorized: bool = True
    executed_time_s: float | None = None
    rounds_expended: int = 0
    failure_reason: str | None = None
    effect_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ordinal": self.ordinal,
            "action_id": self.action.action_id,
            "action_type": self.action.action_type,
            "asset_id": self.action.asset_id,
            "due_time_s": float(self.action.time_s),
            "disposition": self.disposition.value,
            "authorized": self.authorized,
            "executed_time_s": self.executed_time_s,
            "rounds_expended": self.rounds_expended,
            "failure_reason": self.failure_reason,
            "effect_receipt": copy.deepcopy(self.effect_receipt),
        }


@dataclass(frozen=True)
class CBRNStatePlan:
    """Validated, owner-bound atomic checkpoint commit plan for ``CBRNEngine``."""

    owner_id: int
    mopp_levels: dict[str, int]
    delivery_asset_states: dict[str, tuple[int, float]]
    action_records: tuple[dict[str, Any], ...]
    dispersal_state: dict[str, Any]
    contamination_state: dict[str, Any]
    protection_state: dict[str, Any]
    casualty_state: dict[str, Any]
    decon_state: dict[str, Any]
    nuclear_state: dict[str, Any] | None


# ---------------------------------------------------------------------------
# CBRN Engine
# ---------------------------------------------------------------------------


class CBRNEngine:
    """Top-level orchestrator wrapping all CBRN sub-engines and scheduled actions."""

    def __init__(
        self,
        config: CBRNConfig,
        event_bus: EventBus,
        rng: np.random.Generator,
        agent_registry: AgentRegistry,
        dispersal_engine: DispersalEngine,
        contamination_manager: ContaminationManager,
        protection_engine: ProtectionEngine,
        casualty_engine: CBRNCasualtyEngine,
        decon_engine: DecontaminationEngine,
        nuclear_engine: NuclearEffectsEngine | None = None,
        *,
        delivery_assets: Sequence[CBRNDeliveryAssetConfig] = (),
        scheduled_actions: Sequence[ScheduledCBRNActionConfig] = (),
        delivery_radii_by_asset: Mapping[str, float] | None = None,
        initial_unit_ids: Sequence[str] = (),
        configuration_fingerprint: str | None = None,
        heightmap: Any = None,
        classification: Any = None,
    ) -> None:
        self._config = config
        self._event_bus = event_bus
        self._rng = rng
        self._agent_registry = agent_registry
        self._dispersal = dispersal_engine
        self._contamination = contamination_manager
        self._protection = protection_engine
        self._casualty = casualty_engine
        self._decon = decon_engine
        self._nuclear = nuclear_engine
        self._heightmap = heightmap
        self._classification = classification

        # Per-unit MOPP levels (seeded with default_mopp_level for non-zero default)
        self._mopp_levels: dict[str, int] = {}
        if self._config.default_mopp_level > 0:
            for uid in sorted(initial_unit_ids):
                self._mopp_levels[uid] = self._config.default_mopp_level

        # Scheduled CBRN delivery assets and ordered actions
        radii = dict(delivery_radii_by_asset or {})
        self._delivery_assets: dict[str, _CBRNDeliveryAssetState] = {}
        for asset in delivery_assets:
            if asset.asset_id in self._delivery_assets:
                raise ValueError(f"Duplicate CBRN delivery asset_id {asset.asset_id!r}")
            self._delivery_assets[asset.asset_id] = _CBRNDeliveryAssetState(
                config=asset,
                rounds_remaining=asset.rounds_available,
                ready_at_s=0.0,
                initial_radius_m=float(radii.get(asset.asset_id, 50.0)),
            )

        self._scheduled_actions: tuple[ScheduledCBRNActionConfig, ...] = tuple(scheduled_actions)
        self._action_records: list[_ScheduledCBRNActionRecord] = []
        self._action_index_by_id: dict[str, int] = {}
        for ordinal, action in enumerate(self._scheduled_actions):
            if action.asset_id not in self._delivery_assets:
                raise ValueError(
                    f"Scheduled CBRN action {action.action_id!r} references "
                    f"unknown delivery asset {action.asset_id!r}",
                )
            if action.action_id in self._action_index_by_id:
                raise ValueError(f"Duplicate scheduled CBRN action_id {action.action_id!r}")
            self._action_index_by_id[action.action_id] = ordinal
            self._action_records.append(
                _ScheduledCBRNActionRecord(
                    ordinal=ordinal,
                    action=action,
                    disposition=CBRNActionDisposition.PENDING,
                    authorized=action.authorization.authorized,
                ),
            )

        if configuration_fingerprint is None:
            self._configuration_fingerprint = self._compute_configuration_fingerprint()
        else:
            if (
                not isinstance(configuration_fingerprint, str)
                or len(configuration_fingerprint) != 64
                or any(ch not in "0123456789abcdef" for ch in configuration_fingerprint)
            ):
                raise ValueError(
                    "configuration_fingerprint must be a 64-char lowercase hex SHA-256",
                )
            self._configuration_fingerprint = configuration_fingerprint

    def _compute_configuration_fingerprint(self) -> str:
        payload = {
            "config": self._config.model_dump(mode="json"),
            "has_nuclear_engine": self._nuclear is not None,
            "delivery_assets": [
                self._delivery_assets[aid].config.model_dump(mode="json")
                for aid in sorted(self._delivery_assets)
            ],
            "scheduled_actions": [
                action.model_dump(mode="json") for action in self._scheduled_actions
            ],
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # ── Read-only public inspection APIs ──────────────────────────────

    @property
    def configuration_fingerprint(self) -> str:
        """Return immutable SHA-256 fingerprint of the CBRN topology and schedule."""
        return self._configuration_fingerprint

    @property
    def scheduled_action_records(self) -> tuple[dict[str, Any], ...]:
        """Return immutable snapshots of all scheduled CBRN action lifecycle records."""
        return tuple(rec.to_dict() for rec in self._action_records)

    def scheduled_action_record(self, action_id: str) -> dict[str, Any]:
        """Return one scheduled CBRN action lifecycle record by ``action_id``."""
        idx = self._action_index_by_id.get(action_id)
        if idx is None:
            raise KeyError(f"Unknown scheduled CBRN action {action_id!r}")
        return self._action_records[idx].to_dict()

    def delivery_asset_state(self, asset_id: str) -> dict[str, Any]:
        """Return live inventory and cooldown snapshot for one delivery asset."""
        asset = self._delivery_assets.get(asset_id)
        if asset is None:
            raise KeyError(f"Unknown CBRN delivery asset {asset_id!r}")
        return {
            "asset_id": asset.config.asset_id,
            "owner_side": asset.config.owner_side,
            "owner_unit_id": asset.config.owner_unit_id,
            "source_equipment_index": asset.config.source_equipment_index,
            "weapon_id": asset.config.weapon_id,
            "rounds_available": asset.config.rounds_available,
            "rounds_remaining": asset.rounds_remaining,
            "ready_at_s": asset.ready_at_s,
        }

    def revoke_authorization(self, action_id: str) -> None:
        """Revoke runtime release authorization for a pending scheduled action."""
        idx = self._action_index_by_id.get(action_id)
        if idx is None:
            raise KeyError(f"Unknown scheduled CBRN action {action_id!r}")
        rec = self._action_records[idx]
        if rec.disposition is not CBRNActionDisposition.PENDING:
            raise ValueError(
                f"Cannot revoke authorization for non-pending action {action_id!r} "
                f"(disposition={rec.disposition.value!r})",
            )
        rec.authorized = False

    # ── Puff-to-grid deposition (Turner 1970 instantaneous Gaussian puff) ─

    def _deposit_puff_to_grid(
        self,
        puff: PuffState,
        dt_s: float,
        wind_speed: float,
        stability: Any,
        heightmap: Any,
        *,
        initial_burst: bool = False,
    ) -> int:
        """Deposit instantaneous puff concentration into contamination grid cells.

        Uses Turner (1970, EPA 999-AP-26) Gaussian puff concentration centered
        at ``(puff.center_e, puff.center_n)`` with deterministic sorted cell
        traversal. Returns count of cells receiving positive deposition.
        """
        if self._contamination is None or puff.mass_kg <= 0.0:
            return 0

        sy, _sz = self._dispersal.puff_sigmas(puff, wind_speed, stability)
        cell_size = self._contamination._cell_size
        origin_e = self._contamination._origin_e
        origin_n = self._contamination._origin_n
        nrows = self._contamination._rows
        ncols = self._contamination._cols

        center_row, center_col = self._contamination.enu_to_grid(
            Position(puff.center_e, puff.center_n, 0.0),
        )
        cell_radius = max(0, int(math.ceil(3.0 * sy / max(cell_size, 1.0))))
        # Bound scan radius defensively on huge puffs
        cell_radius = min(cell_radius, 25)

        deposit_scale = 1.0 if initial_burst else (0.25 * min(1.0, max(dt_s, 0.0) / 60.0))
        if deposit_scale <= 0.0:
            return 0

        deposited_cells = 0
        min_row = max(0, center_row - cell_radius)
        max_row = min(nrows - 1, center_row + cell_radius)
        min_col = max(0, center_col - cell_radius)
        max_col = min(ncols - 1, center_col + cell_radius)

        for r in range(min_row, max_row + 1):
            for c in range(min_col, max_col + 1):
                if r == center_row and c == center_col:
                    # Evaluate directly at puff center so ground-zero cell always
                    # receives peak burst concentration even when cell_size > sigma_y.
                    sample_e, sample_n = puff.center_e, puff.center_n
                else:
                    sample_e = origin_e + (c + 0.5) * cell_size
                    sample_n = origin_n + (r + 0.5) * cell_size

                conc = self._dispersal.compute_puff_concentration(
                    puff,
                    sample_e,
                    sample_n,
                    wind_speed,
                    stability,
                )
                if conc <= 0.0:
                    continue
                if heightmap is not None:
                    conc = self._dispersal.apply_terrain_channeling(
                        conc,
                        sample_e,
                        sample_n,
                        heightmap,
                    )
                added = conc * deposit_scale
                if added > 0.0:
                    self._contamination.add_contamination(puff.agent_id, r, c, added)
                    deposited_cells += 1

        if not initial_burst and deposited_cells > 0:
            # Gentle dry-deposition mass depletion so drifting cloud attenuates
            depletion = 0.05 * min(1.0, max(dt_s, 0.0) / 60.0)
            puff.mass_kg = max(0.0, puff.mass_kg * (1.0 - depletion))

        return deposited_cells

    # ── Agent release ─────────────────────────────────────────────────

    def release_agent(
        self,
        agent_id: str,
        position: Position,
        quantity_kg: float,
        delivery_method: str,
        timestamp: Any = None,
        *,
        sim_time_s: float = 0.0,
        initial_radius_m: float = 50.0,
    ) -> str:
        """Release a CBRN agent at a position.  Returns the puff ID."""
        agent_defn = self._agent_registry.get(agent_id)
        category = int(getattr(agent_defn, "category", 0)) if agent_defn else 0

        puff = self._dispersal.create_puff(
            agent_id,
            position.easting,
            position.northing,
            quantity_kg,
            sim_time_s,
            initial_radius_m=initial_radius_m,
        )

        if timestamp is not None:
            self._event_bus.publish(
                CBRNReleaseEvent(
                    timestamp=timestamp,
                    source=ModuleId.CBRN,
                    release_id=puff.puff_id,
                    agent_id=agent_id,
                    agent_category=category,
                    position_easting=position.easting,
                    position_northing=position.northing,
                    quantity_kg=quantity_kg,
                    delivery_method=delivery_method,
                ),
            )

        logger.info(
            "CBRN release: %s %.1f kg at (%.0f, %.0f) via %s",
            agent_id,
            quantity_kg,
            position.easting,
            position.northing,
            delivery_method,
        )
        return puff.puff_id

    # ── Nuclear detonation ────────────────────────────────────────────

    def detonate_nuclear(
        self,
        weapon_id: str,
        position: Position,
        yield_kt: float,
        airburst: bool,
        units_by_side: dict[str, list[Any]],
        weather_conditions: Any,
        heightmap: Any,
        classification: Any,
        timestamp: Any,
        *,
        sim_time_s: float = 0.0,
        morale_runtime: Any = None,
        destruction_threshold: float = 0.5,
        disable_threshold: float = 0.3,
    ) -> dict[str, Any]:
        """Detonate a nuclear weapon.  Delegates to NuclearEffectsEngine."""
        if self._nuclear is None:
            return {}
        return self._nuclear.detonate(
            weapon_id,
            position,
            yield_kt,
            airburst,
            units_by_side,
            weather_conditions,
            self._contamination,
            self._agent_registry,
            heightmap,
            classification,
            timestamp,
            sim_time_s=sim_time_s,
            casualty_engine=self._casualty,
            morale_runtime=morale_runtime,
            destruction_threshold=destruction_threshold,
            disable_threshold=disable_threshold,
        )

    # ── Scheduled action execution ────────────────────────────────────

    @staticmethod
    def _find_owner_unit(
        units_by_side: Mapping[str, Sequence[Any]],
        owner_side: str,
        owner_unit_id: str,
    ) -> Any | None:
        for unit in units_by_side.get(owner_side, ()):
            if getattr(unit, "entity_id", None) == owner_unit_id:
                return unit
        return None

    @staticmethod
    def _find_weapon_attachment(
        unit_weapons: Mapping[str, Sequence[Any]] | None,
        owner_unit_id: str,
        source_equipment_index: int,
        weapon_id: str,
    ) -> Any | None:
        if unit_weapons is None:
            return None
        matches = [
            att
            for att in unit_weapons.get(owner_unit_id, ())
            if (
                getattr(att, "source_equipment_index", None) == source_equipment_index
                and getattr(getattr(att, "weapon", None), "weapon_id", None) == weapon_id
            )
        ]
        return matches[0] if len(matches) == 1 else None

    def _evaluate_runtime_preconditions(
        self,
        rec: _ScheduledCBRNActionRecord,
        asset_state: _CBRNDeliveryAssetState,
        sim_time_s: float,
        units_by_side: Mapping[str, Sequence[Any]],
        unit_weapons: Mapping[str, Sequence[Any]] | None,
    ) -> tuple[str | None, Any | None, Any | None]:
        """Check live preconditions in deterministic precedence order.

        Returns ``(failure_reason, owner_unit, weapon_attachment)``.
        """
        cfg = asset_state.config
        action = rec.action

        owner_unit = self._find_owner_unit(
            units_by_side,
            cfg.owner_side,
            cfg.owner_unit_id,
        )
        if owner_unit is None:
            return "owner_unit_missing", None, None

        if getattr(owner_unit, "status", None) is not UnitStatus.ACTIVE:
            return "owner_unit_inactive", owner_unit, None

        attachment = self._find_weapon_attachment(
            unit_weapons,
            cfg.owner_unit_id,
            cfg.source_equipment_index,
            cfg.weapon_id,
        )
        if attachment is None:
            return "delivery_weapon_missing", owner_unit, None

        source_equip = getattr(attachment, "source_equipment", None)
        if (
            source_equip is None
            or not getattr(source_equip, "operational", False)
            or float(getattr(source_equip, "condition", 0.0)) <= 0.0
        ):
            return "delivery_weapon_inoperable", owner_unit, attachment

        if not rec.authorized:
            return "authorization_revoked", owner_unit, attachment

        if asset_state.rounds_remaining < action.rounds_required:
            return "insufficient_delivery_inventory", owner_unit, attachment

        if sim_time_s < asset_state.ready_at_s:
            return "delivery_asset_reloading", owner_unit, attachment

        weapon_defn = attachment.weapon.definition
        target_e, target_n = action.target_position[0], action.target_position[1]
        dist_m = math.hypot(
            target_e - owner_unit.position.easting,
            target_n - owner_unit.position.northing,
        )
        if dist_m < float(weapon_defn.min_range_m) or dist_m > float(weapon_defn.max_range_m):
            return "target_out_of_range", owner_unit, attachment

        return None, owner_unit, attachment

    def _execute_due_scheduled_actions(
        self,
        dt_s: float,
        sim_time_s: float,
        units_by_side: dict[str, list[Any]],
        weather_conditions: Any,
        classification: Any,
        heightmap: Any,
        wind_speed: float,
        stability: Any,
        timestamp: Any,
        *,
        unit_weapons: Mapping[str, Sequence[Any]] | None,
        morale_runtime: Any,
        destruction_threshold: float,
        disable_threshold: float,
    ) -> None:
        """Process every pending scheduled action with ``due_time_s <= sim_time_s`` once."""
        for rec in self._action_records:
            if rec.disposition is not CBRNActionDisposition.PENDING:
                continue
            action = rec.action
            if action.time_s > sim_time_s:
                continue

            asset_state = self._delivery_assets[action.asset_id]
            asset_cfg = asset_state.config
            failure_reason, _owner_unit, attachment = self._evaluate_runtime_preconditions(
                rec,
                asset_state,
                sim_time_s,
                units_by_side,
                unit_weapons,
            )

            if failure_reason is not None:
                rec.disposition = CBRNActionDisposition.FAILED
                rec.executed_time_s = float(sim_time_s)
                rec.rounds_expended = 0
                rec.failure_reason = failure_reason
                rec.effect_receipt = None
                if timestamp is not None:
                    self._event_bus.publish(
                        CBRNActionFailedEvent(
                            timestamp=timestamp,
                            source=ModuleId.CBRN,
                            action_id=action.action_id,
                            action_type=action.action_type,
                            asset_id=asset_cfg.asset_id,
                            owner_side=asset_cfg.owner_side,
                            owner_unit_id=asset_cfg.owner_unit_id,
                            weapon_id=asset_cfg.weapon_id,
                            source_equipment_index=asset_cfg.source_equipment_index,
                            scheduled_time_s=float(action.time_s),
                            execution_time_s=float(sim_time_s),
                            reason=failure_reason,
                            rounds_remaining=asset_state.rounds_remaining,
                        ),
                    )
                continue

            # Atomic rollback snapshot for the execution commit
            rounds_before = asset_state.rounds_remaining
            ready_before = asset_state.ready_at_s
            maint_before = getattr(attachment.weapon, "rounds_since_maintenance", 0)
            dispersal_before = copy.deepcopy(self._dispersal.get_state())
            contamination_before = (
                copy.deepcopy(self._contamination.get_state())
                if self._contamination is not None
                else None
            )
            casualty_before = copy.deepcopy(self._casualty.get_state())
            nuclear_before = (
                copy.deepcopy(self._nuclear.get_state())
                if self._nuclear is not None
                else None
            )
            rng_before = copy.deepcopy(self._rng.bit_generator.state)
            unit_snapshots: list[tuple[Any, dict[str, Any]]] = []
            for side in sorted(units_by_side):
                for unit in units_by_side[side]:
                    if hasattr(unit, "get_state") and hasattr(unit, "set_state"):
                        unit_snapshots.append((unit, copy.deepcopy(unit.get_state())))

            try:
                target_alt = (
                    float(action.target_position[2])
                    if len(action.target_position) == 3
                    else 0.0
                )
                target_pos = Position(
                    easting=float(action.target_position[0]),
                    northing=float(action.target_position[1]),
                    altitude=target_alt,
                )

                # Debit delivery inventory & live weapon wear atomically
                asset_state.rounds_remaining -= action.rounds_required
                asset_state.ready_at_s = float(sim_time_s) + float(asset_cfg.reload_time_s)
                if hasattr(attachment.weapon, "rounds_since_maintenance"):
                    attachment.weapon.rounds_since_maintenance = (
                        maint_before + action.rounds_required
                    )

                if isinstance(action, CBRNAgentReleaseActionConfig):
                    puff_id = self.release_agent(
                        action.agent_id,
                        target_pos,
                        action.quantity_kg,
                        asset_cfg.delivery_method,
                        timestamp,
                        sim_time_s=float(sim_time_s),
                        initial_radius_m=asset_state.initial_radius_m,
                    )
                    puff = next(p for p in self._dispersal.puffs if p.puff_id == puff_id)
                    deposited_cells = self._deposit_puff_to_grid(
                        puff,
                        dt_s,
                        wind_speed,
                        stability,
                        heightmap,
                        initial_burst=True,
                    )
                    rec.disposition = CBRNActionDisposition.EXECUTED
                    rec.executed_time_s = float(sim_time_s)
                    rec.rounds_expended = action.rounds_required
                    rec.failure_reason = None
                    rec.effect_receipt = {
                        "puff_id": puff_id,
                        "agent_id": action.agent_id,
                        "quantity_kg": float(action.quantity_kg),
                        "delivery_method": asset_cfg.delivery_method,
                        "deposited_cells": deposited_cells,
                        "target_position": [
                            float(target_pos.easting),
                            float(target_pos.northing),
                            float(target_pos.altitude),
                        ],
                    }
                    if timestamp is not None:
                        self._event_bus.publish(
                            CBRNActionExecutedEvent(
                                timestamp=timestamp,
                                source=ModuleId.CBRN,
                                action_id=action.action_id,
                                action_type=action.action_type,
                                asset_id=asset_cfg.asset_id,
                                owner_side=asset_cfg.owner_side,
                                owner_unit_id=asset_cfg.owner_unit_id,
                                weapon_id=asset_cfg.weapon_id,
                                source_equipment_index=asset_cfg.source_equipment_index,
                                scheduled_time_s=float(action.time_s),
                                execution_time_s=float(sim_time_s),
                                target_easting=float(target_pos.easting),
                                target_northing=float(target_pos.northing),
                                rounds_expended=action.rounds_required,
                                rounds_remaining=asset_state.rounds_remaining,
                                authorization_level=action.authorization.level,
                                authority_id=action.authorization.authority_id,
                                agent_id=action.agent_id,
                                quantity_kg=float(action.quantity_kg),
                                effect_id=puff_id,
                                affected_unit_ids=(),
                            ),
                        )
                else:
                    if self._nuclear is None:
                        raise RuntimeError(
                            f"Scheduled nuclear action {action.action_id!r} requires "
                            "an initialized NuclearEffectsEngine",
                        )
                    det_result = self.detonate_nuclear(
                        action.nuclear_weapon_id,
                        target_pos,
                        action.yield_kt,
                        action.airburst,
                        units_by_side,
                        weather_conditions,
                        heightmap,
                        classification,
                        timestamp,
                        sim_time_s=float(sim_time_s),
                        morale_runtime=morale_runtime,
                        destruction_threshold=destruction_threshold,
                        disable_threshold=disable_threshold,
                    )
                    fallout_puff_id = det_result.get("fallout_puff_id")
                    if fallout_puff_id is not None:
                        fallout_puff = next(
                            (p for p in self._dispersal.puffs if p.puff_id == fallout_puff_id),
                            None,
                        )
                        if fallout_puff is not None:
                            self._deposit_puff_to_grid(
                                fallout_puff,
                                dt_s,
                                wind_speed,
                                stability,
                                heightmap,
                                initial_burst=True,
                            )

                    unit_outcomes: dict[str, dict[str, Any]] = det_result.get("unit_outcomes", {})
                    emp_affected = sorted(det_result.get("emp_affected", ()))
                    affected_ids = sorted(set(unit_outcomes) | set(emp_affected))
                    destroyed_ids = sorted(
                        uid
                        for uid, out in unit_outcomes.items()
                        if out.get("status_after") == UnitStatus.DESTROYED.name
                    )
                    disabled_ids = sorted(
                        uid
                        for uid, out in unit_outcomes.items()
                        if out.get("status_after") == UnitStatus.DISABLED.name
                    )
                    total_killed = sum(int(out.get("killed", 0)) for out in unit_outcomes.values())
                    total_wounded = sum(
                        int(out.get("incapacitated", 0)) + int(out.get("light", 0))
                        for out in unit_outcomes.values()
                    )

                    rec.disposition = CBRNActionDisposition.EXECUTED
                    rec.executed_time_s = float(sim_time_s)
                    rec.rounds_expended = action.rounds_required
                    rec.failure_reason = None
                    rec.effect_receipt = {
                        "nuclear_weapon_id": action.nuclear_weapon_id,
                        "yield_kt": float(action.yield_kt),
                        "airburst": bool(action.airburst),
                        "detonation_index": int(det_result.get("detonation_index", 0)),
                        "fallout_puff_id": fallout_puff_id,
                        "affected_unit_ids": affected_ids,
                        "emp_affected_unit_ids": emp_affected,
                        "destroyed_unit_ids": destroyed_ids,
                        "disabled_unit_ids": disabled_ids,
                        "total_killed": total_killed,
                        "total_wounded": total_wounded,
                        "target_position": [
                            float(target_pos.easting),
                            float(target_pos.northing),
                            float(target_pos.altitude),
                        ],
                    }
                    if timestamp is not None:
                        self._event_bus.publish(
                            CBRNActionExecutedEvent(
                                timestamp=timestamp,
                                source=ModuleId.CBRN,
                                action_id=action.action_id,
                                action_type=action.action_type,
                                asset_id=asset_cfg.asset_id,
                                owner_side=asset_cfg.owner_side,
                                owner_unit_id=asset_cfg.owner_unit_id,
                                weapon_id=asset_cfg.weapon_id,
                                source_equipment_index=asset_cfg.source_equipment_index,
                                scheduled_time_s=float(action.time_s),
                                execution_time_s=float(sim_time_s),
                                target_easting=float(target_pos.easting),
                                target_northing=float(target_pos.northing),
                                rounds_expended=action.rounds_required,
                                rounds_remaining=asset_state.rounds_remaining,
                                authorization_level=action.authorization.level,
                                authority_id=action.authorization.authority_id,
                                nuclear_weapon_id=action.nuclear_weapon_id,
                                yield_kt=float(action.yield_kt),
                                airburst=bool(action.airburst),
                                effect_id=f"{action.nuclear_weapon_id}#{det_result.get('detonation_index', 0)}",
                                affected_unit_ids=tuple(affected_ids),
                            ),
                        )
            except Exception:
                # Atomic rollback on unexpected error
                asset_state.rounds_remaining = rounds_before
                asset_state.ready_at_s = ready_before
                if hasattr(attachment.weapon, "rounds_since_maintenance"):
                    attachment.weapon.rounds_since_maintenance = maint_before
                self._dispersal.set_state(dispersal_before)
                if self._contamination is not None and contamination_before is not None:
                    self._contamination.set_state(contamination_before)
                self._casualty.set_state(casualty_before)
                if self._nuclear is not None and nuclear_before is not None:
                    self._nuclear.sync_terrain_from_records(
                        nuclear_before.get("crater_records", []),
                        heightmap if heightmap is not None else self._heightmap,
                        classification if classification is not None else self._classification,
                    )
                    self._nuclear.set_state(nuclear_before)
                self._rng.bit_generator.state = rng_before
                for unit, unit_state in unit_snapshots:
                    unit.set_state(unit_state)
                rec.disposition = CBRNActionDisposition.PENDING
                rec.executed_time_s = None
                rec.rounds_expended = 0
                rec.failure_reason = None
                rec.effect_receipt = None
                raise

    # ── Tick update ───────────────────────────────────────────────────

    def update(
        self,
        dt_s: float,
        sim_time_s: float,
        units_by_side: dict[str, list[Any]],
        weather_conditions: Any = None,
        classification: Any = None,
        heightmap: Any = None,
        time_of_day: Any = None,
        timestamp: Any = None,
        *,
        enable_cbrn_environment: bool = False,
        washout_coefficient: float = 1e-4,
        arrhenius_ea_j: float = 50000.0,
        inversion_multiplier: float = 8.0,
        uv_degradation_rate: float = 0.1,
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        morale_runtime: Any = None,
        destruction_threshold: float = 0.5,
        disable_threshold: float = 0.3,
    ) -> None:
        """Full CBRN update cycle for one tick.

        0. Scheduled CBRN/nuclear actions due at ``sim_time_s`` (exact-once)
        1. Dispersal: advect puffs and deposit concentration to contamination grid
        2. Contamination: decay, evaporation, washout, detection/cleared events
        3. Unit exposure: accumulate dosage, assess & apply real casualties, auto-MOPP
        4. Decon: update active operations
        5. Puff cleanup: remove aged puffs
        """
        if not self._config.enable_cbrn:
            return

        if self._heightmap is None and heightmap is not None:
            self._heightmap = heightmap
        if self._classification is None and classification is not None:
            self._classification = classification

        wind_speed = self._config.fallback_wind_speed_mps
        wind_direction = self._config.fallback_wind_direction_rad
        if weather_conditions is not None:
            wind_speed = getattr(
                weather_conditions,
                "wind_speed_m_s",
                self._config.fallback_wind_speed_mps,
            )
            wind_direction = getattr(
                weather_conditions,
                "wind_direction_rad",
                self._config.fallback_wind_direction_rad,
            )

        cloud_cover = self._config.fallback_cloud_cover
        if weather_conditions is not None:
            cloud_cover = getattr(
                weather_conditions,
                "cloud_cover",
                self._config.fallback_cloud_cover,
            )

        is_daytime = getattr(time_of_day, "is_daytime", True) if time_of_day else True
        stability = self._dispersal.classify_stability(
            wind_speed,
            cloud_cover,
            is_daytime,
        )

        # 0. Due scheduled CBRN / nuclear actions
        if self._action_records:
            self._execute_due_scheduled_actions(
                dt_s,
                sim_time_s,
                units_by_side,
                weather_conditions,
                classification,
                heightmap,
                wind_speed,
                stability,
                timestamp,
                unit_weapons=unit_weapons,
                morale_runtime=morale_runtime,
                destruction_threshold=destruction_threshold,
                disable_threshold=disable_threshold,
            )

        # 1. Advect puffs and deposit concentration to contamination grid
        stability_str = stability.name if hasattr(stability, "name") else str(stability)
        for puff in self._dispersal.puffs:
            self._dispersal.advect_puff(puff, dt_s, wind_speed, wind_direction)

            if enable_cbrn_environment:
                cur_weather = getattr(weather_conditions, "current", weather_conditions)
                self._dispersal.apply_weather_effects(
                    puff,
                    dt_s,
                    precipitation_rate_mm_hr=getattr(cur_weather, "precipitation_rate", 0.0),
                    temperature_c=getattr(cur_weather, "temperature", 20.0),
                    is_daytime=is_daytime,
                    cloud_cover=cloud_cover,
                    stability_class=stability_str,
                    washout_coefficient=washout_coefficient,
                    arrhenius_ea_j=arrhenius_ea_j,
                    inversion_multiplier=inversion_multiplier,
                    uv_degradation_rate=uv_degradation_rate,
                )

            if self._contamination is not None:
                self._deposit_puff_to_grid(
                    puff,
                    dt_s,
                    wind_speed,
                    stability,
                    heightmap,
                    initial_burst=False,
                )

        # 2. Contamination decay & cell detection/cleared events
        if self._contamination is not None:
            self._contamination.update(
                dt_s,
                self._dispersal,
                weather_conditions,
                classification,
                heightmap,
                time_of_day,
                self._agent_registry,
                timestamp,
            )

        # 3. Unit exposure on authoritative unit.personnel (deterministic order)
        for side in sorted(units_by_side):
            for unit in sorted(units_by_side[side], key=lambda u: str(u.entity_id)):
                if getattr(unit, "status", None) is UnitStatus.DESTROYED:
                    continue
                if self._contamination is None:
                    continue

                uid = unit.entity_id
                pos = unit.position
                concentrations = self._contamination.total_concentration_at_pos(pos)
                if not concentrations:
                    continue

                # ATP 3-11.32: units absorb detection/reaction tick exposure at
                # their pre-alarm MOPP posture before donning MOPP-4 for later ticks.
                mopp = self._mopp_levels.get(uid, self._config.default_mopp_level)

                for agent_id, conc in sorted(concentrations.items()):
                    if getattr(unit, "status", None) is UnitStatus.DESTROYED:
                        break
                    agent_defn = self._agent_registry.get(agent_id)
                    if agent_defn is None:
                        continue
                    personnel = unit_effective_personnel_count(unit)
                    if personnel <= 0:
                        break
                    prot_factor = self._protection.compute_protection_factor(
                        mopp,
                        agent_defn.category,
                    )
                    if agent_defn.category in (
                        int(AgentCategory.RADIOLOGICAL),
                        int(AgentCategory.NUCLEAR_FALLOUT),
                    ):
                        self._casualty.accumulate_radiological_exposure(
                            uid,
                            agent_defn.category,
                            conc,
                            dt_s,
                            prot_factor,
                        )
                        incap, lethal = self._casualty.assess_radiation_casualties(
                            uid,
                            agent_id,
                            personnel,
                            timestamp,
                        )
                    else:
                        self._casualty.accumulate_dosage(
                            uid,
                            agent_id,
                            conc,
                            dt_s,
                            prot_factor,
                        )
                        incap, lethal = self._casualty.assess_casualties(
                            uid,
                            agent_defn,
                            personnel,
                            timestamp,
                        )

                    if lethal > 0 or incap > 0:
                        apply_unit_cbrn_casualties(
                            unit,
                            lethal=lethal,
                            incapacitated=incap,
                            cause="cbrn_agent",
                            damage_type=f"cbrn_{agent_id}",
                            weapon_id=agent_id,
                            event_bus=self._event_bus,
                            timestamp=timestamp,
                            destruction_threshold=destruction_threshold,
                            disable_threshold=disable_threshold,
                            morale_runtime=morale_runtime,
                        )

                # Auto-MOPP response for surviving military units after alarm
                if (
                    self._config.auto_mopp_response
                    and mopp < 4
                    and getattr(unit, "status", None) is not UnitStatus.DESTROYED
                    and getattr(unit, "unit_type", "") != "civilian_noncombatant"
                ):
                    old_mopp = mopp
                    self._mopp_levels[uid] = 4
                    if timestamp is not None:
                        self._event_bus.publish(
                            MOPPLevelChangedEvent(
                                timestamp=timestamp,
                                source=ModuleId.CBRN,
                                unit_id=uid,
                                previous_level=old_mopp,
                                new_level=4,
                            ),
                        )

        # 4. Decon operations
        self._decon.update(sim_time_s, timestamp)

        # 5. Puff cleanup — remove aged puffs
        self._dispersal.cleanup_aged_puffs()

    # ── MOPP effects query ────────────────────────────────────────────

    def get_mopp_level(self, unit_id: str) -> int:
        """Get current MOPP level for a unit."""
        return self._mopp_levels.get(unit_id, self._config.default_mopp_level)

    def set_mopp_level(self, unit_id: str, level: int, timestamp: Any = None) -> None:
        """Set MOPP level for a unit."""
        level_int = _validate_strict_int(level, "mopp_level", min_value=0, max_value=4)
        old = self.get_mopp_level(unit_id)
        self._mopp_levels[unit_id] = level_int
        if old != level_int and timestamp is not None:
            self._event_bus.publish(
                MOPPLevelChangedEvent(
                    timestamp=timestamp,
                    source=ModuleId.CBRN,
                    unit_id=unit_id,
                    previous_level=old,
                    new_level=level_int,
                ),
            )

    def get_mopp_effects(self, unit_id: str) -> tuple[float, float, float]:
        """Return (speed_factor, detection_factor, fatigue_mult) for a unit."""
        mopp = self.get_mopp_level(unit_id)
        speed = self._protection.get_mopp_speed_factor(mopp)
        detection = self._protection.get_mopp_detection_factor(mopp)
        fatigue = self._protection.get_mopp_fatigue_multiplier(mopp)
        return speed, detection, fatigue

    # ── TYPED_ATOMIC state persistence (v119) ─────────────────────────

    def get_state(self) -> dict[str, Any]:
        """Serialize complete canonical CBRN state for v119 atomic checkpoints."""
        return {
            "checkpoint_schema": _CHECKPOINT_SCHEMA_VERSION,
            "configuration_fingerprint": self._configuration_fingerprint,
            "config": self._config.model_dump(mode="json"),
            "mopp_levels": {
                uid: int(level) for uid, level in sorted(self._mopp_levels.items())
            },
            "delivery_assets": {
                asset_id: {
                    "owner_side": asset.config.owner_side,
                    "owner_unit_id": asset.config.owner_unit_id,
                    "source_equipment_index": asset.config.source_equipment_index,
                    "weapon_id": asset.config.weapon_id,
                    "rounds_remaining": int(asset.rounds_remaining),
                    "ready_at_s": float(asset.ready_at_s),
                }
                for asset_id, asset in sorted(self._delivery_assets.items())
            },
            "scheduled_actions": [rec.to_dict() for rec in self._action_records],
            "dispersal": self._dispersal.get_state(),
            "contamination": self._contamination.get_state(),
            "protection": self._protection.get_state(),
            "casualty": self._casualty.get_state(),
            "decon": self._decon.get_state(),
            "nuclear": self._nuclear.get_state() if self._nuclear is not None else None,
        }

    def stage_state(
        self,
        state: dict[str, Any],
        *,
        expected_elapsed_s: float | None = None,
        expected_tick_count: int | None = None,
        expected_units_by_side: Mapping[str, Sequence[Any]] | None = None,
        expected_unit_weapons: Mapping[str, Sequence[Any]] | None = None,
    ) -> CBRNStatePlan:
        """Validate complete CBRN checkpoint state without mutating live state."""
        if not isinstance(state, dict) or set(state) != _CBRN_STATE_KEYS:
            raise ValueError("CBRN checkpoint state has invalid key topology")
        if state["checkpoint_schema"] != _CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported CBRN checkpoint schema {state['checkpoint_schema']!r}",
            )
        if state["configuration_fingerprint"] != self._configuration_fingerprint:
            raise ValueError(
                "CBRN checkpoint configuration_fingerprint disagrees with live "
                "scheduled topology (schedule drift detected)",
            )
        expected_config = self._config.model_dump(mode="json")
        if not _json_equal(state["config"], expected_config):
            raise ValueError("CBRN checkpoint config disagrees with live CBRNConfig")

        known_unit_ids: set[str] | None = None
        if expected_units_by_side is not None:
            known_unit_ids = {
                str(unit.entity_id)
                for units in expected_units_by_side.values()
                for unit in units
            }

        # 1. MOPP levels
        raw_mopp = state["mopp_levels"]
        if not isinstance(raw_mopp, dict):
            raise ValueError("CBRN checkpoint mopp_levels must be a mapping")
        staged_mopp: dict[str, int] = {}
        for uid, raw_level in raw_mopp.items():
            if not isinstance(uid, str) or not uid or uid != uid.strip():
                raise ValueError("CBRN checkpoint mopp_levels keys must be trimmed strings")
            if known_unit_ids is not None and uid not in known_unit_ids:
                raise ValueError(
                    f"CBRN checkpoint mopp_levels references unknown unit {uid!r}",
                )
            staged_mopp[uid] = _validate_strict_int(
                raw_level,
                f"mopp_levels[{uid!r}]",
                min_value=0,
                max_value=4,
            )

        # 2. Delivery assets
        raw_assets = state["delivery_assets"]
        if not isinstance(raw_assets, dict) or set(raw_assets) != set(self._delivery_assets):
            raise ValueError("CBRN checkpoint delivery_assets topology disagrees with runtime")
        staged_asset_states: dict[str, tuple[int, float]] = {}
        expected_asset_keys = {
            "owner_side",
            "owner_unit_id",
            "source_equipment_index",
            "weapon_id",
            "rounds_remaining",
            "ready_at_s",
        }
        for asset_id, raw_asset in raw_assets.items():
            if not isinstance(raw_asset, dict) or set(raw_asset) != expected_asset_keys:
                raise ValueError(f"CBRN delivery asset {asset_id!r} has invalid keys")
            live_cfg = self._delivery_assets[asset_id].config
            if (
                raw_asset["owner_side"] != live_cfg.owner_side
                or raw_asset["owner_unit_id"] != live_cfg.owner_unit_id
                or raw_asset["source_equipment_index"] != live_cfg.source_equipment_index
                or raw_asset["weapon_id"] != live_cfg.weapon_id
            ):
                raise ValueError(
                    f"CBRN delivery asset {asset_id!r} owner/weapon binding drifted",
                )
            if expected_units_by_side is not None:
                owner = self._find_owner_unit(
                    expected_units_by_side,
                    live_cfg.owner_side,
                    live_cfg.owner_unit_id,
                )
                if owner is None:
                    raise ValueError(
                        f"CBRN delivery asset {asset_id!r} owner unit "
                        f"{live_cfg.owner_unit_id!r} missing from staged roster",
                    )
            if expected_unit_weapons is not None:
                att = self._find_weapon_attachment(
                    expected_unit_weapons,
                    live_cfg.owner_unit_id,
                    live_cfg.source_equipment_index,
                    live_cfg.weapon_id,
                )
                if att is None:
                    raise ValueError(
                        f"CBRN delivery asset {asset_id!r} live weapon attachment "
                        f"({live_cfg.source_equipment_index}, {live_cfg.weapon_id!r}) "
                        "missing from staged loadouts",
                    )
            rounds_rem = _validate_strict_int(
                raw_asset["rounds_remaining"],
                f"delivery_assets[{asset_id!r}].rounds_remaining",
                min_value=0,
                max_value=live_cfg.rounds_available,
            )
            ready_at = _validate_finite_float(
                raw_asset["ready_at_s"],
                f"delivery_assets[{asset_id!r}].ready_at_s",
                allow_negative=False,
            )
            if expected_elapsed_s is not None and ready_at > expected_elapsed_s + live_cfg.reload_time_s + 1e-9:
                raise ValueError(
                    f"CBRN delivery asset {asset_id!r} ready_at_s {ready_at} "
                    f"exceeds plausible cooldown horizon",
                )
            staged_asset_states[asset_id] = (rounds_rem, ready_at)

        # 3. Scheduled actions + inventory conservation
        raw_actions = state["scheduled_actions"]
        if not isinstance(raw_actions, list) or len(raw_actions) != len(self._scheduled_actions):
            raise ValueError("CBRN checkpoint scheduled_actions length disagrees with schedule")
        expected_action_keys = {
            "ordinal",
            "action_id",
            "action_type",
            "asset_id",
            "due_time_s",
            "disposition",
            "authorized",
            "executed_time_s",
            "rounds_expended",
            "failure_reason",
            "effect_receipt",
        }
        expended_by_asset: dict[str, int] = {aid: 0 for aid in self._delivery_assets}
        executed_nuclear_count = 0
        staged_actions: list[dict[str, Any]] = []
        for idx, (raw_rec, live_action) in enumerate(zip(raw_actions, self._scheduled_actions)):
            if not isinstance(raw_rec, dict) or set(raw_rec) != expected_action_keys:
                raise ValueError(f"CBRN scheduled action record {idx} has invalid keys")
            if raw_rec["ordinal"] != idx or type(raw_rec["ordinal"]) is not int:
                raise ValueError(f"CBRN scheduled action record {idx} ordinal mismatch")
            if (
                raw_rec["action_id"] != live_action.action_id
                or raw_rec["action_type"] != live_action.action_type
                or raw_rec["asset_id"] != live_action.asset_id
                or not _json_equal(float(raw_rec["due_time_s"]), float(live_action.time_s))
            ):
                raise ValueError(
                    f"CBRN scheduled action record {idx} identity/schedule drifted",
                )
            authorized = _require_strict_bool(raw_rec["authorized"], f"scheduled_actions[{idx}].authorized")
            raw_disp = raw_rec["disposition"]
            try:
                disp = CBRNActionDisposition(raw_disp)
            except ValueError as exc:
                raise ValueError(
                    f"CBRN scheduled action {live_action.action_id!r} has invalid disposition {raw_disp!r}",
                ) from exc

            rounds_exp = _validate_strict_int(
                raw_rec["rounds_expended"],
                f"scheduled_actions[{idx}].rounds_expended",
                min_value=0,
            )
            exec_time = raw_rec["executed_time_s"]
            failure_reason = raw_rec["failure_reason"]
            receipt = raw_rec["effect_receipt"]

            if disp is CBRNActionDisposition.PENDING:
                if (
                    exec_time is not None
                    or rounds_exp != 0
                    or failure_reason is not None
                    or receipt is not None
                ):
                    raise ValueError(
                        f"Pending CBRN action {live_action.action_id!r} carries terminal fields",
                    )
                if (
                    expected_elapsed_s is not None
                    and (expected_tick_count is None or expected_tick_count > 0)
                    and expected_elapsed_s > 0.0
                    and live_action.time_s <= expected_elapsed_s
                ):
                    raise ValueError(
                        f"Past-due CBRN action {live_action.action_id!r} (due={live_action.time_s}) "
                        f"cannot remain pending at elapsed={expected_elapsed_s}",
                    )
            elif disp is CBRNActionDisposition.EXECUTED:
                if expected_tick_count == 0:
                    raise ValueError(
                        f"Executed CBRN action {live_action.action_id!r} cannot be executed at tick 0",
                    )
                exec_t = _validate_finite_float(
                    exec_time,
                    f"scheduled_actions[{idx}].executed_time_s",
                    allow_negative=False,
                )
                if exec_t < live_action.time_s:
                    raise ValueError(
                        f"Executed CBRN action {live_action.action_id!r} executed before due_time_s",
                    )
                if expected_elapsed_s is not None and exec_t > expected_elapsed_s:
                    raise ValueError(
                        f"Executed CBRN action {live_action.action_id!r} executed in the future",
                    )
                if rounds_exp != live_action.rounds_required:
                    raise ValueError(
                        f"Executed CBRN action {live_action.action_id!r} rounds_expended mismatch",
                    )
                if failure_reason is not None:
                    raise ValueError(
                        f"Executed CBRN action {live_action.action_id!r} must not carry failure_reason",
                    )
                if not isinstance(receipt, dict):
                    raise ValueError(
                        f"Executed CBRN action {live_action.action_id!r} requires typed effect_receipt",
                    )
                if isinstance(live_action, CBRNAgentReleaseActionConfig):
                    if receipt.get("agent_id") != live_action.agent_id or not isinstance(receipt.get("puff_id"), str):
                        raise ValueError(
                            f"Executed agent_release {live_action.action_id!r} receipt mismatch",
                        )
                else:
                    if (
                        receipt.get("nuclear_weapon_id") != live_action.nuclear_weapon_id
                        or not _json_equal(receipt.get("airburst"), live_action.airburst)
                    ):
                        raise ValueError(
                            f"Executed nuclear_detonation {live_action.action_id!r} receipt mismatch",
                        )
                    executed_nuclear_count += 1
                expended_by_asset[live_action.asset_id] += rounds_exp
            else:
                if expected_tick_count == 0:
                    raise ValueError(
                        f"Failed CBRN action {live_action.action_id!r} cannot be failed at tick 0",
                    )
                exec_t = _validate_finite_float(
                    exec_time,
                    f"scheduled_actions[{idx}].executed_time_s",
                    allow_negative=False,
                )
                if exec_t < live_action.time_s:
                    raise ValueError(
                        f"Failed CBRN action {live_action.action_id!r} failed before due_time_s",
                    )
                if expected_elapsed_s is not None and exec_t > expected_elapsed_s:
                    raise ValueError(
                        f"Failed CBRN action {live_action.action_id!r} failed in the future",
                    )
                if rounds_exp != 0 or receipt is not None:
                    raise ValueError(
                        f"Failed CBRN action {live_action.action_id!r} must have 0 rounds and null receipt",
                    )
                if not isinstance(failure_reason, str) or failure_reason not in _CBRN_FAILURE_REASONS:
                    raise ValueError(
                        f"Failed CBRN action {live_action.action_id!r} has invalid failure_reason {failure_reason!r}",
                    )

            staged_actions.append(
                {
                    "ordinal": idx,
                    "disposition": disp,
                    "authorized": authorized,
                    "executed_time_s": None if exec_time is None else float(exec_time),
                    "rounds_expended": rounds_exp,
                    "failure_reason": failure_reason,
                    "effect_receipt": copy.deepcopy(receipt),
                },
            )

        for asset_id, (rounds_rem, _ready_at) in staged_asset_states.items():
            initial_rounds = self._delivery_assets[asset_id].config.rounds_available
            if initial_rounds - rounds_rem != expended_by_asset[asset_id]:
                raise ValueError(
                    f"CBRN delivery asset {asset_id!r} inventory conservation mismatch: "
                    f"initial={initial_rounds}, remaining={rounds_rem}, "
                    f"expended={expended_by_asset[asset_id]}",
                )

        # 4. Dispersal state
        raw_disp_state = state["dispersal"]
        if not isinstance(raw_disp_state, dict) or set(raw_disp_state) != {"next_puff_id", "puffs"}:
            raise ValueError("CBRN dispersal checkpoint has invalid keys")
        next_puff_id = _validate_strict_int(
            raw_disp_state["next_puff_id"],
            "dispersal.next_puff_id",
            min_value=0,
        )
        raw_puffs = raw_disp_state["puffs"]
        if not isinstance(raw_puffs, list):
            raise ValueError("CBRN dispersal.puffs must be a list")
        seen_puff_ids: set[str] = set()
        validated_puffs: list[dict[str, Any]] = []
        expected_puff_keys = {
            "puff_id",
            "agent_id",
            "center_e",
            "center_n",
            "mass_kg",
            "release_time_s",
            "age_s",
            "initial_radius_m",
        }
        for p_idx, raw_p in enumerate(raw_puffs):
            if not isinstance(raw_p, dict) or set(raw_p) != expected_puff_keys:
                raise ValueError(f"CBRN dispersal puff {p_idx} has invalid keys")
            pid = raw_p["puff_id"]
            aid = raw_p["agent_id"]
            if not isinstance(pid, str) or not pid or pid in seen_puff_ids:
                raise ValueError(f"CBRN dispersal puff {p_idx} has invalid/duplicate puff_id")
            if not isinstance(aid, str) or not aid:
                raise ValueError(f"CBRN dispersal puff {p_idx} has invalid agent_id")
            if self._agent_registry.get(aid) is None:
                raise ValueError(
                    f"CBRN dispersal puff {p_idx} references unregistered agent {aid!r}",
                )
            seen_puff_ids.add(pid)
            radius = _validate_finite_float(raw_p["initial_radius_m"], f"puffs[{p_idx}].initial_radius_m")
            if radius <= 0.0:
                raise ValueError(f"puffs[{p_idx}].initial_radius_m must be positive")
            validated_puffs.append(
                {
                    "puff_id": pid,
                    "agent_id": aid,
                    "center_e": _validate_finite_float(raw_p["center_e"], f"puffs[{p_idx}].center_e"),
                    "center_n": _validate_finite_float(raw_p["center_n"], f"puffs[{p_idx}].center_n"),
                    "mass_kg": _validate_finite_float(raw_p["mass_kg"], f"puffs[{p_idx}].mass_kg", allow_negative=False),
                    "release_time_s": _validate_finite_float(raw_p["release_time_s"], f"puffs[{p_idx}].release_time_s", allow_negative=False),
                    "age_s": _validate_finite_float(raw_p["age_s"], f"puffs[{p_idx}].age_s", allow_negative=False),
                    "initial_radius_m": radius,
                },
            )
        staged_dispersal = {"next_puff_id": next_puff_id, "puffs": validated_puffs}

        # 5. Contamination state
        raw_cont = state["contamination"]
        expected_cont_keys = {
            "grid_shape",
            "cell_size",
            "origin_e",
            "origin_n",
            "airborne",
            "ground",
            "was_contaminated",
        }
        if not isinstance(raw_cont, dict) or set(raw_cont) != expected_cont_keys:
            raise ValueError("CBRN contamination checkpoint has invalid keys")
        raw_shape = raw_cont["grid_shape"]
        if (
            not isinstance(raw_shape, (list, tuple))
            or len(raw_shape) != 2
            or raw_shape[0] != self._contamination._rows
            or raw_shape[1] != self._contamination._cols
            or type(raw_shape[0]) is not int
            or type(raw_shape[1]) is not int
        ):
            raise ValueError("CBRN contamination grid_shape disagrees with live terrain grid")
        if (
            _validate_finite_float(raw_cont["cell_size"], "contamination.cell_size") != self._contamination._cell_size
            or _validate_finite_float(raw_cont["origin_e"], "contamination.origin_e") != self._contamination._origin_e
            or _validate_finite_float(raw_cont["origin_n"], "contamination.origin_n") != self._contamination._origin_n
        ):
            raise ValueError("CBRN contamination grid origin/cell_size disagrees with live grid")

        staged_airborne: dict[str, list[list[float]]] = {}
        staged_ground: dict[str, list[list[float]]] = {}
        for map_name, target_map in (("airborne", staged_airborne), ("ground", staged_ground)):
            raw_grids = raw_cont[map_name]
            if not isinstance(raw_grids, dict):
                raise ValueError(f"CBRN contamination.{map_name} must be a mapping")
            for aid, grid_rows in raw_grids.items():
                if not isinstance(aid, str) or not aid:
                    raise ValueError(f"CBRN contamination.{map_name} agent key invalid")
                if not isinstance(grid_rows, list) or len(grid_rows) != self._contamination._rows:
                    raise ValueError(f"CBRN contamination.{map_name}[{aid!r}] row count mismatch")
                arr = np.array(grid_rows, dtype=np.float64)
                if arr.shape != (self._contamination._rows, self._contamination._cols):
                    raise ValueError(f"CBRN contamination.{map_name}[{aid!r}] shape mismatch")
                if not np.all(np.isfinite(arr)) or np.any(arr < 0.0):
                    raise ValueError(f"CBRN contamination.{map_name}[{aid!r}] contains invalid values")
                target_map[aid] = arr.tolist()

        raw_was = raw_cont["was_contaminated"]
        if not isinstance(raw_was, dict):
            raise ValueError("CBRN contamination.was_contaminated must be a mapping")
        staged_was: dict[str, list[list[int]]] = {}
        for aid, cells in raw_was.items():
            if not isinstance(aid, str) or not aid or not isinstance(cells, list):
                raise ValueError(f"CBRN contamination.was_contaminated[{aid!r}] invalid")
            norm_cells: list[list[int]] = []
            for cell in cells:
                if not isinstance(cell, (list, tuple)) or len(cell) != 2:
                    raise ValueError("CBRN was_contaminated cell must be [row, col]")
                r = _validate_strict_int(cell[0], "was_contaminated.row", min_value=0, max_value=self._contamination._rows - 1)
                c = _validate_strict_int(cell[1], "was_contaminated.col", min_value=0, max_value=self._contamination._cols - 1)
                norm_cells.append([r, c])
            staged_was[aid] = norm_cells
        staged_contamination = {
            "grid_shape": [self._contamination._rows, self._contamination._cols],
            "cell_size": self._contamination._cell_size,
            "origin_e": self._contamination._origin_e,
            "origin_n": self._contamination._origin_n,
            "airborne": staged_airborne,
            "ground": staged_ground,
            "was_contaminated": staged_was,
        }

        # 6. Protection state
        raw_prot = state["protection"]
        if not isinstance(raw_prot, dict) or set(raw_prot) != {"config"}:
            raise ValueError("CBRN protection checkpoint has invalid keys")
        prot_cfg = ProtectionConfig.model_validate(raw_prot["config"])
        staged_protection = {"config": prot_cfg.model_dump(mode="json")}

        # 7. Casualty state
        raw_cas = state["casualty"]
        if not isinstance(raw_cas, dict) or set(raw_cas) != {"dosages"}:
            raise ValueError("CBRN casualty checkpoint has invalid keys")
        raw_dosages = raw_cas["dosages"]
        if not isinstance(raw_dosages, dict):
            raise ValueError("CBRN casualty.dosages must be a mapping")
        staged_dosages: dict[str, dict[str, Any]] = {}
        expected_dosage_keys = {
            "agent_dosages",
            "assessed_dosages",
            "radiation_dose_gy",
            "assessed_radiation_gy",
        }
        for uid, raw_d in raw_dosages.items():
            if not isinstance(uid, str) or not uid:
                raise ValueError("CBRN casualty dosage unit key invalid")
            if known_unit_ids is not None and uid not in known_unit_ids:
                raise ValueError(f"CBRN casualty dosage references unknown unit {uid!r}")
            if not isinstance(raw_d, dict) or set(raw_d) != expected_dosage_keys:
                raise ValueError(f"CBRN casualty dosage for {uid!r} has invalid keys")
            if not isinstance(raw_d["agent_dosages"], dict) or not isinstance(raw_d["assessed_dosages"], dict):
                raise ValueError(f"CBRN casualty agent dosages for {uid!r} must be mappings")
            agent_d = {
                str(aid): _validate_finite_float(v, f"dosages[{uid!r}].agent_dosages[{aid!r}]", allow_negative=False)
                for aid, v in raw_d["agent_dosages"].items()
            }
            assessed_d = {
                str(aid): _validate_finite_float(v, f"dosages[{uid!r}].assessed_dosages[{aid!r}]", allow_negative=False)
                for aid, v in raw_d["assessed_dosages"].items()
            }
            for aid, assessed_val in assessed_d.items():
                if assessed_val > agent_d.get(aid, 0.0) + 1e-9:
                    raise ValueError(
                        f"CBRN assessed_dosage exceeds cumulative dosage for ({uid!r}, {aid!r})",
                    )
            rad_gy = _validate_finite_float(raw_d["radiation_dose_gy"], f"dosages[{uid!r}].radiation_dose_gy", allow_negative=False)
            assessed_rad = _validate_finite_float(raw_d["assessed_radiation_gy"], f"dosages[{uid!r}].assessed_radiation_gy", allow_negative=False)
            if assessed_rad > rad_gy + 1e-9:
                raise ValueError(f"CBRN assessed_radiation_gy exceeds radiation_dose_gy for {uid!r}")
            staged_dosages[uid] = {
                "agent_dosages": agent_d,
                "assessed_dosages": assessed_d,
                "radiation_dose_gy": rad_gy,
                "assessed_radiation_gy": assessed_rad,
            }
        staged_casualty = {"dosages": staged_dosages}

        # 8. Decon state
        raw_decon = state["decon"]
        if not isinstance(raw_decon, dict) or set(raw_decon) != {"active_ops"}:
            raise ValueError("CBRN decon checkpoint has invalid keys")
        raw_ops = raw_decon["active_ops"]
        if not isinstance(raw_ops, list):
            raise ValueError("CBRN decon.active_ops must be a list")
        staged_ops: list[dict[str, Any]] = []
        expected_op_keys = {
            "unit_id",
            "decon_type",
            "agent_id",
            "start_time_s",
            "duration_s",
            "effectiveness",
        }
        for op_idx, raw_op in enumerate(raw_ops):
            if not isinstance(raw_op, dict) or set(raw_op) != expected_op_keys:
                raise ValueError(f"CBRN decon op {op_idx} has invalid keys")
            uid = raw_op["unit_id"]
            if not isinstance(uid, str) or not uid:
                raise ValueError(f"CBRN decon op {op_idx} unit_id invalid")
            if known_unit_ids is not None and uid not in known_unit_ids:
                raise ValueError(f"CBRN decon op {op_idx} references unknown unit {uid!r}")
            dt_int = _validate_strict_int(raw_op["decon_type"], f"decon.active_ops[{op_idx}].decon_type")
            DeconType(dt_int)
            dur = _validate_finite_float(raw_op["duration_s"], f"decon.active_ops[{op_idx}].duration_s")
            if dur <= 0.0:
                raise ValueError(f"decon.active_ops[{op_idx}].duration_s must be positive")
            eff = _validate_finite_float(raw_op["effectiveness"], f"decon.active_ops[{op_idx}].effectiveness")
            if not 0.0 <= eff <= 1.0:
                raise ValueError(f"decon.active_ops[{op_idx}].effectiveness must be in [0, 1]")
            staged_ops.append(
                {
                    "unit_id": uid,
                    "decon_type": dt_int,
                    "agent_id": str(raw_op["agent_id"]),
                    "start_time_s": _validate_finite_float(raw_op["start_time_s"], f"decon.active_ops[{op_idx}].start_time_s", allow_negative=False),
                    "duration_s": dur,
                    "effectiveness": eff,
                },
            )
        staged_decon = {"active_ops": staged_ops}

        # 9. Nuclear state
        raw_nuc = state["nuclear"]
        staged_nuclear: dict[str, Any] | None = None
        if self._nuclear is None:
            if raw_nuc is not None:
                raise ValueError("CBRN checkpoint contains nuclear state without NuclearEffectsEngine")
        else:
            if not isinstance(raw_nuc, dict) or set(raw_nuc) != {
                "detonation_count",
                "config",
                "crater_records",
            }:
                raise ValueError("CBRN nuclear checkpoint has invalid keys")
            det_count = _validate_strict_int(
                raw_nuc["detonation_count"],
                "nuclear.detonation_count",
                min_value=executed_nuclear_count,
            )
            nuc_cfg = NuclearConfig.model_validate(raw_nuc["config"])
            raw_craters = raw_nuc["crater_records"]
            if not isinstance(raw_craters, list) or len(raw_craters) > det_count:
                raise ValueError("CBRN nuclear.crater_records invalid")
            hm_data = getattr(self._heightmap, "_data", None) if self._heightmap is not None else None
            hm_shape = hm_data.shape if hm_data is not None else None
            staged_craters: list[dict[str, Any]] = []
            for cr_idx, raw_cr in enumerate(raw_craters):
                if not isinstance(raw_cr, dict) or set(raw_cr) != {
                    "heightmap_cells",
                    "classification_cells",
                }:
                    raise ValueError(f"CBRN nuclear crater record {cr_idx} has invalid keys")
                raw_hm_cells = raw_cr["heightmap_cells"]
                raw_cls_cells = raw_cr["classification_cells"]
                if not isinstance(raw_hm_cells, list) or not isinstance(raw_cls_cells, list):
                    raise ValueError(f"CBRN nuclear crater record {cr_idx} cells must be lists")
                norm_hm: list[list[Any]] = []
                for cell in raw_hm_cells:
                    if not isinstance(cell, list) or len(cell) != 4:
                        raise ValueError("CBRN crater heightmap cell must be [r, c, before, after]")
                    r = _validate_strict_int(cell[0], "crater.row", min_value=0)
                    c = _validate_strict_int(cell[1], "crater.col", min_value=0)
                    if hm_shape is not None and (r >= hm_shape[0] or c >= hm_shape[1]):
                        raise ValueError("CBRN crater heightmap cell out of bounds")
                    before_e = _validate_finite_float(cell[2], "crater.before_elev")
                    after_e = _validate_finite_float(cell[3], "crater.after_elev")
                    if after_e > before_e + 1e-9:
                        raise ValueError("CBRN crater after_elev cannot exceed before_elev")
                    norm_hm.append([r, c, before_e, after_e])
                norm_cls: list[list[int]] = []
                for cell in raw_cls_cells:
                    if not isinstance(cell, list) or len(cell) != 4:
                        raise ValueError("CBRN crater classification cell must be [r, c, before, after]")
                    norm_cls.append(
                        [
                            _validate_strict_int(cell[0], "crater_cls.row", min_value=0),
                            _validate_strict_int(cell[1], "crater_cls.col", min_value=0),
                            _validate_strict_int(cell[2], "crater_cls.before", min_value=0),
                            _validate_strict_int(cell[3], "crater_cls.after", min_value=0),
                        ],
                    )
                staged_craters.append(
                    {
                        "heightmap_cells": norm_hm,
                        "classification_cells": norm_cls,
                    },
                )
            staged_nuclear = {
                "detonation_count": det_count,
                "config": nuc_cfg.model_dump(mode="json"),
                "crater_records": staged_craters,
            }

        return CBRNStatePlan(
            owner_id=id(self),
            mopp_levels=staged_mopp,
            delivery_asset_states=staged_asset_states,
            action_records=tuple(staged_actions),
            dispersal_state=staged_dispersal,
            contamination_state=staged_contamination,
            protection_state=staged_protection,
            casualty_state=staged_casualty,
            decon_state=staged_decon,
            nuclear_state=staged_nuclear,
        )

    def commit_state(self, plan: CBRNStatePlan) -> None:
        """Commit a validated CBRN checkpoint plan atomically."""
        if not isinstance(plan, CBRNStatePlan) or plan.owner_id != id(self):
            raise ValueError("CBRN checkpoint plan belongs to another engine instance")

        self._mopp_levels = dict(plan.mopp_levels)
        for asset_id, (rounds_rem, ready_at) in plan.delivery_asset_states.items():
            asset = self._delivery_assets[asset_id]
            asset.rounds_remaining = rounds_rem
            asset.ready_at_s = ready_at
        for rec, staged in zip(self._action_records, plan.action_records):
            rec.disposition = staged["disposition"]
            rec.authorized = staged["authorized"]
            rec.executed_time_s = staged["executed_time_s"]
            rec.rounds_expended = staged["rounds_expended"]
            rec.failure_reason = staged["failure_reason"]
            rec.effect_receipt = copy.deepcopy(staged["effect_receipt"])

        self._dispersal.set_state(copy.deepcopy(plan.dispersal_state))
        self._contamination.set_state(copy.deepcopy(plan.contamination_state))
        self._protection.set_state(copy.deepcopy(plan.protection_state))
        self._casualty.set_state(copy.deepcopy(plan.casualty_state))
        self._decon.set_state(copy.deepcopy(plan.decon_state))
        if self._nuclear is not None and plan.nuclear_state is not None:
            self._nuclear.sync_terrain_from_records(
                plan.nuclear_state.get("crater_records", []),
                self._heightmap,
                self._classification,
            )
            self._nuclear.set_state(copy.deepcopy(plan.nuclear_state))

    def set_state(self, state: dict[str, Any]) -> None:
        """Validate and atomically restore CBRN engine state."""
        self.commit_state(self.stage_state(state))
