"""Strict YAML catalog loader for CBRN agents, delivery profiles, and nuclear warheads.

Loads ``data/cbrn/{agents,delivery,nuclear}/*.yaml`` into immutable validated
definitions and registers the canonical ``nuclear_fallout`` radiological agent
(Glasstone & Dolan, *The Effects of Nuclear Weapons*, 3rd ed., 1977, Ch. IX).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from stochastic_warfare.cbrn.agents import AgentCategory, AgentDefinition, AgentRegistry
from stochastic_warfare.cbrn.config import (
    _require_finite_number,
    _require_identifier,
    _require_optional_trimmed_string,
    _require_strict_bool,
)


class NuclearWeaponDefinition(BaseModel):
    """Validated nuclear warhead definition loaded from ``data/cbrn/nuclear/*.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    weapon_id: str
    display_name: str = ""
    yield_kt: float
    delivery_method: str
    airburst_capable: bool = True
    weight_kg: float

    @field_validator("weapon_id", "delivery_method", mode="before")
    @classmethod
    def _validate_ids(cls, value: Any, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("display_name", mode="before")
    @classmethod
    def _validate_display_name(cls, value: Any) -> str:
        return _require_optional_trimmed_string(value, "display_name")

    @field_validator("airburst_capable", mode="before")
    @classmethod
    def _validate_airburst(cls, value: Any) -> bool:
        return _require_strict_bool(value, "airburst_capable")

    @field_validator("yield_kt", "weight_kg", mode="before")
    @classmethod
    def _validate_positive_floats(cls, value: Any, info: Any) -> float:
        num = _require_finite_number(value, info.field_name)
        if num <= 0.0:
            raise ValueError(f"{info.field_name} must be strictly positive")
        return num


class CBRNDeliveryProfileDefinition(BaseModel):
    """Validated CBRN delivery munition profile from ``data/cbrn/delivery/*.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    delivery_id: str
    display_name: str = ""
    delivery_method: str | None = None
    delivery_type: str | None = None
    agent_capacity_kg: float | None = None
    dispersal_radius_m: float | None = None
    accuracy_cep_m: float | None = None
    release_height_m: float | None = None
    initial_cloud_radius_m: float | None = None
    release_rate_kg_per_s: float | None = None
    wind_dependent: bool | None = None
    min_wind_speed_mps: float | None = None
    max_wind_speed_mps: float | None = None
    min_range_m: float | None = None
    max_range_m: float | None = None

    @field_validator("delivery_id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        return _require_identifier(value, "delivery_id")

    @field_validator("display_name", mode="before")
    @classmethod
    def _validate_display_name(cls, value: Any) -> str:
        return _require_optional_trimmed_string(value, "display_name")

    @field_validator("delivery_method", "delivery_type", mode="before")
    @classmethod
    def _validate_optional_method(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("wind_dependent", mode="before")
    @classmethod
    def _validate_wind_dependent(cls, value: Any) -> bool | None:
        if value is None:
            return None
        return _require_strict_bool(value, "wind_dependent")

    @field_validator(
        "agent_capacity_kg",
        "dispersal_radius_m",
        "accuracy_cep_m",
        "release_height_m",
        "initial_cloud_radius_m",
        "release_rate_kg_per_s",
        "min_wind_speed_mps",
        "max_wind_speed_mps",
        "min_range_m",
        "max_range_m",
        mode="before",
    )
    @classmethod
    def _validate_optional_nonneg(cls, value: Any, info: Any) -> float | None:
        if value is None:
            return None
        num = _require_finite_number(value, info.field_name)
        if num < 0.0:
            raise ValueError(f"{info.field_name} must be non-negative")
        return num

    @property
    def effective_delivery_method(self) -> str | None:
        """Canonical delivery method identifier across modern and legacy profiles."""
        return self.delivery_method or self.delivery_type

    @property
    def effective_dispersal_radius_m(self) -> float:
        """Initial cloud dispersal radius in meters (defaults to 50 m)."""
        if self.dispersal_radius_m is not None and self.dispersal_radius_m > 0.0:
            return self.dispersal_radius_m
        if self.initial_cloud_radius_m is not None and self.initial_cloud_radius_m > 0.0:
            return self.initial_cloud_radius_m
        return 50.0


def default_nuclear_fallout_agent() -> AgentDefinition:
    """Return canonical ``nuclear_fallout`` definition (Glasstone & Dolan Ch. IX)."""
    return AgentDefinition(
        agent_id="nuclear_fallout",
        display_name="Nuclear Fallout (Mixed Fission Products)",
        category=int(AgentCategory.NUCLEAR_FALLOUT),
        lct50_mg_min_m3=0.0,
        ict50_mg_min_m3=0.0,
        ld50_mg=0.0,
        detection_threshold_mg_m3=0.0001,
        persistence_hours=24.0,
        evaporation_rate_per_c=0.0,
        decon_difficulty=0.85,
        density_kg_m3=2.5,
        vapor_pressure_kpa=0.0,
        probit_a=-14.0,
        probit_b=1.0,
        rain_washout_rate=0.15,
        soil_absorption={
            "SAND": 0.4,
            "CLAY": 0.7,
            "LOAM": 0.6,
            "ROCK": 0.1,
            "GRAVEL": 0.3,
            "PEAT": 0.7,
            "MUD": 0.5,
        },
    )


@dataclass(frozen=True)
class CBRNCatalog:
    """Loaded immutable catalog of CBRN agents, delivery profiles, and nuclear warheads."""

    agents: dict[str, AgentDefinition]
    delivery_profiles: dict[str, CBRNDeliveryProfileDefinition]
    nuclear_weapons: dict[str, NuclearWeaponDefinition]

    @classmethod
    def load(cls, data_dir: Path) -> CBRNCatalog:
        """Load and strictly validate all CBRN YAML catalogs under *data_dir*/cbrn."""
        cbrn_dir = data_dir / "cbrn"
        agents: dict[str, AgentDefinition] = {}
        agents_dir = cbrn_dir / "agents"
        if agents_dir.is_dir():
            for path in sorted(agents_dir.glob("*.yaml")):
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"CBRN agent file {path} must contain a mapping")
                defn = AgentDefinition.model_validate(raw)
                # Validate AgentCategory enum membership
                AgentCategory(defn.category)
                if defn.agent_id in agents:
                    raise ValueError(f"Duplicate CBRN agent_id {defn.agent_id!r}")
                agents[defn.agent_id] = defn

        # Register canonical nuclear_fallout agent if not authored on disk
        if "nuclear_fallout" not in agents:
            agents["nuclear_fallout"] = default_nuclear_fallout_agent()

        delivery_profiles: dict[str, CBRNDeliveryProfileDefinition] = {}
        delivery_dir = cbrn_dir / "delivery"
        if delivery_dir.is_dir():
            for path in sorted(delivery_dir.glob("*.yaml")):
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"CBRN delivery file {path} must contain a mapping")
                profile = CBRNDeliveryProfileDefinition.model_validate(raw)
                if profile.delivery_id in delivery_profiles:
                    raise ValueError(f"Duplicate CBRN delivery_id {profile.delivery_id!r}")
                delivery_profiles[profile.delivery_id] = profile

        nuclear_weapons: dict[str, NuclearWeaponDefinition] = {}
        nuclear_dir = cbrn_dir / "nuclear"
        if nuclear_dir.is_dir():
            for path in sorted(nuclear_dir.glob("*.yaml")):
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"CBRN nuclear file {path} must contain a mapping")
                weapon = NuclearWeaponDefinition.model_validate(raw)
                if weapon.weapon_id in nuclear_weapons:
                    raise ValueError(f"Duplicate CBRN nuclear weapon_id {weapon.weapon_id!r}")
                nuclear_weapons[weapon.weapon_id] = weapon

        return cls(
            agents=agents,
            delivery_profiles=delivery_profiles,
            nuclear_weapons=nuclear_weapons,
        )

    def build_agent_registry(self) -> AgentRegistry:
        """Populate a fresh AgentRegistry in deterministic sorted key order."""
        registry = AgentRegistry()
        for agent_id in sorted(self.agents):
            registry.register(self.agents[agent_id])
        return registry
