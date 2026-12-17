"""Source clock aliases and seed selection for campaign input."""

from __future__ import annotations

import re
import warnings
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import BaseModel, Field, GetJsonSchemaHandler, SerializerFunctionWrapHandler, field_validator, model_serializer, model_validator
from pydantic.json_schema import JsonSchemaValue, SkipJsonSchema
from pydantic_core import CoreSchema


def _timestamp(text: str) -> datetime:
    # Use the original ISO parser for both basic and extended spellings.
    # Only check the information that parser would silently truncate.
    if any(tail.strip("0") for tail in re.findall(r"[.,][0-9]{6}([0-9]+)", text)):
        raise ValueError("timestamp is not representable by the microsecond clock")
    parsed = datetime.fromisoformat(text)
    # Python also accepts nonstandard fractional zone offsets but treats a
    # signed offset below one second as UTC. Never admit that lossy alias.
    if parsed.utcoffset() == timedelta(0):
        offset = re.search(r"[+-][0:]+[.,]([0-9]+)$", text)
        if offset and offset[1].strip("0"):
            raise ValueError("subsecond time-zone offset would be lost")
    return parsed


def normalize_campaign_start(raw: Any) -> Any:
    """Consume the legacy spelling before filtering keys or JSON-encoding YAML datetimes."""
    if not isinstance(raw, Mapping) or "start_time" not in raw:
        return raw
    value = raw["start_time"]
    try:
        stamp = _timestamp(value) if isinstance(value, str) else value
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            raise ValueError
        instant = stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("start_time must be a timezone-aware ISO datetime representable in microseconds") from exc
    normalized = dict(raw)
    del normalized["start_time"]
    if "date" not in normalized:
        normalized["date"] = instant.isoformat().replace("+00:00", "Z")
    else:
        # Date-only campaigns start at midnight UTC; naive T timestamps have
        # historically meant UTC for `date`, but never for legacy `start_time`.
        canonical = normalized["date"]
        try:
            if isinstance(canonical, (datetime, date)):
                canonical = canonical.isoformat()
            if not isinstance(canonical, str):
                raise ValueError
            if re.fullmatch(r"\d{4}-\d\d-\d\d", canonical):
                dt = datetime.combine(date.fromisoformat(canonical), datetime.min.time())
            else:
                dt = _timestamp(canonical)
                # Keep the execution parser's T separator even on YAML's
                # space-separated timestamp spelling.
                if "T" not in canonical or " " in canonical:
                    canonical = dt.isoformat()
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt.astimezone(timezone.utc) != instant:
                raise ValueError
            normalized["date"] = canonical
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"date {canonical!r} and start_time {value!r} must denote the same instant") from exc
    return normalized


class CampaignInputIdentity(BaseModel):
    # Prepared source_config_json preserves the original name/date order.
    name: str
    date: str
    master_seed: Annotated[int, Field(strict=True, ge=0)] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, exclude_if=lambda seed: seed is None,
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_start(cls, raw: Any) -> Any:
        return normalize_campaign_start(raw)

    @field_validator("master_seed", mode="before")
    @classmethod
    def _check_source_seed(cls, value: Any) -> int:
        if type(value) is not int or value < 0:
            raise ValueError("master_seed must be a non-negative strict integer")
        return value

    def check_source_identity_edits(self) -> None:
        # Pydantic assignment/model_copy can bypass validation. Don't let
        # exclusion of absent seeds erase an authored null on save/reload.
        if self.master_seed is not None or "master_seed" in self.model_fields_set:
            self._check_source_seed(self.master_seed)
        if "start_time" in self.__dict__:
            raise ValueError("start_time is an input alias; edit the normalized date on typed configs")

    @model_serializer(mode="wrap")
    def _dump_identity(self, handler: SerializerFunctionWrapHandler):
        self.check_source_identity_edits()
        return handler(self)

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        if handler.mode == "validation":
            root = handler.resolve_ref_schema(schema)
            root["properties"]["start_time"] = {"type": "string", "format": "date-time"}
            root["required"] = [name for name in root["required"] if name != "date"]
            root.setdefault("allOf", []).append({"anyOf": [{"required": ["date"]}, {"required": ["start_time"]}]})
        return schema

    def resolve_run_seed(self, requested: int | None, *, allow_override: bool = False) -> int:
        """A validation conflict is an error; a deliberate general-run override is reported."""
        if requested is None:
            return 42 if self.master_seed is None else self.master_seed
        if type(requested) is not int or requested < 0:
            raise ValueError("seed must be a non-negative strict integer")
        if self.master_seed is not None and self.master_seed != requested:
            message = f"explicit run seed {requested} conflicts with source master_seed {self.master_seed}"
            if not allow_override:
                raise ValueError(message)
            warnings.warn(f"{message}; using explicit run seed", UserWarning, stacklevel=2)
        return requested
