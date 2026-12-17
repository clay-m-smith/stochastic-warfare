"""Strict, dependency-neutral configuration schemas for scheduled CBRN actions.

Every model rejects unknown fields, non-finite numbers, boolean/integer aliasing,
and untrimmed identifiers so invalid scenario declarations fail closed before
runtime construction or ``ModuleId.CBRN`` RNG allocation.

Doctrinal & physical references:
- JP 3-72, *Nuclear Operations* (nuclear release requires National Command
  Authority authorization).
- JP 3-11 / FM 3-11, *Operations in CBRN Environments*, and ATP 3-11.32,
  *Multi-Service TTP for CBRN Protection* (MOPP 0-4, CBR release authority).
"""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


CBRNAuthorizationLevel = Literal[
    "theater_command",
    "national_command_authority",
]

CBRNDeliveryMethod = Literal[
    "artillery",
    "missile",
    "aerial",
    "mortar",
    "rocket",
]

CBRNPayloadKind = Literal[
    "chemical_biological_radiological",
    "nuclear",
]


def _require_identifier(value: Any, field_name: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{field_name} must be a non-empty strict string")
    if value != value.strip():
        raise ValueError(f"{field_name} must not contain surrounding whitespace")
    return value


def _require_optional_trimmed_string(value: Any, field_name: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{field_name} must be a strict string")
    if value != value.strip():
        raise ValueError(f"{field_name} must not contain surrounding whitespace")
    return value


def _require_strict_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be boolean")
    return value


def _require_strict_int(value: Any, field_name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be a strict integer")
    return value


def _require_finite_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    try:
        normalized = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite number") from exc
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be a finite number")
    return normalized


def _require_enu_position(value: Any, field_name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) not in {2, 3}:
        raise ValueError(f"{field_name} must be a 2- or 3-element ENU coordinate list")
    coords: list[float] = []
    for idx, elem in enumerate(value):
        coords.append(_require_finite_number(elem, f"{field_name}[{idx}]"))
    return coords


class CBRNAuthorizationConfig(BaseModel):
    """Explicit command release authorization for a scheduled CBRN action."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )

    authorized: bool
    level: CBRNAuthorizationLevel
    authority_id: str
    order_reference: str = ""

    @field_validator("authorized", mode="before")
    @classmethod
    def _validate_authorized(cls, value: Any) -> bool:
        return _require_strict_bool(value, "authorized")

    @field_validator("authority_id", mode="before")
    @classmethod
    def _validate_authority_id(cls, value: Any) -> str:
        return _require_identifier(value, "authority_id")

    @field_validator("order_reference", mode="before")
    @classmethod
    def _validate_order_reference(cls, value: Any) -> str:
        return _require_optional_trimmed_string(value, "order_reference")


class CBRNDeliveryAssetConfig(BaseModel):
    """Finite CBRN special-munitions delivery asset bound to one live weapon."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )

    asset_id: str
    owner_side: str
    owner_unit_id: str
    source_equipment_index: int
    weapon_id: str
    delivery_method: CBRNDeliveryMethod
    delivery_profile_id: str | None = None
    payload_kind: CBRNPayloadKind
    allowed_agent_ids: list[str] = Field(default_factory=list)
    nuclear_weapon_id: str | None = None
    rounds_available: int
    reload_time_s: float = 0.0

    @field_validator(
        "asset_id",
        "owner_side",
        "owner_unit_id",
        "weapon_id",
        mode="before",
    )
    @classmethod
    def _validate_identifiers(cls, value: Any, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("delivery_profile_id", "nuclear_weapon_id", mode="before")
    @classmethod
    def _validate_optional_identifiers(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("source_equipment_index", mode="before")
    @classmethod
    def _validate_source_equipment_index(cls, value: Any) -> int:
        idx = _require_strict_int(value, "source_equipment_index")
        if idx < 0:
            raise ValueError("source_equipment_index must be non-negative")
        return idx

    @field_validator("rounds_available", mode="before")
    @classmethod
    def _validate_rounds_available(cls, value: Any) -> int:
        rounds = _require_strict_int(value, "rounds_available")
        if rounds < 1:
            raise ValueError("rounds_available must be at least 1")
        return rounds

    @field_validator("reload_time_s", mode="before")
    @classmethod
    def _validate_reload_time(cls, value: Any) -> float:
        reload_s = _require_finite_number(value, "reload_time_s")
        if reload_s < 0.0:
            raise ValueError("reload_time_s must be non-negative")
        return reload_s

    @field_validator("allowed_agent_ids", mode="before")
    @classmethod
    def _validate_allowed_agent_ids(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            raise ValueError("allowed_agent_ids must be a list")
        ids = [_require_identifier(item, "allowed_agent_ids entry") for item in value]
        if len(ids) != len(set(ids)):
            raise ValueError("allowed_agent_ids must not contain duplicates")
        return ids

    @model_validator(mode="after")
    def _validate_payload_consistency(self) -> CBRNDeliveryAssetConfig:
        if self.payload_kind == "chemical_biological_radiological":
            if not self.allowed_agent_ids:
                raise ValueError(
                    "chemical_biological_radiological delivery asset requires "
                    "at least one entry in allowed_agent_ids",
                )
            if self.nuclear_weapon_id is not None:
                raise ValueError(
                    "chemical_biological_radiological delivery asset must not "
                    "declare nuclear_weapon_id",
                )
        else:
            if self.nuclear_weapon_id is None:
                raise ValueError(
                    "nuclear delivery asset requires nuclear_weapon_id",
                )
            if self.allowed_agent_ids:
                raise ValueError(
                    "nuclear delivery asset must not declare allowed_agent_ids",
                )
        return self


class CBRNAgentReleaseActionConfig(BaseModel):
    """Scheduled chemical, biological, or radiological agent release action."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )

    action_type: Literal["agent_release"] = "agent_release"
    action_id: str
    asset_id: str
    agent_id: str
    target_position: list[float]
    time_s: float
    quantity_kg: float
    rounds_required: int = 1
    authorization: CBRNAuthorizationConfig

    @field_validator("action_id", "asset_id", "agent_id", mode="before")
    @classmethod
    def _validate_identifiers(cls, value: Any, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("target_position", mode="before")
    @classmethod
    def _validate_target_position(cls, value: Any) -> list[float]:
        return _require_enu_position(value, "target_position")

    @field_validator("time_s", mode="before")
    @classmethod
    def _validate_time_s(cls, value: Any) -> float:
        t = _require_finite_number(value, "time_s")
        if t < 0.0:
            raise ValueError("time_s must be non-negative")
        return t

    @field_validator("quantity_kg", mode="before")
    @classmethod
    def _validate_quantity_kg(cls, value: Any) -> float:
        qty = _require_finite_number(value, "quantity_kg")
        if qty <= 0.0:
            raise ValueError("quantity_kg must be strictly positive")
        return qty

    @field_validator("rounds_required", mode="before")
    @classmethod
    def _validate_rounds_required(cls, value: Any) -> int:
        rounds = _require_strict_int(value, "rounds_required")
        if rounds < 1:
            raise ValueError("rounds_required must be at least 1")
        return rounds


class CBRNNuclearDetonationActionConfig(BaseModel):
    """Scheduled nuclear weapon detonation action (requires NCA authorization)."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )

    action_type: Literal["nuclear_detonation"] = "nuclear_detonation"
    action_id: str
    asset_id: str
    nuclear_weapon_id: str
    target_position: list[float]
    time_s: float
    yield_kt: float
    airburst: bool
    rounds_required: int = 1
    authorization: CBRNAuthorizationConfig

    @field_validator("action_id", "asset_id", "nuclear_weapon_id", mode="before")
    @classmethod
    def _validate_identifiers(cls, value: Any, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("target_position", mode="before")
    @classmethod
    def _validate_target_position(cls, value: Any) -> list[float]:
        return _require_enu_position(value, "target_position")

    @field_validator("time_s", mode="before")
    @classmethod
    def _validate_time_s(cls, value: Any) -> float:
        t = _require_finite_number(value, "time_s")
        if t < 0.0:
            raise ValueError("time_s must be non-negative")
        return t

    @field_validator("yield_kt", mode="before")
    @classmethod
    def _validate_yield_kt(cls, value: Any) -> float:
        y = _require_finite_number(value, "yield_kt")
        if y <= 0.0:
            raise ValueError("yield_kt must be strictly positive")
        return y

    @field_validator("airburst", mode="before")
    @classmethod
    def _validate_airburst(cls, value: Any) -> bool:
        return _require_strict_bool(value, "airburst")

    @field_validator("rounds_required", mode="before")
    @classmethod
    def _validate_rounds_required(cls, value: Any) -> int:
        rounds = _require_strict_int(value, "rounds_required")
        if rounds != 1:
            raise ValueError("nuclear_detonation rounds_required must be exactly 1")
        return rounds

    @model_validator(mode="after")
    def _require_nca_level(self) -> CBRNNuclearDetonationActionConfig:
        # JP 3-72: Nuclear weapon release requires National Command Authority.
        if self.authorization.level != "national_command_authority":
            raise ValueError(
                "nuclear_detonation requires authorization.level="
                "'national_command_authority' (JP 3-72)",
            )
        return self


ScheduledCBRNActionConfig = Annotated[
    CBRNAgentReleaseActionConfig | CBRNNuclearDetonationActionConfig,
    Field(discriminator="action_type"),
]


class CBRNScenarioConfig(BaseModel):
    """Strict typed scenario configuration for the CBRN runtime."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )

    enable_cbrn: bool = False
    update_interval_s: float = 10.0
    auto_mopp_response: bool = True
    default_mopp_level: int = 0
    fallback_wind_speed_mps: float = 2.0
    fallback_wind_direction_rad: float = 0.0
    fallback_cloud_cover: float = 0.5
    delivery_assets: list[CBRNDeliveryAssetConfig] = Field(default_factory=list)
    scheduled_actions: list[ScheduledCBRNActionConfig] = Field(default_factory=list)

    @field_validator("enable_cbrn", "auto_mopp_response", mode="before")
    @classmethod
    def _validate_booleans(cls, value: Any, info: Any) -> bool:
        return _require_strict_bool(value, info.field_name)

    @field_validator("default_mopp_level", mode="before")
    @classmethod
    def _validate_default_mopp_level(cls, value: Any) -> int:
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
    def _validate_floats(cls, value: Any, info: Any) -> float:
        return _require_finite_number(value, info.field_name)

    @field_validator("delivery_assets", "scheduled_actions", mode="before")
    @classmethod
    def _validate_lists(cls, value: Any, info: Any) -> Any:
        if not isinstance(value, list):
            raise ValueError(f"{info.field_name} must be a list")
        return value

    @model_validator(mode="after")
    def _validate_contract(self) -> CBRNScenarioConfig:
        if self.update_interval_s <= 0.0:
            raise ValueError("update_interval_s must be strictly positive")
        if self.fallback_wind_speed_mps < 0.0:
            raise ValueError("fallback_wind_speed_mps must be non-negative")
        if not 0.0 <= self.fallback_cloud_cover <= 1.0:
            raise ValueError("fallback_cloud_cover must be in [0.0, 1.0]")

        assets_by_id: dict[str, CBRNDeliveryAssetConfig] = {}
        seen_weapon_racks: set[tuple[str, int, str, str]] = set()
        for asset in self.delivery_assets:
            if asset.asset_id in assets_by_id:
                raise ValueError(f"duplicate delivery asset_id {asset.asset_id!r}")
            rack_key = (
                asset.owner_unit_id,
                asset.source_equipment_index,
                asset.weapon_id,
                asset.payload_kind,
            )
            if rack_key in seen_weapon_racks:
                raise ValueError(
                    "duplicate CBRN delivery asset binding for "
                    f"{rack_key!r}",
                )
            seen_weapon_racks.add(rack_key)
            assets_by_id[asset.asset_id] = asset

        seen_action_ids: set[str] = set()
        prev_sort_key: tuple[float, str, str] | None = None
        for action in self.scheduled_actions:
            if action.action_id in seen_action_ids:
                raise ValueError(f"duplicate scheduled CBRN action_id {action.action_id!r}")
            seen_action_ids.add(action.action_id)

            sort_key = (action.time_s, action.action_type, action.action_id)
            if prev_sort_key is not None and sort_key <= prev_sort_key:
                raise ValueError(
                    "scheduled_actions must be strictly ordered by "
                    "(time_s, action_type, action_id); "
                    f"got {sort_key!r} after {prev_sort_key!r}",
                )
            prev_sort_key = sort_key

            asset = assets_by_id.get(action.asset_id)
            if asset is None:
                raise ValueError(
                    f"scheduled CBRN action {action.action_id!r} references "
                    f"unknown delivery asset {action.asset_id!r}",
                )
            if isinstance(action, CBRNAgentReleaseActionConfig):
                if asset.payload_kind != "chemical_biological_radiological":
                    raise ValueError(
                        f"agent_release action {action.action_id!r} cannot use "
                        f"nuclear delivery asset {asset.asset_id!r}",
                    )
                if action.agent_id not in asset.allowed_agent_ids:
                    raise ValueError(
                        f"agent_release action {action.action_id!r} agent "
                        f"{action.agent_id!r} is not loaded on asset "
                        f"{asset.asset_id!r}",
                    )
            else:
                if asset.payload_kind != "nuclear":
                    raise ValueError(
                        f"nuclear_detonation action {action.action_id!r} cannot use "
                        f"non-nuclear delivery asset {asset.asset_id!r}",
                    )
                if asset.nuclear_weapon_id != action.nuclear_weapon_id:
                    raise ValueError(
                        f"nuclear_detonation action {action.action_id!r} warhead "
                        f"{action.nuclear_weapon_id!r} does not match asset "
                        f"{asset.asset_id!r} warhead {asset.nuclear_weapon_id!r}",
                    )
            if action.rounds_required > asset.rounds_available:
                raise ValueError(
                    f"scheduled CBRN action {action.action_id!r} requires "
                    f"{action.rounds_required} rounds, exceeding asset "
                    f"{asset.asset_id!r} rounds_available={asset.rounds_available}",
                )

        return self
