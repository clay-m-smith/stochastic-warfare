"""Phase 141 strict model-control calibration boundaries."""

from __future__ import annotations

from typing import Any, Callable

import pytest
from pydantic import ValidationError

from api.schemas import (
    BatchSubmitRequest,
    CompareRequest,
    DoctrineSideAssignmentRequest,
    DoctrineVariantRequest,
    RunSubmitRequest,
)
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.performance_flags import (
    LOD_RUNTIME_COMPATIBILITY_DEFAULTS,
)
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)
from stochastic_warfare.tools.comparison import ComparisonConfig
from stochastic_warfare.tools.sensitivity import SweepConfig


DATA_DIR = "data"
SUPPORTED_MODEL_APPROXIMATION_FLAGS = (
    "enable_scan_scheduling",
)
UNSUPPORTED_MODEL_CONTROLS = (
    "enable_lod",
)
SUPPORTED_EXECUTION_FLAGS = (
    "enable_detection_culling",
    "enable_soa",
    "enable_parallel_detection",
)
ALL_GOVERNED_FLAGS = (
    *SUPPORTED_EXECUTION_FLAGS,
    *SUPPORTED_MODEL_APPROXIMATION_FLAGS,
    *UNSUPPORTED_MODEL_CONTROLS,
)


def _scenario(calibration: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": "Phase 141 LOD validation",
        "date": "2024-01-01T00:00:00Z",
        "duration_hours": 1.0,
        "terrain": {
            "width_m": 1_000.0,
            "height_m": 1_000.0,
            "terrain_type": "flat_desert",
        },
        "sides": [
            {"side": "blue", "units": []},
            {"side": "red", "units": []},
        ],
        "calibration_overrides": calibration or {},
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"lod_nearby_interval": 0},
        {"lod_distant_interval": -1},
        {"lod_hysteresis_ticks": 0},
        {"lod_nearby_interval": True},
        {"lod_distant_interval": 2.0},
        {"lod_nearby_interval": 6, "lod_distant_interval": 5},
    ],
)
def test_lod_periods_reject_at_every_typed_input_boundary(
    patch: dict[str, Any],
) -> None:
    source = CampaignScenarioConfig.model_validate(_scenario())
    boundaries: tuple[Callable[[], object], ...] = (
        lambda: CalibrationSchema.model_validate(patch),
        lambda: CampaignScenarioConfig.model_validate(_scenario(patch)),
        lambda: load_campaign_scenario_config(
            source_config=source,
            calibration_overrides=patch,
        ),
        lambda: RunSubmitRequest.model_validate(
            {
                "scenario": "calibration_air_ground",
                "config_overrides": patch,
            },
        ),
        lambda: AnalysisVariant(
            variant_id="phase141-invalid-lod",
            calibration_patch=patch,
        ),
    )
    for boundary in boundaries:
        with pytest.raises((ValidationError, ValueError)):
            boundary()


def test_lod_periods_accept_only_canonical_compatibility_defaults() -> None:
    calibration = CalibrationSchema.model_validate(
        {
            "lod_nearby_interval": 5,
            "lod_distant_interval": 20,
            "lod_hysteresis_ticks": 3,
        },
    )

    assert (
        calibration.lod_nearby_interval,
        calibration.lod_distant_interval,
        calibration.lod_hysteresis_ticks,
    ) == (5, 20, 3)


@pytest.mark.parametrize("flag", ALL_GOVERNED_FLAGS)
@pytest.mark.parametrize("invalid", [0, 1, "false", "true"])
def test_governed_flags_are_strict_booleans(
    flag: str,
    invalid: object,
) -> None:
    with pytest.raises(ValidationError):
        CalibrationSchema.model_validate({flag: invalid})


def _unsupported_message(operation: Callable[[], object]) -> str:
    with pytest.raises((ValidationError, ValueError)) as captured:
        operation()
    return str(captured.value)


