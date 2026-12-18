"""Current Block 9 / Phase 141 performance-configuration declaration checks.

This module verifies only the typed configuration and catalog declaration
boundary. Detection culling, SoA, and parallel detection retain supported exact
execution evidence; scan scheduling holds validated model approximation evidence
from `phase141-performance-semantics-v1` (opt-in, default False); and LOD
honestly retains explicit false-only unsupported status after failing the
unmodified per-case nonzero-delta rule on `calibration_air_ground`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from stochastic_warfare.catalog_ownership import iter_public_catalog_yaml
from stochastic_warfare.simulation.calibration import CalibrationSchema
from tests.validation.historical.test_accuracy import EVALUATOR_EXCLUSIONS

DATA_DIR = Path(__file__).resolve().parents[3] / "data"

SUPPORTED_EXECUTION_FLAGS = {
    "enable_detection_culling",
    "enable_soa",
    "enable_parallel_detection",
}
SUPPORTED_MODEL_APPROXIMATION_FLAGS = {
    "enable_scan_scheduling",
}
UNSUPPORTED_MODEL_CONTROLS = {
    "enable_lod",
}
PERFORMANCE_FLAGS = (
    SUPPORTED_EXECUTION_FLAGS | SUPPORTED_MODEL_APPROXIMATION_FLAGS | UNSUPPORTED_MODEL_CONTROLS
)
SUPPORTED_FLAG_SCENARIOS = {
    "benchmark_battalion",
    "benchmark_brigade",
}


def _catalog_declarations() -> dict[str, set[str]]:
    declarations = {flag: set() for flag in PERFORMANCE_FLAGS}
    for path in sorted(p for p in iter_public_catalog_yaml(DATA_DIR) if p.name == "scenario.yaml"):
        if path.parent.name.startswith("test_campaign"):
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        overrides = data.get("calibration_overrides") or {}
        for flag in PERFORMANCE_FLAGS:
            if overrides.get(flag) is True:
                declarations[flag].add(path.parent.name)
    return declarations


class TestPerformanceFlagSchema:
    """Validated flags accept explicit True; unsupported LOD remains false-only."""

    @pytest.mark.parametrize(
        ("flag", "default"),
        (
            ("enable_detection_culling", True),
            ("enable_parallel_detection", False),
            ("enable_soa", False),
            ("enable_scan_scheduling", False),
        ),
    )
    def test_supported_flag_accepts_explicit_true_and_false(
        self,
        flag: str,
        default: bool,
    ) -> None:
        field = CalibrationSchema.model_fields[flag]
        assert field.annotation is bool
        assert field.default is default
        assert getattr(CalibrationSchema.model_validate({flag: True}), flag) is True
        assert getattr(CalibrationSchema.model_validate({flag: False}), flag) is False

    @pytest.mark.parametrize("flag", sorted(UNSUPPORTED_MODEL_CONTROLS))
    def test_unsupported_flag_accepts_false_and_rejects_true(
        self,
        flag: str,
    ) -> None:
        field = CalibrationSchema.model_fields[flag]
        assert field.annotation is bool
        assert field.default is False
        assert getattr(CalibrationSchema.model_validate({flag: False}), flag) is False
        with pytest.raises(ValidationError, match=flag):
            CalibrationSchema.model_validate({flag: True})

    @pytest.mark.parametrize("flag", sorted(PERFORMANCE_FLAGS))
    def test_invalid_boolean_value_is_rejected(self, flag: str) -> None:
        with pytest.raises(ValidationError):
            CalibrationSchema.model_validate({flag: "not-a-boolean"})


class TestPerformanceFlagCatalogDeclarations:
    """Catalog activation preserves benchmark-only exact flags and no unsolicited model controls."""

    def test_supported_flags_are_authored_only_by_benchmark_scenarios(
        self,
    ) -> None:
        declarations = _catalog_declarations()
        assert {flag: declarations[flag] for flag in SUPPORTED_EXECUTION_FLAGS} == {
            flag: SUPPORTED_FLAG_SCENARIOS for flag in SUPPORTED_EXECUTION_FLAGS
        }

    def test_all_supported_flag_scenarios_are_evaluator_exclusions(
        self,
    ) -> None:
        declarations = _catalog_declarations()
        all_supported = set.intersection(
            *(declarations[flag] for flag in SUPPORTED_EXECUTION_FLAGS),
        )
        assert all_supported == SUPPORTED_FLAG_SCENARIOS
        assert all_supported == EVALUATOR_EXCLUSIONS

    @pytest.mark.parametrize(
        "flag",
        sorted(SUPPORTED_MODEL_APPROXIMATION_FLAGS | UNSUPPORTED_MODEL_CONTROLS),
    )
    def test_model_control_has_no_unsolicited_catalog_activation(
        self,
        flag: str,
    ) -> None:
        declarations = _catalog_declarations()

        assert declarations[flag] == set()
