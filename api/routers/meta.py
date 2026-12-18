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
    SpaceAsatWeaponChoice,
    SpaceCatalogResponse,
    SpaceConstellationChoice,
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
    """Return the canonical performance-flag support disposition in registry order."""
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
            retained_shard_status=definition.active_evidence_verdict,
            retained_v7_verdict=definition.retained_v7_verdict,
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


def _load_public_space_catalog(data_dir: Path) -> SpaceCatalogResponse:
    """Load the public space catalog with strict path admission and validation."""
    from stochastic_warfare.build_identity import _read_regular_file
    from stochastic_warfare.catalog_ownership import require_public_catalog_path
    from stochastic_warfare.core.strict_yaml import load_yaml_unique
    from stochastic_warfare.space.catalog import (
        altitude_envelope_km,
        generated_satellite_ids,
    )
    from stochastic_warfare.space.config import (
        ASATType,
        ASATWeaponDefinition,
        ConstellationDefinition,
        ConstellationType,
    )

    root = data_dir.absolute()
    require_public_catalog_path(root, directory=True)
    space_root = root / "space"
    constellation_dir = space_root / "constellations"
    weapon_dir = space_root / "asat_weapons"
    for directory in (space_root, constellation_dir, weapon_dir):
        require_public_catalog_path(directory, directory=True)
        if not directory.is_dir():
            raise ValueError(f"Missing space catalog directory: {directory}")

    constellation_paths = sorted(constellation_dir.glob("*.yaml"))
    weapon_paths = sorted(weapon_dir.glob("*.yaml"))
    if not constellation_paths:
        raise ValueError(f"No constellation definitions found under {constellation_dir}")
    if not weapon_paths:
        raise ValueError(f"No ASAT weapon definitions found under {weapon_dir}")

    def _load_models(paths: list[Path], model_cls, key_attr: str, label: str) -> dict:
        loaded: dict = {}
        for path in paths:
            require_public_catalog_path(path, directory=False)
            content, _ = _read_regular_file(
                path,
                display_path=path.name,
                require_single_link=True,
            )
            raw = load_yaml_unique(content.decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"{path.name}: {label} root must be a mapping")
            definition = model_cls.model_validate(raw)
            key = getattr(definition, key_attr)
            if key in loaded:
                raise ValueError(f"Duplicate {key_attr} {key!r}")
            loaded[key] = definition
        return loaded

    constellations: dict[str, ConstellationDefinition] = _load_models(
        constellation_paths,
        ConstellationDefinition,
        "constellation_id",
        "constellation definition",
    )
    weapons: dict[str, ASATWeaponDefinition] = _load_models(
        weapon_paths,
        ASATWeaponDefinition,
        "weapon_id",
        "ASAT weapon definition",
    )

    expected_sensor_type = {
        ConstellationType.IMAGING_OPTICAL: "optical",
        ConstellationType.IMAGING_SAR: "sar",
    }
    constellation_choices: list[SpaceConstellationChoice] = []
    for cid, definition in sorted(constellations.items()):
        min_alt, max_alt = altitude_envelope_km(definition)
        sensor_type = expected_sensor_type.get(definition.constellation_type)
        supports_imint_fusion = (
            sensor_type is not None
            and definition.sensor_type == sensor_type
            and definition.sensor_resolution_m > 0.0
            and definition.sensor_swath_km > 0.0
            and definition.imint_position_sigma_m is not None
        )
        constellation_choices.append(
            SpaceConstellationChoice(
                constellation_id=cid,
                display_name=definition.display_name or cid,
                side=definition.side,
                constellation_type=definition.constellation_type.name,
                sensor_type=definition.sensor_type,
                num_satellites=definition.num_satellites,
                supports_imint_fusion=supports_imint_fusion,
                min_altitude_km=min_alt,
                max_altitude_km=max_alt,
                satellite_ids=list(generated_satellite_ids(definition)),
            )
        )

    weapon_choices = [
        SpaceAsatWeaponChoice(
            weapon_id=wid,
            display_name=definition.display_name or wid,
            asat_type=definition.asat_type.name,
            production_supported=definition.asat_type is ASATType.DIRECT_ASCENT_KKV,
            min_altitude_km=definition.min_altitude_km,
            max_altitude_km=definition.max_altitude_km,
        )
        for wid, definition in sorted(weapons.items())
    ]

    return SpaceCatalogResponse(
        constellations=constellation_choices,
        asat_weapons=weapon_choices,
    )


@router.get(
    "/meta/space-catalog",
    response_model=SpaceCatalogResponse,
    responses=CATALOG_DISCOVERY_RESPONSES,
)
async def list_space_catalog(
    settings: ApiSettings = Depends(get_settings),
) -> SpaceCatalogResponse:
    """Return validated catalog constellations and ASAT weapons for editor authoring."""
    from pydantic import ValidationError
    from starlette.concurrency import run_in_threadpool
    from yaml import YAMLError

    data_dir = Path(settings.data_dir)
    try:
        return await run_in_threadpool(_load_public_space_catalog, data_dir)
    except (OSError, TypeError, ValueError, YAMLError, ValidationError) as exc:
        raise CatalogDiscoveryUnavailable() from exc
