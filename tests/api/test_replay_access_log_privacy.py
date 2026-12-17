"""A routed frame decision must not acquire a second, identifying access record."""
from __future__ import annotations

import asyncio
import logging
import socket
from http.client import HTTPConnection
from pathlib import Path

import pytest
import uvicorn
from starlette.types import Message

from api.config import ApiSettings
from api.frame_read_access import FrameReadGrant, VerifiedFrameReader
from api.main import create_app
from api.replay_access_log_privacy import send_private_frame_start
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope


@pytest.mark.asyncio
async def test_uvicorn_logs_health_but_neither_frame_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # Count even unexpected access records, but never retain the request line.
    seen: list[bool] = []

    class Observe(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append("/api/health/live" in record.getMessage())

    logger = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(logger, "handlers", [Observe()])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "filters", [])
    caplog.set_level(logging.INFO, logger="uvicorn.access")

    reader: VerifiedFrameReader | None = None

    async def authority() -> VerifiedFrameReader | None:
        return reader

    app = create_app(
        ApiSettings(db_path=":memory:", artifact_dir=str(tmp_path)),
        frame_read_authority=authority,
    )
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, ws="none"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()

        def get(path: str) -> tuple[int, str | None]:
            connection = HTTPConnection(host, port, timeout=10)
            try:
                connection.request("GET", path)
                response = connection.getresponse()
                response.read()
                return response.status, response.getheader("Cache-Control")
            finally:
                connection.close()

        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            path = "/api/runs/fixture/frames"
            assert await asyncio.to_thread(get, path) == (401, "no-store")
            # Server-provided synthetic grant for an absent archive. A genuine
            # allow reaches the ordinary 404 without constructing a job or data.
            reader = VerifiedFrameReader(subject="fixture", grants=frozenset({
                FrameReadGrant(run_id="fixture", scope=TargetingExposureScope.SIDE_FOW, side="fixture"),
            }))
            assert await asyncio.to_thread(get, path) == (404, "no-store")
            # The scoped stock-status URL must not reintroduce the archive ID
            # into access logs, including when a custom app declines that route.
            assert await asyncio.to_thread(get, "/api/replay-auth/session?run_id=fixture") == (404, "no-store")
            assert (await asyncio.to_thread(get, "/api/health/live"))[0] == 200
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=15)

    assert seen == [True]


@pytest.mark.asyncio
async def test_inherited_context_and_failed_send_do_not_quiet_other_work(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logger, "filters", [])
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    # uvicorn.access may have a non-propagating parent in this process.
    monkeypatch.setattr(logging.getLogger("uvicorn"), "propagate", True)

    async def other_request() -> None:
        logger.info("unrelated send")

    async def failed_send(_: Message) -> None:
        logger.info("protected send")
        await asyncio.create_task(other_request())
        raise OSError("transport closed")

    for _ in range(2):
        with pytest.raises(OSError, match="transport closed"):
            await send_private_frame_start(failed_send, {"type": "http.response.start", "status": 200})
        logger.info("after failure")

    assert len(logger.filters) == 1
    assert [r.msg for r in caplog.records if r.name == logger.name] == ["unrelated send", "after failure"] * 2
