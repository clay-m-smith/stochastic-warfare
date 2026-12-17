"""Canonical identity of the catalogs actually resolved into a runtime."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from stochastic_warfare.simulation.runtime_context import SimulationContext


def _json_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _json_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _json_value(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(nested) for nested in value]
    if isinstance(value, (set, frozenset)):
        return [_json_value(nested) for nested in sorted(value, key=str)]
    if isinstance(value, Path):
        return value.as_posix()
    return value


def canonical_digest(value: Any) -> str:
    """Return the existing deterministic SHA-256 for a public typed value."""
    encoded = json.dumps(
        _json_value(value), allow_nan=False, ensure_ascii=False,
        separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _definitions(loader: Any) -> Mapping | None:
    # A standalone context may not have a catalog owner. Absence is distinct
    # from an installed but empty catalog, and never a wildcard on restore.
    return None if loader is None else loader.definitions()


def resolved_catalog_revision(context: SimulationContext) -> str:
    """Shared digest for runtime provenance and engine checkpoint admission."""
    sig = context.sig_loader
    supply = context.supply_item_loader
    return canonical_digest({
        "units": _definitions(context.unit_loader),
        "weapons": _definitions(context.weapon_loader),
        "ammunition": _definitions(context.ammo_loader),
        "sensors": _definitions(context.sensor_loader),
        "signatures": None if sig is None else {i: sig.get_profile(i) for i in sig.available_profiles()},
        "supply_items": None if supply is None else {i: supply.get_definition(i) for i in supply.available_items()},
        "commander_profiles": _definitions(context.commander_profile_loader),
        "doctrine_schools": context.school_registry.get_state()["schools"] if context.school_registry is not None else {},
        "era": context.era_config,
        "loadout_builder": context.loadout_builder.fingerprint() if context.loadout_builder is not None else None,
    })
