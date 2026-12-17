"""File format for campaign-run summaries, separate from checkpoints and study verdicts."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from stochastic_warfare.core.era import Era
from stochastic_warfare.simulation.engine import PRODUCTION_TERMINAL_CONDITION_TYPES
from stochastic_warfare.simulation.terminal import TerminalOutcome, classify_terminal


_Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


@dataclass(frozen=True, slots=True)
class CampaignProjectionProvenance:
    """Run-time identity of the typed projection, not a hash of the original YAML."""

    __pydantic_config__ = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    projected_source_fingerprint: _Fingerprint
    effective_config_fingerprint: _Fingerprint
    variant_id: Literal["campaign-validation", "campaign-regression"]
    authored_registry_id: str | None
    selected_registry_id: str
    resolved_era: Era


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field in campaign result summary")
    return fields


class CampaignResultSummary(BaseModel):
    """Recorded terminal facts and source identity, not a resumable simulation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    format: Literal["campaign-run-summary-v1", "campaign-run-summary-v2"]
    seed: int = Field(ge=0)
    ticks_executed: int = Field(ge=0)
    duration_simulated_s: float = Field(ge=0)
    terminated_by: str = Field(min_length=1)
    winning_side: str
    projection_provenance: CampaignProjectionProvenance
    # None represents an absent v1 field, never a digest inferred at read time.
    catalog_revision: _Fingerprint | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def outcome(self) -> TerminalOutcome:
        """Interpret both stored formats without rewriting their original bytes."""
        return classify_terminal(self.terminated_by, self.winning_side)

    @model_validator(mode="after")
    def _check_recorded_ids(self) -> Self:
        if self.terminated_by not in PRODUCTION_TERMINAL_CONDITION_TYPES:
            raise ValueError(f"unsupported campaign terminal cause {self.terminated_by!r}")
        if self.format == "campaign-run-summary-v2" and self.catalog_revision is None:
            raise ValueError("v2 requires a recorded catalog_revision")
        if self.format == "campaign-run-summary-v1" and "catalog_revision" in self.model_fields_set:
            raise ValueError("v1 does not contain catalog_revision")
        record = self.projection_provenance
        selected = record.selected_registry_id
        if not selected or selected != selected.strip().lower():
            raise ValueError("selected registry ID must already be normalized")
        if record.authored_registry_id is None:
            if record.variant_id != "campaign-regression":
                raise ValueError("validation summary requires an authored era")
            if selected != "modern":
                raise ValueError("omitted authored era must select the default 'modern' registry ID")
        elif record.authored_registry_id != selected:
            raise ValueError("authored and selected registry IDs disagree")
        return self

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read the recorded facts without looking up an alias or reopening source YAML."""
        payload = path.read_bytes()
        # The typed JSON decoder accepts duplicate keys; don't silently choose
        # between two different era declarations in a saved result.
        json.loads(payload, object_pairs_hook=_unique_fields)
        return cls.model_validate_json(payload)

    def write_new(self, path: Path) -> None:
        """Publish complete bytes at a new name; never overwrite an earlier run."""
        if self.format != "campaign-run-summary-v2":
            raise ValueError("legacy v1 campaign summaries are read-only")
        payload = (self.model_dump_json(indent=2) + "\n").encode("utf-8")
        # model_copy(update=...) does not validate its updates. Never publish
        # bytes the strict reader would refuse.
        type(self).model_validate_json(payload)
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staged:
            staged.write(payload)
            staged.close()
            os.link(staged.name, path)
