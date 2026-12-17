"""Meta/health endpoints."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Response

from api import __version__
from api.config import ApiSettings
from api.database import Database
from api.dependencies import get_db, get_settings
from api.meta_catalog import meta_subdirectories, meta_weapon_roots, meta_yaml_files, read_meta_yaml
from api.scenarios import CatalogDiscoveryUnavailable, scan_scenarios, scan_units
from api.schemas import (
    CATALOG_DISCOVERY_RESPONSES,
    CatalogReadError,
    CommanderInfo,
    EraCommanderChoice,
    EraInfo,
    HealthLiveResponse,
    HealthReadyResponse,
    HealthResponse,
    PerformanceFlagSupportInfo,
    SchoolInfo,
    WeaponDetail,
    WeaponSummary,
)

router = APIRouter(tags=["meta"])


@router.get("/health", response_model=HealthResponse, responses=CATALOG_DISCOVERY_RESPONSES)
async def health(settings: ApiSettings = Depends(get_settings)) -> HealthResponse:
    data_dir = Path(settings.data_dir)
    scenarios = scan_scenarios(data_dir)
    units = scan_units(data_dir)
    return HealthResponse(
        status="ok",
        version=__version__,
        scenario_count=len(scenarios),
        unit_count=len(units),
    )


@router.get("/health/live", response_model=HealthLiveResponse)
async def health_live() -> HealthLiveResponse:
    """Liveness probe — instant 200, no external checks."""
    return HealthLiveResponse(status="ok")


@router.get(
    "/health/ready",
    response_model=HealthReadyResponse,
    responses={
        503: {"model": HealthReadyResponse | CatalogReadError, "description": "Database or catalog unavailable."},
    },
)
async def health_ready(
    response: Response,
    settings: ApiSettings = Depends(get_settings),
    db: Database = Depends(get_db),
) -> HealthReadyResponse:
    """Readiness probe — DB connectivity + cached scenario/unit counts."""
    try:
        cursor = await db.conn.execute("SELECT 1")
        await cursor.close()
        db_ok = True
    except (sqlite3.Error, RuntimeError, ValueError):
        # SQLite failure, absent Database.conn, or closed aiosqlite connection.
        db_ok = False
    if not db_ok:
        response.status_code = 503
    scenarios = scan_scenarios(Path(settings.data_dir))
    units = scan_units(Path(settings.data_dir))
    return HealthReadyResponse(
        status="ok" if db_ok else "degraded",
        version=__version__,
        scenario_count=len(scenarios),
        unit_count=len(units),
        db_connected=db_ok,
    )


@router.get("/meta/eras", response_model=list[EraInfo])
async def list_eras() -> list[EraInfo]:
    from stochastic_warfare.core.era import Era, registered_era_metadata

    builtin_names = {era.value: era.name for era in Era}
    return [
        EraInfo(
            name=builtin_names.get(era_id, era_id),
            value=era_id,
            disabled_modules=list(disabled_modules),
        )
        for era_id, disabled_modules in registered_era_metadata()
    ]


@router.get("/meta/doctrines", response_model=list[dict])
async def list_doctrines(settings: ApiSettings = Depends(get_settings)) -> list[dict]:
    data_dir = Path(settings.data_dir)
    doctrine_dir = data_dir / "doctrine"
    results: list[dict] = []
    categories = list(meta_subdirectories(doctrine_dir))
    roots = {directory for _, directory in categories}
    for category, directory in categories:
        for yaml_file, source in sorted(meta_yaml_files(directory, collections=roots)):
            try:
                cfg = read_meta_yaml(source)
                results.append(
                    {
                        "name": yaml_file.stem,
                        "category": category,
                        "display_name": cfg.get("name", yaml_file.stem) if isinstance(cfg, dict) else yaml_file.stem,
                    }
                )
            except Exception:
                results.append({"name": yaml_file.stem, "category": category})
    return results


@router.get("/meta/terrain-types", response_model=list[str])
async def list_terrain_types() -> list[str]:
    from stochastic_warfare.terrain.classification import LandCover

    return [member.name for member in LandCover]


@router.get(
    "/meta/performance-flags",
    response_model=list[PerformanceFlagSupportInfo],
)
async def list_performance_flags() -> list[PerformanceFlagSupportInfo]:
    """Return the canonical Phase 118 support disposition in registry order."""
    from stochastic_warfare.simulation.performance_flags import (
        PERFORMANCE_FLAG_REGISTRY,
        PERFORMANCE_SEMANTIC_EVIDENCE_MANIFEST_SHA256,
        PERFORMANCE_SEMANTIC_EVIDENCE_PLAN_ID,
    )

    return [
        PerformanceFlagSupportInfo(
            flag=definition.flag,
            classification=definition.classification,
            support_disposition=definition.support_disposition,
            required_meaning=definition.required_meaning,
            evidence_plan_id=PERFORMANCE_SEMANTIC_EVIDENCE_PLAN_ID,
            evidence_manifest_artifact_sha256=(PERFORMANCE_SEMANTIC_EVIDENCE_MANIFEST_SHA256),
            retained_shard_status=definition.retained_v7_verdict,
        )
        for definition in PERFORMANCE_FLAG_REGISTRY.values()
    ]


# ---------------------------------------------------------------------------
# Phase 92: Schools, Commanders, Weapons metadata
# ---------------------------------------------------------------------------


@router.get("/meta/schools", response_model=list[SchoolInfo])
async def list_schools(settings: ApiSettings = Depends(get_settings)) -> list[SchoolInfo]:
    data_dir = Path(settings.data_dir)
    schools_dir = data_dir / "schools"
    results: list[SchoolInfo] = []
    for yaml_file, source in sorted(meta_yaml_files(schools_dir)):
        try:
            cfg = read_meta_yaml(source)
            if not isinstance(cfg, dict):
                continue
            results.append(
                SchoolInfo(
                    school_id=cfg.get("school_id", yaml_file.stem),
                    display_name=cfg.get("display_name", yaml_file.stem),
                    description=cfg.get("description", ""),
                    ooda_multiplier=float(cfg.get("ooda_multiplier", 1.0)),
                    risk_tolerance=str(cfg.get("risk_tolerance", "")),
                )
            )
        except Exception:
            results.append(SchoolInfo(school_id=yaml_file.stem))
    return results


@router.get(
    "/meta/commanders",
    response_model=list[EraCommanderChoice] | list[CommanderInfo],
    responses={
        **CATALOG_DISCOVERY_RESPONSES,
        400: {"model": CatalogReadError, "description": "Invalid era ID."},
    },
)
async def list_commanders(
    settings: ApiSettings = Depends(get_settings),
    era: str | None = None,
) -> list[EraCommanderChoice] | list[CommanderInfo]:
    data_dir = Path(settings.data_dir)
    if era is not None:
        from starlette.concurrency import run_in_threadpool
        from yaml import YAMLError

        from stochastic_warfare.c2.ai.commander import CommanderProfileLoader
        from stochastic_warfare.core.era import get_era_config

        try:
            physical_era = get_era_config(era).era
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid era ID.") from None
        try:
            catalog = await run_in_threadpool(CommanderProfileLoader.from_catalog, data_dir, physical_era)
        except (OSError, ValueError, YAMLError) as exc:
            raise CatalogDiscoveryUnavailable() from exc
        return [
            EraCommanderChoice(
                profile_id=key,
                display_name=row.display_name,
                requires_school=row.school_id is not None,
            )
            for key, row in sorted(catalog.definitions().items())
        ]

    # Preserve the legacy base-only summary for callers that do not request an era.
    cmd_dir = data_dir / "commander_profiles"
    results: list[CommanderInfo] = []
    for yaml_file, source in sorted(meta_yaml_files(cmd_dir)):
        try:
            cfg = read_meta_yaml(source)
            if not isinstance(cfg, dict):
                continue
            # Extract numeric traits
            traits: dict[str, float] = {}
            for key in (
                "aggression",
                "caution",
                "flexibility",
                "initiative",
                "experience",
                "stress_tolerance",
                "decision_speed",
                "risk_acceptance",
            ):
                val = cfg.get(key)
                if val is not None:
                    traits[key] = float(val)
            results.append(
                CommanderInfo(
                    profile_id=cfg.get("profile_id", yaml_file.stem),
                    display_name=cfg.get("display_name", yaml_file.stem),
                    description=cfg.get("description", ""),
                    traits=traits,
                )
            )
        except Exception:
            results.append(CommanderInfo(profile_id=yaml_file.stem))
    return results


@router.get("/meta/weapons", response_model=list[WeaponSummary])
async def list_weapons(settings: ApiSettings = Depends(get_settings)) -> list[WeaponSummary]:
    data_dir = Path(settings.data_dir)
    results: list[WeaponSummary] = []
    roots = meta_weapon_roots(data_dir)
    for wdir in roots:
        for yaml_file, source in sorted(meta_yaml_files(wdir, recursive=True, collections=roots)):
            try:
                cfg = read_meta_yaml(source)
                if not isinstance(cfg, dict):
                    continue
                results.append(
                    WeaponSummary(
                        weapon_id=cfg.get("weapon_id", yaml_file.stem),
                        display_name=cfg.get("display_name", cfg.get("name", yaml_file.stem)),
                        category=cfg.get("category", yaml_file.parent.name),
                        max_range_m=float(cfg.get("max_range_m", 0)),
                        caliber_mm=float(cfg.get("caliber_mm", 0)),
                    )
                )
            except Exception:
                results.append(WeaponSummary(weapon_id=yaml_file.stem))
    return results


@router.get("/meta/weapons/{weapon_id}", response_model=WeaponDetail)
async def get_weapon(
    weapon_id: str,
    settings: ApiSettings = Depends(get_settings),
) -> WeaponDetail:
    data_dir = Path(settings.data_dir)
    roots = meta_weapon_roots(data_dir)
    for wdir in roots:
        for _, source in meta_yaml_files(wdir, recursive=True, stem=weapon_id, collections=roots):
            cfg = read_meta_yaml(source)
            return WeaponDetail(
                weapon_id=weapon_id,
                definition=cfg if isinstance(cfg, dict) else {},
            )
    raise HTTPException(status_code=404, detail=f"Weapon '{weapon_id}' not found")
