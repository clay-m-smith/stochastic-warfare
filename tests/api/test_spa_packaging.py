"""Phase 39 tests: frame interval, __main__, static serving, terrain types."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest


# ── 39b: Frame interval ─────────────────────────────────────────────────


class TestFrameInterval:
    """Verify configurable frame_interval in RunSubmitRequest."""

    def test_schema_accepts_frame_interval(self):
        from api.schemas import RunSubmitRequest

        req = RunSubmitRequest(scenario="test", frame_interval=10)
        assert req.frame_interval == 10

    def test_schema_defaults_frame_interval_to_none(self):
        from api.schemas import RunSubmitRequest

        req = RunSubmitRequest(scenario="test")
        assert req.frame_interval is None


# ── 39c: __main__ ────────────────────────────────────────────────────────


class TestMainModule:
    """Verify api/__main__.py is importable."""

    @pytest.mark.test_evidence("structural_only")
    def test_main_module_import_does_not_raise_structural_diagnostic(
        self,
    ):
        """Structural import diagnostic only; it makes no runtime claim."""
        module = importlib.import_module("api.__main__")
        assert module.__name__ == "api.__main__"


# ── 39c: Static file serving & SPA fallback ─────────────────────────────


@pytest.mark.asyncio
async def test_spa_fallback_serves_only_navigation(tmp_path: Path):
    from httpx import ASGITransport, AsyncClient

    from api.config import ApiSettings
    from api.main import create_app

    index = "<!doctype html><title>Routing fixture</title>"
    (tmp_path / "index.html").write_text(index, encoding="utf-8")
    app = create_app(ApiSettings(frontend_dir=str(tmp_path), db_path=":memory:"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/", "/scenarios/foo", "/apiary", "/assets-library"):
            response = await client.get(path)
            assert response.status_code == 200 and response.text == index, path

        for path in ("/api", "/api/no-such-endpoint", "/assets/missing.js"):
            response = await client.get(path)
            assert response.status_code == 404, path
            assert response.json() == {"detail": "Not Found"}

        wrong_method = await client.get("/api/analysis/compare")
        assert wrong_method.status_code == 405
        assert wrong_method.headers["allow"] == "POST"
        redirect = await client.get("/api/health/live/?probe=1")
        assert redirect.status_code == 307
        assert redirect.headers["location"] == "http://test/api/health/live?probe=1"


@pytest.mark.asyncio
async def test_api_routes_take_precedence(client):
    """GET /api/health returns JSON, not index.html."""
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"


def test_openapi_remains_available_with_spa_fallback(
    tmp_path: Path,
):
    """The built frontend catch-all must not break OpenAPI generation."""
    from api.config import ApiSettings
    from api.main import create_app

    frontend_dist = tmp_path / "frontend-dist"
    frontend_dist.mkdir()
    (frontend_dist / "index.html").write_text(
        "<!doctype html><title>test</title>",
        encoding="utf-8",
    )
    payload = create_app(
        ApiSettings(frontend_dir=str(frontend_dist)),
    ).openapi()

    assert payload["openapi"].startswith("3.")
    assert payload["info"]["title"] == "Stochastic Warfare API"


# ── 39d: Terrain types from LandCover enum ──────────────────────────────


@pytest.mark.asyncio
async def test_terrain_types_from_enum(client):
    """GET /api/meta/terrain-types returns LandCover enum names."""
    resp = await client.get("/api/meta/terrain-types")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert len(data) > 0
    # Should contain LandCover enum member names
    assert "OPEN" in data