@pytest.mark.parametrize("flag", SUPPORTED_MODEL_APPROXIMATION_FLAGS)
def test_validated_model_approximation_activation_accepts_at_typed_boundaries(
    flag: str,
) -> None:
    patch = {flag: True}
    source = CampaignScenarioConfig.model_validate(_scenario())
    source_before = source.model_dump(mode="json")

    calibration = CalibrationSchema.model_validate(patch, strict=True)
    scenario = CampaignScenarioConfig.model_validate(_scenario(patch), strict=True)
    loaded = load_campaign_scenario_config(
        source_config=source,
        calibration_overrides=patch,
    )
    run_req = RunSubmitRequest.model_validate(
        {
            "scenario": "calibration_air_ground",
            "config_overrides": patch,
        },
    )
    batch_req = BatchSubmitRequest.model_validate(
        {
            "scenario": "calibration_air_ground",
            "config_overrides": patch,
        },
    )
    compare_req = CompareRequest.model_validate(
        {
            "scenario": "calibration_air_ground",
            "overrides_a": {},
            "overrides_b": patch,
        },
    )
    doctrine_req = DoctrineVariantRequest.model_validate(
        {
            "variant_id": "validated-model-control",
            "assignments": [
                DoctrineSideAssignmentRequest(
                    side="blue",
                    school_id="western_maneuver",
                ),
            ],
            "calibration_patch": patch,
        },
    )
    variant = AnalysisVariant(
        variant_id="validated-model-control",
        calibration_patch=patch,
    )
    comparison = ComparisonConfig(
        scenario_path="data/scenarios/calibration_air_ground/scenario.yaml",
        overrides_b=patch,
    )

    assert getattr(calibration, flag) is True
    assert getattr(scenario.calibration_overrides, flag) is True
    assert getattr(loaded.calibration_overrides, flag) is True
    assert getattr(run_req.config_overrides, flag) is True
    assert getattr(batch_req.config_overrides, flag) is True
    assert getattr(compare_req.overrides_b, flag) is True
    assert getattr(doctrine_req.calibration_patch, flag) is True
    assert getattr(variant.calibration_patch, flag) is True
    assert comparison.overrides_b[flag] is True
    assert source.model_dump(mode="json") == source_before


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("enable_lod", True),
        ("lod_nearby_interval", 4),
        ("lod_nearby_interval", 21),
        ("lod_distant_interval", 19),
        ("lod_hysteresis_ticks", 2),
    ),
)
def test_unsupported_lod_controls_reject_at_all_typed_boundaries(
    field: str,
    value: bool | int,
) -> None:
    patch = {field: value}
    source = CampaignScenarioConfig.model_validate(_scenario())
    source_before = source.model_dump(mode="json")
    boundaries: tuple[Callable[[], object], ...] = (
        lambda: CalibrationSchema.model_validate(patch, strict=True),
        lambda: CampaignScenarioConfig.model_validate(_scenario(patch), strict=True),
        lambda: load_campaign_scenario_config(
            source_config=source,
            calibration_overrides=patch,
        ),
        lambda: RunSubmitRequest.model_validate(
            {
                "scenario": "calibration_air_ground",
                "config_overrides": patch,
            },
        ),
        lambda: BatchSubmitRequest.model_validate(
            {
                "scenario": "calibration_air_ground",
                "config_overrides": patch,
            },
        ),
        lambda: CompareRequest.model_validate(
            {
                "scenario": "calibration_air_ground",
                "overrides_a": {},
                "overrides_b": patch,
            },
        ),
        lambda: DoctrineVariantRequest.model_validate(
            {
                "variant_id": "unsupported-lod-tuning",
                "assignments": [
                    DoctrineSideAssignmentRequest(
                        side="blue",
                        school_id="western_maneuver",
                    ),
                ],
                "calibration_patch": patch,
            },
        ),
        lambda: AnalysisVariant(
            variant_id="unsupported-lod-tuning",
            calibration_patch=patch,
        ),
        lambda: ComparisonConfig(
            scenario_path="data/scenarios/calibration_air_ground/scenario.yaml",
            overrides_b=patch,
        ),
    )

    for boundary in boundaries:
        message = _unsupported_message(boundary)
        assert field in message
        assert "unsupported" in message.lower()
        assert source.model_dump(mode="json") == source_before


