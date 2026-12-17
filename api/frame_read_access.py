"""Server-owned authorization for stored replay frames, not an identity provider."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Self

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope


def _identifier(value: str) -> str:
    if not value or value != value.strip():
        raise ValueError("expected a non-empty trimmed identifier")
    return value


Identifier = Annotated[str, AfterValidator(_identifier)]


class FrameReadGrant(BaseModel):
    """One exact archive and projection. No role, wildcard, or implied grant."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", revalidate_instances="always")
    run_id: Identifier
    scope: TargetingExposureScope
    side: Annotated[Identifier, Field(max_length=200)] | None = None

    @model_validator(mode="after")
    def _check_scope(self) -> Self:
        if (self.scope is TargetingExposureScope.SIDE_FOW) != (self.side is not None):
            raise ValueError("only a SIDE_FOW grant must name a side")
        return self


class VerifiedFrameReader(BaseModel):
    """A current principal attested by the injected authority, never by the client."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", revalidate_instances="always")
    subject: Identifier
    grants: frozenset[FrameReadGrant]


# Consult trusted request-local identity on every call. The route supplies no
# headers, query, run ID, or other caller assertions to this provider seam.
FrameReadAuthority = Callable[[], Awaitable[VerifiedFrameReader | None]]


class FrameReadDenial(BaseModel):
    """Public error envelope; contains no archive or principal information."""

    detail: str


async def authorize_frame_read(
    authority: FrameReadAuthority | None,
    *,
    run_id: str,
    scope: TargetingExposureScope | None,
    side: str | None,
) -> FrameReadGrant:
    """Return the exact server grant to project, or deny without consulting storage."""
    try:
        reader = await authority() if authority is not None else None
        if isinstance(reader, VerifiedFrameReader):
            reader = VerifiedFrameReader.model_validate(reader)
        else:
            reader = None
    except Exception:
        # Provider outage or invalid attestation: fail closed, without echoing
        # provider details or inventing a principal/grant. Do not catch cancellation.
        reader = None
    if reader is None:
        raise HTTPException(status_code=401, detail="Verified frame reader required")

    grants = [grant for grant in reader.grants if grant.run_id == run_id]
    if scope is None and side is None:
        # Default only to an unambiguous side, even if privilege was also issued.
        choices = [grant for grant in grants if grant.scope is TargetingExposureScope.SIDE_FOW]
    else:
        choices = [grant for grant in grants if grant.scope is scope and grant.side == side]
    if len(choices) != 1:
        raise HTTPException(status_code=403, detail="Frame read not permitted")
    return choices[0]
