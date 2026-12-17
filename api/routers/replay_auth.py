"""Local replay sign-in. Reserve sw-replay.localhost exclusively for replay.

Host-only cookies are not port-bound. Use that browser hostname for the
packaged UI or its local Vite proxy (which must preserve Host); never point a
different local service at it. In Docker use host networking and a loopback
listener, or direct TLS: a private bridge address is not proof of a local hop.
"""

from __future__ import annotations

from datetime import datetime
from ipaddress import ip_address
import json
from pathlib import Path
import re
import sqlite3
from typing import Literal

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, SecretStr

from api.replay_identity import ReplayIdentity, ReplayOperator, ReplayPlayer, ReplayPrincipal, SESSION_SECONDS


class PairRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: SecretStr


class SignedOut(BaseModel):
    authenticated: Literal[False] = False


class SignedIn(BaseModel):
    authenticated: Literal[True] = True
    session_tag: str
    expires_at: datetime
    role: Literal["operator", "player"]
    sides: list[str]  # Only this player's grants for the requested replay; never an archive lookup.


router = APIRouter(prefix="/replay-auth", tags=["replay authentication"])
_NO_STORE = {"Cache-Control": "no-store"}
_COOKIE = "sw_replay_session"
_COOKIE_PATH = "/api"
REPLAY_HOST = "sw-replay.localhost"
_ORIGIN = re.compile(r"(https?)://([a-z0-9.-]+|\[[0-9a-f:]+\])(?::([0-9]{1,5}))?", re.ASCII)
_STATE_ERRORS = (OSError, sqlite3.Error, ValueError, OverflowError, TypeError)


def _origin(value: str) -> tuple[str, str, int] | None:
    match = _ORIGIN.fullmatch(value.lower())
    if match is None:
        return None
    scheme, host, raw_port = match.groups()
    port = int(raw_port) if raw_port else (443 if scheme == "https" else 80)
    return (scheme, host, port) if 1 <= port <= 65535 else None


def _safe_channel(request: Request, *, mutation: bool) -> bool:
    # Uvicorn's proxy middleware can rewrite BOTH scheme and peer. Its raw
    # headers remain on the ASGI scope; we do not support forwarded identity/TLS.
    if any(name == "forwarded" or name.startswith("x-forwarded-") for name in request.headers):
        return False
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    target = _origin(f"{request.scope['scheme']}://{hosts[0]}")
    if target is None:
        return False
    scheme, host, _port = target
    if host != REPLAY_HOST:
        return False
    if scheme != "https":
        if request.client is None:
            return False
        try:
            peer = ip_address(request.client.host)
        except ValueError:
            return False
        if not peer.is_loopback:
            return False

    if "cross-site" in request.headers.getlist("sec-fetch-site"):
        return False
    origins = request.headers.getlist("origin")
    if not origins:
        return not mutation
    return len(origins) == 1 and _origin(origins[0]) == target


async def _verify(request: Request, run_id: str | None = None) -> ReplayPrincipal | None:
    return await run_in_threadpool(request.app.state.replay_identity.verify, request.cookies.get(_COOKIE), run_id=run_id)


async def authenticated_replay_principal(request: Request, run_id: str | None = None) -> ReplayPrincipal | None:
    """Reverify the opaque cookie and read current grants in one private snapshot."""
    if not _safe_channel(request, mutation=False):
        return None
    try:
        return await _verify(request, run_id)
    except _STATE_ERRORS:
        return None


async def authenticated_replay_operator(request: Request) -> ReplayOperator | None:
    """The operator-only seam does not attest player sessions."""
    principal = await authenticated_replay_principal(request)
    return principal if isinstance(principal, ReplayOperator) else None


def _status(principal: ReplayPrincipal | None) -> JSONResponse:
    state = (
        SignedOut() if principal is None else SignedIn(
            session_tag=principal.session_tag, expires_at=principal.expires_at,
            role="player" if isinstance(principal, ReplayPlayer) else "operator",
            sides=sorted(principal.sides) if isinstance(principal, ReplayPlayer) else [],
        )
    )
    return JSONResponse(state.model_dump(mode="json"), headers=_NO_STORE)


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status, headers=_NO_STORE)


def _unique_fields(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("Duplicate field")
    return result


async def _pair_request(request: Request) -> PairRequest | None:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        return None
    # Avoid FastAPI's validation responses reflecting any submitted secret.
    raw = bytearray()
    async for chunk in request.stream():
        if len(chunk) + len(raw) > 512:
            return None
        raw.extend(chunk)
    try:
        return PairRequest.model_validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields))
    except ValueError:
        return None


@router.get("/session", response_model=SignedIn | SignedOut)
async def session_status(request: Request, run_id: str | None = None) -> Response:
    if not _safe_channel(request, mutation=False):
        return _status(None)
    try:
        return _status(await _verify(request, run_id))
    except _STATE_ERRORS:
        return _error(503, "Replay identity unavailable")


@router.post(
    "/session",
    response_model=SignedIn,
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": PairRequest.model_json_schema()}}},
    },
)
async def login(request: Request) -> Response:
    if not _safe_channel(request, mutation=True):
        return _error(403, "Replay sign-in requires a trusted origin and transport")
    submitted = await _pair_request(request)
    if submitted is None:
        return _error(400, "Expected a JSON pairing request")
    store: ReplayIdentity = request.app.state.replay_identity
    try:
        issued = await run_in_threadpool(store.redeem, submitted.code.get_secret_value())
    except _STATE_ERRORS:
        return _error(503, "Replay identity unavailable")
    if issued is None:
        return _error(401, "Invalid or expired pairing code")
    token, operator = issued
    response = _status(operator)
    response.set_cookie(
        _COOKIE,
        token,
        path=_COOKIE_PATH,
        max_age=SESSION_SECONDS,
        expires=operator.expires_at,
        httponly=True,
        samesite="strict",
        secure=request.scope["scheme"] == "https",
    )
    return response


@router.delete("/session", status_code=204)
async def logout(request: Request) -> Response:
    if not _safe_channel(request, mutation=True):
        return _error(403, "Replay sign-out requires a trusted origin and transport")
    store: ReplayIdentity = request.app.state.replay_identity
    try:
        await run_in_threadpool(store.revoke, request.cookies.get(_COOKIE))
    except _STATE_ERRORS:
        # Do not report success (or destroy the client's means of retrying)
        # unless server-side revocation succeeded.
        return _error(503, "Replay identity unavailable")
    response = Response(status_code=204, headers=_NO_STORE)
    response.delete_cookie(
        _COOKIE,
        path=_COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=request.scope["scheme"] == "https",
    )
    return response


def install_local_replay_auth(app: FastAPI, database_path: str | Path) -> None:
    """Mount before the SPA fallback. Does not create storage or issue a grant."""
    app.state.replay_identity = ReplayIdentity(database_path)
    app.include_router(router, prefix="/api")
