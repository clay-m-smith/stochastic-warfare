"""Supported performance-flag measurement-plan validation (Phase 141).

Detection culling, SoA, and parallel detection are validated exact optimizations.
Scan scheduling is a validated model-fidelity approximation under
`phase141-performance-semantics-v1`. LOD and non-default LOD tuning intervals
honestly retain `unsupported_failed_semantic_validation` and have no production
benchmark configuration.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.performance_flags import (
    LOD_RUNTIME_COMPATIBILITY_DEFAULTS,
)
from tests.benchmarks.benchmark_suite import BenchmarkBaseline


_SUPPORTED_EXACT_FLAGS = (
    "enable_detection_culling",
    "enable_soa",
    "enable_parallel_detection",
)
_SUPPORTED_MODEL_APPROXIMATION_FLAGS = (
    "enable_scan_scheduling",
)
_UNSUPPORTED_MODEL_CONTROLS = (
    "enable_lod",
)
_ALL_SUPPORTED_PERFORMANCE_FLAGS = (
    *_SUPPORTED_EXACT_FLAGS,
    *_SUPPORTED_MODEL_APPROXIMATION_FLAGS,
)
_BASE = {
    "enable_fog_of_war": True,
    **{
        flag: False
        for flag in (
            *_ALL_SUPPORTED_PERFORMANCE_FLAGS,
            *_UNSUPPORTED_MODEL_CONTROLS,
        )
    },
}


def flag_impact_measurement_plan() -> dict[str, dict[str, bool]]:
    """Return deterministic measurement-only configurations for validated flags."""
    plan = {
        "all_off": dict(_BASE),
        "all_exact_on": {
            **_BASE,
            **{flag: True for flag in _SUPPORTED_EXACT_FLAGS},
        },
        "all_on": {
            **_BASE,
            **{flag: True for flag in _ALL_SUPPORTED_PERFORMANCE_FLAGS},
        },
    }
    for flag in _ALL_SUPPORTED_PERFORMANCE_FLAGS:
        plan[f"only_{flag}"] = {
            **_BASE,
            flag: True,
        }
    return plan


@pytest.mark.benchmark
class TestFlagImpactMeasurementPlan:
    def test_every_flag_is_a_strict_calibration_field(self) -> None:
        assert set(_ALL_SUPPORTED_PERFORMANCE_FLAGS) <= set(
            CalibrationSchema.model_fields,
        )
        for overrides in flag_impact_measurement_plan().values():
            CalibrationSchema.model_validate(overrides)

    @pytest.mark.parametrize("flag", _UNSUPPORTED_MODEL_CONTROLS)
    def test_unsupported_model_control_has_no_measurement_configuration(
        self,
        flag: str,
    ) -> None:
        with pytest.raises(ValidationError, match=flag):
            CalibrationSchema.model_validate({flag: True})
        assert f"only_{flag}" not in flag_impact_measurement_plan()

    @pytest.mark.parametrize(
        ("field", "invalid_value"),
        tuple(
            (field, default_value + 1)
            for field, default_value in LOD_RUNTIME_COMPATIBILITY_DEFAULTS.items()
        ),
    )
    def test_unvalidated_nondefault_lod_tuning_is_rejected(
        self,
        field: str,
        invalid_value: int,
    ) -> None:
        with pytest.raises(ValidationError, match=field):
            CalibrationSchema.model_validate({field: invalid_value})

    def test_plan_is_complete_and_deterministic(self) -> None:
        plan = flag_impact_measurement_plan()
        assert list(plan) == [
            "all_off",
            "all_exact_on",
            "all_on",
            *[f"only_{flag}" for flag in _ALL_SUPPORTED_PERFORMANCE_FLAGS],
        ]
        assert plan["all_off"]["enable_fog_of_war"] is True
        assert all(plan["all_off"][flag] is False for flag in _ALL_SUPPORTED_PERFORMANCE_FLAGS)
        assert all(plan["all_exact_on"][flag] is True for flag in _SUPPORTED_EXACT_FLAGS)
        assert all(plan["all_exact_on"][flag] is False for flag in _SUPPORTED_MODEL_APPROXIMATION_FLAGS)
        assert all(plan["all_on"][flag] is True for flag in _ALL_SUPPORTED_PERFORMANCE_FLAGS)
        assert all(plan["all_on"][flag] is False for flag in _UNSUPPORTED_MODEL_CONTROLS)

    def test_no_flag_configuration_has_a_promoted_gate(self) -> None:
        entries = BenchmarkBaseline().load()
        assert all(name not in entries for name in flag_impact_measurement_plan())
