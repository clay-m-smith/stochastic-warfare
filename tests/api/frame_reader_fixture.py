"""Opt-in client for tests that read specific stored frame projections."""

import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from api.config import ApiSettings
from api.frame_read_access import FrameReadGrant, VerifiedFrameReader
from api.main import create_app
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope


@pytest_asyncio.fixture
async def frame_reader_client(settings: ApiSettings):
    reader: VerifiedFrameReader | None = None

    async def current_reader() -> VerifiedFrameReader | None:
        return reader

    def grant(run_id: str, *, privileged: bool = False, side: str | None = None) -> None:
        """Replace this test's grants; no grant is derived from an HTTP request."""
        nonlocal reader
        grants = set()
        if privileged:
            grants.add(FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.PRIVILEGED_ENGINE))
        if side is not None:
            grants.add(FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.SIDE_FOW, side=side))
        reader = VerifiedFrameReader(subject="test-archive-reader", grants=frozenset(grants))

    app = create_app(settings, frame_read_authority=current_reader)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, grant