def test_model_approximation_defaults_remain_false_with_canonical_lod_intervals() -> None:
    calibration = CalibrationSchema.model_validate(
        {
            "enable_scan_scheduling": False,
            "enable_lod": False,
            "lod_nearby_interval": 5,
            "lod_distant_interval": 20,
            "lod_hysteresis_ticks": 3,
        },
        strict=True,
    )

    assert calibration.enable_scan_scheduling is False
    assert calibration.enable_lod is False
    assert (
        calibration.lod_nearby_interval,
        calibration.lod_distant_interval,
        calibration.lod_hysteresis_ticks,
    ) == (5, 20, 3)


@pytest.mark.parametrize("flag", SUPPORTED_EXECUTION_FLAGS)
def test_supported_execution_flags_still_accept_explicit_true(
    flag: str,
) -> None:
    patch = {flag: True}
    calibration = CalibrationSchema.model_validate(patch, strict=True)
    scenario = CampaignScenarioConfig.model_validate(
        _scenario(patch),
        strict=True,
    )
    variant = AnalysisVariant(
        variant_id=f"supported-{flag}",
        calibration_patch=patch,
    )
    request = RunSubmitRequest.model_validate(
        {
            "scenario": "calibration_air_ground",
            "config_overrides": patch,
        },
    )

    assert getattr(calibration, flag) is True
    assert getattr(scenario.calibration_overrides, flag) is True
    assert getattr(variant.calibration_patch, flag) is True
    assert getattr(request.config_overrides, flag) is True


def test_enable_all_modern_does_not_implicitly_activate_model_approximations() -> None:
    calibration = CalibrationSchema(enable_all_modern=True)

    assert calibration.enable_scan_scheduling is False
    assert calibration.enable_lod is False
    assert not set(
        (*SUPPORTED_MODEL_APPROXIMATION_FLAGS, *UNSUPPORTED_MODEL_CONTROLS),
    ).intersection(
        calibration._MODERN_FLAGS,
    )


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (
        ("enable_lod", True),
        *tuple(
            (field, default_value + 1)
            for field, default_value in LOD_RUNTIME_COMPATIBILITY_DEFAULTS.items()
        ),
    ),
)
def test_runtime_factory_rejects_unsupported_lod_construct_bypass_without_mutating_source(
    field: str,
    invalid_value: bool | int,
) -> None:
    source = CampaignScenarioConfig.model_validate(_scenario())
    source_before = source.model_dump(mode="json")
    invalid_patch = CalibrationSchema.model_construct(**{field: invalid_value})
    bypassed_variant = AnalysisVariant.model_construct(
        variant_id=f"bypassed-{field}",
        calibration_patch=invalid_patch,
        doctrine_variant=None,
    )

    message = _unsupported_message(
        lambda: SimulationRuntimeFactory().prepare_config(
            source,
            DATA_DIR,
            (bypassed_variant,),
            source_label="<phase141-unsupported-lod-bypass>",
        ),
    )
    assert field in message
    assert "unsupported" in message.lower()
    assert source.model_dump(mode="json") == source_before


@pytest.mark.parametrize(
    "field",
    ("enable_lod", *tuple(LOD_RUNTIME_COMPATIBILITY_DEFAULTS)),
)
def test_sensitivity_rejects_unsupported_lod_parameter(field: str) -> None:
    value = 0.0 if field == "enable_lod" else float(LOD_RUNTIME_COMPATIBILITY_DEFAULTS[field])
    message = _unsupported_message(
        lambda: SweepConfig(
            scenario_path="data/scenarios/calibration_air_ground/scenario.yaml",
            parameter_name=field,
            values=[value],
        ),
    )
    assert field in message
    assert "unsupported" in message.lower()
