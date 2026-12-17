"""FastAPI application factory and entry point."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Literal, Mapping

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from api import __version__
from api.config import ApiSettings
from api.database import Database
from api.dependencies import get_default_settings
from api.frame_read_access import FrameReadAuthority, FrameReadGrant, VerifiedFrameReader
from api.replay_audit import MAX_PRUNE_LEAD_SECONDS, ReplayAudit, ReplayAuditUnavailable
from api.replay_identity import ReplayOperator, ReplayPlayer
from api.replay_access_log_privacy import send_private_frame_start
from api.replay_static import install_public_frontend
from api.routers import analysis, analytics, meta, runs, scenarios, units
from api.routers.replay_auth import authenticated_replay_principal, install_local_replay_auth, session_status
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope

logger = logging.getLogger(__name__)
# Leave half the proactive window for scheduling and storage latency.
_AUDIT_PRUNE_INTERVAL_SECONDS = MAX_PRUNE_LEAD_SECONDS // 2


class _AuditCompletion(asyncio.Future[None]):
    """A one-shot completion signal. Only the audit operation may settle it."""

    def cancel(self, msg: object = None) -> bool:
        # A waiting asyncio.Task keeps its own cancellation pending until it
        # wakes. Repeated requests cannot cancel the operation or its join.
        return False

    def settle(self, work: asyncio.Future[None]) -> None:
        if work.cancelled():
            super().cancel()
        elif (error := work.exception()) is not None:
            self.set_exception(error)
        else:
            self.set_result(None)


async def _finish_audit_work(operation: Awaitable[None]) -> None:
    """Join without losing a committed decision or abandoning a worker thread."""
    work = asyncio.ensure_future(operation)
    completion = _AuditCompletion()
    work.add_done_callback(completion.settle)
    await completion


class _FrameReadApp(FastAPI):
    """Keep identity-dependent frame responses out of compliant HTTP caches."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "GET":
            await super().__call__(scope, receive, send)
            return

        async def send_response(message: Message) -> None:
            # Check the actual routing decision at emission, not the URL. This
            # boundary also sees the framework's validation and server errors,
            # without replacing their handlers or changing their status/body.
            endpoint = scope.get("endpoint")
            if message["type"] == "http.response.start" and (
                endpoint is runs.get_run_frames or (scope.get("query_string") and endpoint is self.state.replay_status_endpoint)
            ):
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
                await send_private_frame_start(send, message)
                return
            await send(message)

        await super().__call__(scope, receive, send_response)


def _local_frame_authority(request: Request, run_id: str) -> FrameReadAuthority:
    """Derive grants from the verified local account, never from the requested scope or side."""
    async def current_reader() -> VerifiedFrameReader | None:
        principal = await authenticated_replay_principal(request, run_id)
        if isinstance(principal, ReplayOperator):
            grants = frozenset({FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.PRIVILEGED_ENGINE)})
        elif isinstance(principal, ReplayPlayer):
            grants = frozenset(FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.SIDE_FOW, side=side)
                               for side in principal.sides)
        else:
            return None
        return VerifiedFrameReader(subject=principal.subject, grants=grants)

    return current_reader


