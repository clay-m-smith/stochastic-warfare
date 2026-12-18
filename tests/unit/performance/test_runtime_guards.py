"""Direct runtime guard coverage for Phase 141 performance controls."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from stochastic_warfare.core.events import EventBus
from stochastic_warfare.simulation.battle import BattleManager
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.performance_flags import (
    EffectivePerformanceFlags,
    LOD_RUNTIME_COMPATIBILITY_DEFAULTS,
    UnsupportedPerformanceConfigurationError,
)


def test_direct_battle_manager_accepts_validated_scan_scheduling() -> None:
    """Validated Phase 141 scan scheduling is accepted by BattleManager."""
    state = EffectivePerformanceFlags.all_disabled().to_state()
    state["enable_detection_culling"] = True
    state["enable_scan_scheduling"] = True
    validated_flags = EffectivePerformanceFlags.from_state(state)

    manager = BattleManager(
        EventBus(),
        effective_performance_flags=validated_flags,
    )

    assert manager.performance_execution_receipt().effective_flags.enable_scan_scheduling is True


def test_direct_battle_manager_rejects_unsupported_enable_lod() -> None:
    """A hand-built manager cannot bypass the live-runtime support guard for LOD."""
    state = EffectivePerformanceFlags.all_disabled().to_state()
    state["enable_detection_culling"] = True
    state["enable_lod"] = True
    unsupported_flags = EffectivePerformanceFlags.from_state(state)

    with pytest.raises(
        UnsupportedPerformanceConfigurationError,
        match="enable_lod",
    ):
        BattleManager(
            EventBus(),
            effective_performance_flags=unsupported_flags,
        )


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    (
        ("enable_lod", True),
        *tuple(
            (field_name, default_value + 1)
            for field_name, default_value in LOD_RUNTIME_COMPATIBILITY_DEFAULTS.items()
        ),
    ),
)
def test_direct_battle_manager_rejects_unsupported_lod_flat_drift(
    field_name: str,
    invalid_value: bool | int,
) -> None:
    """Direct battle entry rejects unsupported LOD and non-default LOD intervals."""
    calibration = CalibrationSchema()
    cal_flat = calibration.to_flat_dict(["blue", "red"])
    manager = BattleManager(EventBus())
    context = SimpleNamespace(
        config=SimpleNamespace(calibration_overrides=calibration),
        calibration=calibration,
        cal_flat=cal_flat,
    )
    cal_flat[field_name] = invalid_value

    with pytest.raises(
        UnsupportedPerformanceConfigurationError,
        match=field_name,
    ):
        manager.prepare_tactical_interval(context, (), 5.0)


def test_direct_battle_manager_rejects_scan_scheduling_flat_cross_binding_drift() -> None:
    """Flat calibration cannot diverge from typed runtime calibration."""
    calibration = CalibrationSchema()
    cal_flat = calibration.to_flat_dict(["blue", "red"])
    manager = BattleManager(EventBus())
    context = SimpleNamespace(
        config=SimpleNamespace(calibration_overrides=calibration),
        calibration=calibration,
        cal_flat=cal_flat,
    )
    cal_flat["enable_scan_scheduling"] = True

    with pytest.raises(
        RuntimeError,
        match="Flat performance calibration diverged",
    ):
        manager.prepare_tactical_interval(context, (), 5.0)


def test_direct_battle_manager_rejects_authored_config_drift() -> None:
    """Authored configuration cannot diverge from effective runtime owners."""
    calibration = CalibrationSchema()
    manager = BattleManager(EventBus())
    context = SimpleNamespace(
        config=SimpleNamespace(
            calibration_overrides=calibration.model_copy(
                update={"enable_lod": True},
            ),
        ),
        calibration=calibration,
        cal_flat=calibration.to_flat_dict(["blue", "red"]),
    )

    with pytest.raises(
        UnsupportedPerformanceConfigurationError,
        match="enable_lod",
    ):
        manager.prepare_tactical_interval(context, (), 5.0)
