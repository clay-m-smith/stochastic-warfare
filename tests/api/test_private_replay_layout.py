"""Stock static handler and startup layout checks, with disposable public files."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from api.private_replay_state import replay_audit_directory, replay_state_directory
from api.replay_static import install_public_frontend
from stochastic_warfare.application_paths import ApplicationPaths, ApplicationResourceError


def _paths(root: Path, database: str | Path, bundle: Path | None) -> ApplicationPaths:
    # Use the real path resolver for custom locations, but reserve our fixture's
    # frontend/ as the stock Vite root instead of touching the actual checkout.
    paths = ApplicationPaths.discover(database_path=database, frontend_bundle=bundle, environment={})
    return replace(paths, application_root=root, frontend_bundle=bundle)


_INDEX = "<!doctype html><title>Public app</title>"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["stock", "custom", "memory"])
async def test_navigation_assets_and_api_have_distinct_owners(tmp_path: Path, layout: str) -> None:
    bundle = tmp_path / ("frontend/dist" if layout == "stock" else "site")
    database = {
        "stock": tmp_path / "data" / "example.sqlite",
        "custom": tmp_path / "example.sqlite",  # sibling, not a private directory
        "memory": ":memory:",
    }[layout]
    assets = bundle / "assets"
    assets.mkdir(parents=True)
    (bundle / "index.html").write_text(_INDEX, encoding="utf-8")
    (assets / "ui.js").write_text("/* public UI */", encoding="utf-8")
    (bundle / "vite.svg").write_text("<svg/>", encoding="utf-8")
    (bundle / "release-note.txt").write_text("not a routed asset", encoding="utf-8")

    app = FastAPI(openapi_url="/api/openapi.json")

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    install_public_frontend(app, _paths(tmp_path, database, bundle))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for url in ("/", "/index.html", "/overview/weekly", "/release-note.txt"):
            response = await client.get(url)
            assert response.status_code == 200
            assert response.text == _INDEX
        js = await client.get("/assets/ui.js")
        assert js.status_code == 200 and js.text == "/* public UI */"
        assert (await client.get("/assets/missing.js")).status_code == 404
        icon = await client.get("/vite.svg")
        assert icon.status_code == 200 and icon.text == "<svg/>"
        assert (await client.get("/api/health")).json() == {"status": "ok"}
        assert "/api/health" in (await client.get("/api/openapi.json")).json()["paths"]


@pytest.mark.asyncio
async def test_absent_bundle_keeps_api_only_behavior(tmp_path: Path) -> None:
    app = FastAPI()
    install_public_frontend(app, _paths(tmp_path, tmp_path / "state" / "example.sqlite", None))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/overview")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 200
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("location", ["bundle", "bundle/assets", "frontend/public", "frontend/dist"])
def test_overlap_refused_even_before_first_run(tmp_path: Path, location: str) -> None:
    # No built app is needed to reserve stock Vite/public and pre-build dist.
    bundle = None
    if location.startswith("bundle"):
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "index.html").write_text(_INDEX, encoding="utf-8")
    pending = tmp_path / location / "pending"
    paths = _paths(tmp_path, pending / "example.sqlite", bundle)
    with pytest.raises(ApplicationResourceError, match="Replay storage must be separate"):
        install_public_frontend(FastAPI(), paths)
    assert not pending.exists()


@pytest.mark.parametrize("store", ["identity", "audit"])
def test_public_root_cannot_be_inside_a_reserved_state_directory(tmp_path: Path, store: str) -> None:
    database = tmp_path / "example.sqlite"
    state = (replay_state_directory if store == "identity" else replay_audit_directory)(database)
    assert state is not None
    bundle = state / "site"
    bundle.mkdir(parents=True)
    paths = _paths(tmp_path, database, bundle)
    with pytest.raises(ApplicationResourceError, match="Replay storage must be separate"):
        install_public_frontend(FastAPI(), paths)
    assert set(state.iterdir()) == {bundle}
    assert not database.exists()


def test_vite_public_alias_reserves_its_destination(tmp_path: Path) -> None:
    vite = tmp_path / "frontend"
    vite.mkdir()
    shared = tmp_path / "site-content"
    (vite / "public").symlink_to(shared, target_is_directory=True)
    paths = _paths(tmp_path, shared / "new" / "example.sqlite", None)
    with pytest.raises(ApplicationResourceError, match="Replay storage must be separate"):
        install_public_frontend(FastAPI(), paths)
    assert not shared.exists()


def test_assets_must_belong_to_the_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "site"
    bundle.mkdir()
    (bundle / "index.html").write_text(_INDEX, encoding="utf-8")
    shared = tmp_path / "shared-assets"
    shared.mkdir()
    (bundle / "assets").symlink_to(shared, target_is_directory=True)
    with pytest.raises(ApplicationResourceError, match="Frontend assets must not be a symlink"):
        install_public_frontend(FastAPI(), _paths(tmp_path, ":memory:", bundle))


def test_fixed_index_must_not_be_a_shared_file(tmp_path: Path) -> None:
    bundle = tmp_path / "site"
    bundle.mkdir()
    template = tmp_path / "sample-template.html"
    template.write_text(_INDEX, encoding="utf-8")
    (bundle / "index.html").hardlink_to(template)
    with pytest.raises(ApplicationResourceError, match="regular, singly linked index"):
        install_public_frontend(FastAPI(), _paths(tmp_path, ":memory:", bundle))


def test_stock_settings_and_factory_refuse_overlap_before_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.config import ApiSettings
    from api.main import create_app

    (tmp_path / "index.html").write_text(_INDEX, encoding="utf-8")
    pending = tmp_path / "pending"
    monkeypatch.setenv("SW_API_DB_PATH", str(pending / "example.sqlite"))
    monkeypatch.setenv("SW_API_FRONTEND_DIR", str(tmp_path))
    settings = ApiSettings()

    with pytest.raises(ApplicationResourceError, match="Replay storage must be separate"):
        settings.application_paths()
    with pytest.raises(ApplicationResourceError, match="Replay storage must be separate"):
        create_app(settings)
    assert not pending.exists()