async def request_validation_error_response(
    _request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Return serializable validation errors even for non-finite input."""
    errors: list[dict[str, Any]] = []
    for raw_error in exc.errors():
        error = {key: value for key, value in raw_error.items() if key != "input"}
        context = error.get("ctx")
        if isinstance(context, Mapping):
            error["ctx"] = {key: str(value) for key, value in context.items()}
        errors.append(error)
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(errors)},
    )


async def _prune_replay_audit(audit: ReplayAudit) -> None:
    try:
        await _finish_audit_work(run_in_threadpool(audit.prune, lead_seconds=MAX_PRUNE_LEAD_SECONDS))
    except ReplayAuditUnavailable:
        # No request, path or storage exception in service diagnostics. A
        # protected read still requires a successful commit of its own decision.
        logger.warning("Replay audit housekeeping unavailable")


async def _prune_while_running(audit: ReplayAudit, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), _AUDIT_PRUNE_INTERVAL_SECONDS)
        except TimeoutError:
            await _prune_replay_audit(audit)


@asynccontextmanager
async def _audit_lifespan(audit: ReplayAudit) -> AsyncIterator[None]:
    try:
        await _prune_replay_audit(audit)
        stop = asyncio.Event()
        worker = asyncio.create_task(_prune_while_running(audit, stop))
        try:
            yield
        finally:
            # Wake an idle worker, or join an in-flight prune before close.
            # Cancelling the asyncio task could abandon work in the threadpool.
            stop.set()
            await _finish_audit_work(worker)
    finally:
        await _finish_audit_work(run_in_threadpool(audit.close))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage database and run manager lifecycle."""
    from api.run_manager import RunManager

    settings: ApiSettings = app.state.settings
    paths = app.state.application_paths
    paths.prepare_output_directories()
    db = Database(os.fspath(paths.database_path))
    manager: RunManager | None = None
    try:
        await db.initialize()
        app.state.db = db
        manager = RunManager(
            db,
            data_dir=paths.catalog_root,
            max_concurrent=settings.max_concurrent_runs,
            max_stored_events=settings.max_stored_events,
            default_max_ticks=settings.default_max_ticks,
        )
        app.state.run_manager = manager
        async with _audit_lifespan(app.state.replay_audit):
            yield
    finally:
        # Graceful shutdown must finish terminal persistence before DB close.
        try:
            if manager is not None:
                logger.info(
                    "Shutting down: cancelling %d active tasks",
                    len(manager._tasks),
                )
                await manager.shutdown(timeout=5.0)
        finally:
            await db.close()


def create_app(
    settings: ApiSettings | None = None,
    *,
    frame_read_authority: FrameReadAuthority | None = None,
) -> FastAPI:
    """Build and return the configured FastAPI application."""
    if settings is None:
        settings = get_default_settings()
    paths = settings.application_paths()
    # Retain the established settings surface as an absolute compatibility
    # view while ApplicationPaths remains the single resolver/owner.
    resolved_settings = settings.model_copy(
        update={
            "data_dir": str(paths.catalog_root),
            "db_path": os.fspath(paths.database_path),
            "frontend_dir": (
                str(paths.frontend_bundle)
                if paths.frontend_bundle is not None
                else None
            ),
            "artifact_dir": str(paths.artifact_root),
        },
    )

    app = _FrameReadApp(
        title="Stochastic Warfare API",
        version=__version__,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.application_paths = paths
    # Construction is I/O-free, including for the default uvicorn app. Each
    # app has its own store even for explicit :memory: or a custom authority.
    app.state.replay_audit = ReplayAudit(paths.database_path)

    async def record_frame_decision(decision: Literal["allow", "deny"]) -> None:
        await _finish_audit_work(run_in_threadpool(app.state.replay_audit.record, decision))

    app.state.record_frame_decision = record_frame_decision
    app.add_exception_handler(
        RequestValidationError,
        request_validation_error_response,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(meta.router, prefix="/api")
    app.include_router(scenarios.router, prefix="/api")
    app.include_router(units.router, prefix="/api")
    app.include_router(runs.router, prefix="/api")
    app.include_router(analytics.router, prefix="/api")
    app.include_router(analysis.router, prefix="/api")

    if frame_read_authority is None:
        install_local_replay_auth(app, paths.database_path)
        app.state.replay_status_endpoint = session_status
        app.state.frame_authority_for_request = _local_frame_authority
    else:
        # The external seam accepts no caller-provided input and never falls
        # back to local privileges, even if the provider denies or fails.
        app.state.frame_authority_for_request = lambda _request, _run_id: frame_read_authority

        # No local issuer on this app. Reserve its endpoint so neither a local
        # login nor the SPA can report success for an unsupported operation.
        @app.api_route("/api/replay-auth/session", methods=["GET", "POST", "DELETE"], include_in_schema=False)
        async def local_session_unavailable() -> JSONResponse:
            return JSONResponse(
                {"detail": "Local replay sign-in unavailable"}, status_code=404, headers={"Cache-Control": "no-store"},
            )
        app.state.replay_status_endpoint = local_session_unavailable

    install_public_frontend(app, paths)
    return app


# Default app instance for uvicorn
app = create_app()


def run() -> None:
    """Entry point for the stochastic-warfare-api script."""
    import uvicorn

    settings = get_default_settings()
    uvicorn.run("api.main:app", host=settings.host, port=settings.port, reload=False)
