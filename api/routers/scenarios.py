"""Scenario listing and detail endpoints."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from api.config import ApiSettings
from api.dependencies import get_application_paths, get_settings
from api.public_scenario_source import HIDDEN_FIELDS, InvalidScenarioSource
from api.scenarios import read_public_scenario, scan_scenarios
from api.schemas import (
    CATALOG_DISCOVERY_RESPONSES,
    CatalogReadError,
    HistoricalValidationSummary,
    ScenarioDetail,
    ScenarioSummary,
    ValidateConfigRequest,
    ValidateConfigResponse,
)
from stochastic_warfare.validation.historical_backtest import (
    HistoricalClaimLedger,
    HistoricalClaimLedgerLoader,
)
from stochastic_warfare.application_paths import (
    ApplicationPaths,
    HistoricalClaimAuditMode,
)

router = APIRouter(prefix="/scenarios", tags=["scenarios"])


@lru_cache(maxsize=8)
def _load_historical_claim_ledger(
    application_root: Path | None = None,
    historical_claims_path: Path | None = None,
    audit_mode: HistoricalClaimAuditMode = HistoricalClaimAuditMode.REPOSITORY,
) -> HistoricalClaimLedger:
    """Load API-published claims from the immutable application catalog."""
    if application_root is None or historical_claims_path is None:
        paths = ApplicationPaths.discover()
        application_root = paths.application_root
        historical_claims_path = paths.historical_claims_path
        audit_mode = paths.historical_claim_audit_mode
    loader = HistoricalClaimLedgerLoader(application_root)
    if audit_mode is HistoricalClaimAuditMode.PACKAGE:
        return loader.load_packaged_scenario_catalog(
            historical_claims_path,
        )
    return loader.load_scenario_catalog(historical_claims_path)


def _lexical_data_dir(raw_data_dir: str | Path) -> Path:
    """Preserve symlinks while removing working-directory ambiguity for claim lookup."""
    candidate = Path(raw_data_dir)
    return candidate if candidate.is_absolute() else candidate.absolute()


def _historical_validation(
    ledger: HistoricalClaimLedger,
    scenario_path: str | Path,
) -> HistoricalValidationSummary:
    """Project one exact scenario path through the typed ledger boundary."""
    path = Path(scenario_path)
    lexical = path if path.is_absolute() else path.absolute()
    summary = ledger.scenario_summary(lexical)
    return HistoricalValidationSummary.model_validate(
        summary.model_dump(mode="json"),
    )


def _extract_summary(
    name: str,
    cfg: dict[str, Any],
    historical_validation: HistoricalValidationSummary,
) -> ScenarioSummary:
    """Build the established summary shape from an admitted authored config."""
    return ScenarioSummary(
        name=name,
        display_name=cfg["name"],
        era=cfg.get("era", "modern"),
        duration_hours=cfg["duration_hours"],
        sides=[side["side"] for side in cfg["sides"]],
        terrain_type=cfg["terrain"].get("terrain_type", ""),
        has_ew="ew_config" in cfg,
        has_cbrn="cbrn_config" in cfg,
        has_escalation="escalation_config" in cfg,
        has_schools="school_config" in cfg,
        has_space="space_config" in cfg,
        has_dew="dew_config" in cfg,
        historical_validation=historical_validation,
    )


@router.get("", response_model=list[ScenarioSummary], responses=CATALOG_DISCOVERY_RESPONSES)
async def list_scenarios(
    settings: ApiSettings = Depends(get_settings),
    paths: ApplicationPaths = Depends(get_application_paths),
) -> list[ScenarioSummary]:
    data_dir = _lexical_data_dir(settings.data_dir)
    raw = scan_scenarios(data_dir)
    ledger = _load_historical_claim_ledger(
        paths.application_root,
        paths.historical_claims_path,
        paths.historical_claim_audit_mode,
    )
    return [
        _extract_summary(
            s["name"],
            s["config"],
            _historical_validation(ledger, s["path"]),
        )
        for s in raw
    ]


@router.get(
    "/{name}",
    response_model=ScenarioDetail,
    responses={
        404: {"model": CatalogReadError, "description": "Scenario not found."},
        422: {"model": CatalogReadError, "description": "Invalid scenario name or authored source."},
        500: {"model": CatalogReadError, "description": "Unable to read the identified scenario source."},
        **CATALOG_DISCOVERY_RESPONSES,
    },
)
async def get_scenario(
    name: str,
    settings: ApiSettings = Depends(get_settings),
    paths: ApplicationPaths = Depends(get_application_paths),
) -> ScenarioDetail:
    data_dir = _lexical_data_dir(settings.data_dir)
    try:
        path, config_dict = read_public_scenario(name, data_dir)
    except InvalidScenarioSource as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Scenario '{name}' not found") from None
    except OSError:
        raise HTTPException(status_code=500, detail="Unable to read scenario source.") from None

    ledger = _load_historical_claim_ledger(
        paths.application_root,
        paths.historical_claims_path,
        paths.historical_claim_audit_mode,
    )
    historical_validation = _historical_validation(ledger, path)

    force_summary = {
        side["side"]: {
            "unit_count": sum(unit.get("count", 1) for unit in side["units"]),
            "unit_types": [unit["unit_type"] for unit in side["units"]],
        }
        for side in config_dict["sides"]
    }

    public_config = {key: value for key, value in config_dict.items() if key not in HIDDEN_FIELDS}

    return ScenarioDetail(
        name=name,
        config=public_config,
        force_summary=force_summary,
        historical_validation=historical_validation,
    )


@router.post("/validate", response_model=ValidateConfigResponse)
async def validate_config(req: ValidateConfigRequest) -> ValidateConfigResponse:
    """Check the campaign schema and the currently registered era's clock."""
    from pydantic import ValidationError
    from stochastic_warfare.simulation.era_runtime import resolve_scenario_era
    from stochastic_warfare.simulation.scenario_config import (
        parse_campaign_scenario_config,
    )

    try:
        config = parse_campaign_scenario_config(req.config)
        resolve_scenario_era(config)
        return ValidateConfigResponse(valid=True)
    except ValidationError as exc:
        errors = [f"{e['loc']}: {e['msg']}" for e in exc.errors()]
        return ValidateConfigResponse(valid=False, errors=errors)
    except Exception as exc:
        return ValidateConfigResponse(valid=False, errors=[str(exc)])
