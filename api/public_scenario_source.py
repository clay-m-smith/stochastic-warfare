"""Admit an authored YAML snapshot before exposing it as editor JSON."""

from __future__ import annotations

from datetime import date
from typing import Any

import yaml

from stochastic_warfare.core.strict_yaml import load_campaign_yaml
from stochastic_warfare.simulation.scenario_config import parse_campaign_scenario_config

HIDDEN_FIELDS = frozenset({"documented_outcomes", "sources"})


class InvalidScenarioSource(ValueError):
    """The file cannot be exposed as an unambiguous campaign configuration."""


def _editor_json(value: Any) -> Any:
    """Only JSON containers/scalars and the existing ISO date/timestamp spelling."""
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise ValueError("Public mapping keys must be strings.")
            key.encode("utf-8")
        return {key: _editor_json(nested) for key, nested in value.items()}
    if isinstance(value, list):
        return [_editor_json(nested) for nested in value]
    if isinstance(value, str):
        value.encode("utf-8")
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, date):  # includes datetime, with its offset and time
        return value.isoformat()
    raise ValueError("Not representable in editor JSON.")


def admit_public_scenario(source: bytes) -> dict[str, Any]:
    """Use the campaign parser as a gate, not as a defaults-injecting projection."""
    try:
        raw = load_campaign_yaml(source.decode("utf-8"))
    except (yaml.YAMLError, ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError) as exc:
        # PyYAML's standard scalar tag constructors can raise plain exceptions
        # (for example, KeyError for an invalid explicitly tagged Boolean).
        raise InvalidScenarioSource("Invalid scenario source.") from exc
    try:
        parse_campaign_scenario_config(raw)
        # Never pass retained data through the general diagnostic serializer:
        # it stringifies arbitrary objects and turns sets into arrays.
        return {key: value if key in HIDDEN_FIELDS else _editor_json(value) for key, value in raw.items()}
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise InvalidScenarioSource("Invalid scenario source.") from exc
