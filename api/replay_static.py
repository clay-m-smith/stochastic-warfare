"""Keep host-side replay storage separate from the stock frontend."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from starlette.routing import Match
from starlette.types import Scope

from api.private_replay_state import replay_audit_directory, replay_state_directory
from stochastic_warfare.application_paths import ApplicationPaths, ApplicationResourceError


def validate_private_replay_layout(paths: ApplicationPaths) -> None:
    """Reject overlapping roots before creating state, even before a Vite build."""
    db = paths.database_path
    if db == Path(":memory:"):  # No filesystem state to expose.
        return
    private = tuple(
        p.resolve() for p in (db, replay_state_directory(db), replay_audit_directory(db)) if p is not None
    )
    frontend = paths.application_root / "frontend"
    # The stock dev launcher serves frontend/, including public/. Dist may not
    # exist yet, or any of these roots may be aliases to other directories.
    public = [frontend, frontend / "public", frontend / "dist", frontend / "dist/assets"]
    if paths.frontend_bundle is not None:
        public.extend((paths.frontend_bundle, paths.frontend_bundle / "assets"))
    for root in public:
        root = root.resolve()
        if any(root.is_relative_to(p) or p.is_relative_to(root) for p in private):
            raise ApplicationResourceError("Replay storage must be separate from frontend files")


class _NavigationRoute(APIRoute):
    """Leave API and asset paths to the router, including 404/405 and redirects."""

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        match, child = super().matches(scope)
        if match != Match.NONE and child["path_params"]["full_path"].partition("/")[0] in {"api", "assets"}:
            return Match.NONE, {}
        return match, child


class _BundleFiles(StaticFiles):
    """Serve only regular, singly linked files within this approved directory."""

    def __init__(self, directory: Path) -> None:
        self.root = directory.resolve(strict=True)
        super().__init__(directory=self.root, follow_symlink=False)

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        name, info = super().lookup_path(path)
        if (
            info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not Path(name).is_relative_to(self.root)
        ):
            return "", None
        return name, info


def install_public_frontend(app: FastAPI, paths: ApplicationPaths) -> None:
    """Register last, after API routes but before lifespan starts or files are made."""
    validate_private_replay_layout(paths)
    if paths.frontend_bundle is None:
        return

    bundle = _BundleFiles(paths.frontend_bundle)
    # Only these shipped names are served outside /assets. In particular the
    # SPA fallback never turns a requested navigation path into a filename.
    for name in ("index.html", "vite.svg", "assets"):
        if (bundle.root / name).is_symlink():
            raise ApplicationResourceError(f"Frontend {name} must not be a symlink")
    if bundle.lookup_path("index.html")[1] is None:
        raise ApplicationResourceError("Frontend bundle requires a regular, singly linked index.html")

    assets = bundle.root / "assets"
    if assets.is_dir():
        app.mount("/assets", _BundleFiles(assets), name="static-assets")

    @app.get("/vite.svg", include_in_schema=False)
    async def frontend_icon(request: Request) -> Response:
        return await bundle.get_response("vite.svg", request.scope)

    async def spa_index(request: Request) -> Response:
        return await bundle.get_response("index.html", request.scope)

    app.router.add_api_route(
        "/{full_path:path}", spa_index, methods=["GET"],
        route_class_override=_NavigationRoute, include_in_schema=False,
    )
