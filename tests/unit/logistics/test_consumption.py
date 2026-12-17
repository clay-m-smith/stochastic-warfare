"""Tests for logistics/consumption.py — doctrinally sourced activity & environment demand."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from pydantic import ValidationError

from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import ModuleId
from stochastic_warfare.logistics.consumption import (
    ActivityLevel,
    ConsumptionConfig,
    ConsumptionEngine,
    ConsumptionResult,
    EnvironmentConditions,
    GroundState,
    TemperatureRegime,
    classify_temperature_regime,
    format_demand_regime_key,
    parse_demand_regime_key,
)
from stochastic_warfare.logistics.supply_classes import (
    SupplyClass,
    SupplyItemLoader,
)


def _make_engine(
    seed: int = 42,
    config: ConsumptionConfig | None = None,
) -> ConsumptionEngine:
    bus = EventBus()
    rng = RNGManager(seed).get_stream(ModuleId.LOGISTICS)
    return ConsumptionEngine(event_bus=bus, rng=rng, config=config)


def _catalog_loader() -> SupplyItemLoader:
    loader = SupplyItemLoader(Path("data/logistics/supply_items"))
    loader.load_all()
    return loader


# ---------------------------------------------------------------------------
# Enums & regime keys
# ---------------------------------------------------------------------------


class TestEnumsAndRegimes:
    def test_activity_levels(self) -> None:
        assert ActivityLevel.IDLE == 0
        assert ActivityLevel.DEFENSE == 1
        assert ActivityLevel.MARCH == 2
        assert ActivityLevel.COMBAT == 3

    def test_ground_states(self) -> None:
        assert GroundState.DRY == 0
        assert GroundState.WET == 1
        assert GroundState.MUD == 2
        assert GroundState.SNOW == 3
        assert GroundState.ICE == 4

    def test_regime_key_round_trip(self) -> None:
        key = format_demand_regime_key(
            ActivityLevel.MARCH,
            TemperatureRegime.COLD,
            GroundState.SNOW,
        )
        assert key == "MARCH:COLD:SNOW"
        assert parse_demand_regime_key(key) == (
            ActivityLevel.MARCH,
            TemperatureRegime.COLD,
            GroundState.SNOW,
        )

    @pytest.mark.parametrize(
        "bad_key",
        [
            "",
            "IDLE:TEMPERATE",
            "FLYING:TEMPERATE:DRY",
            "IDLE:BOILING:DRY",
            "IDLE:TEMPERATE:LAVA",
            " IDLE:TEMPERATE:DRY",
        ],
    )
    def test_parse_demand_regime_key_rejects_invalid_values(
        self,
        bad_key: str,
    ) -> None:
        with pytest.raises(ValueError, match="regime|Unknown"):
            parse_demand_regime_key(bad_key)

    def test_temperature_regime_thresholds(self) -> None:
        cfg = ConsumptionConfig()
        assert classify_temperature_regime(-10.0, cfg) is TemperatureRegime.COLD
        assert classify_temperature_regime(20.0, cfg) is TemperatureRegime.TEMPERATE
        assert classify_temperature_regime(35.0, cfg) is TemperatureRegime.HOT


# ---------------------------------------------------------------------------
# Basic doctrinally sourced consumption
# ---------------------------------------------------------------------------


class TestBasicConsumption:
    def test_rations_scale_with_personnel_and_time(self) -> None:
        engine = _make_engine()
        r1 = engine.compute_consumption(10, 0, 0.0, int(ActivityLevel.IDLE), 1.0)
        r2 = engine.compute_consumption(20, 0, 0.0, int(ActivityLevel.IDLE), 1.0)
        r3 = engine.compute_consumption(10, 0, 0.0, int(ActivityLevel.IDLE), 2.0)
        assert r1.ration_mre_units == pytest.approx(10 * 0.125)
        assert r2.ration_mre_units == pytest.approx(r1.ration_mre_units * 2.0)
        assert r3.ration_mre_units == pytest.approx(r1.ration_mre_units * 2.0)

    def test_water_scales_with_doctrinal_activity_work_intensity(self) -> None:
        engine = _make_engine()
        cfg = ConsumptionConfig()
        r_idle = engine.compute_consumption(1, 0, 0.0, int(ActivityLevel.IDLE), 1.0)
        r_def = engine.compute_consumption(1, 0, 0.0, int(ActivityLevel.DEFENSE), 1.0)
        r_march = engine.compute_consumption(1, 0, 0.0, int(ActivityLevel.MARCH), 1.0)
        r_combat = engine.compute_consumption(1, 0, 0.0, int(ActivityLevel.COMBAT), 1.0)
        assert r_idle.water_liters == pytest.approx(cfg.base_water_per_person_per_hour)
        assert r_def.water_liters == pytest.approx(r_idle.water_liters * 1.0)
        assert r_march.water_liters == pytest.approx(r_idle.water_liters * 1.5)
        assert r_combat.water_liters == pytest.approx(r_idle.water_liters * 2.0)

    def test_fuel_activity_multipliers_follow_fm_101_10_1_2(self) -> None:
        engine = _make_engine()
        # Base rate is unit's idle fuel rate (e.g., 40 L/hr)
        r_idle = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.IDLE), 1.0)
        r_def = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.DEFENSE), 1.0)
        r_march = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.MARCH), 1.0)
        r_combat = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.COMBAT), 1.0)
        assert r_idle.fuel_liters == pytest.approx(40.0)
        assert r_def.fuel_liters == pytest.approx(60.0)
        assert r_march.fuel_liters == pytest.approx(160.0)
        assert r_combat.fuel_liters == pytest.approx(210.0)

    def test_medical_scales_with_activity(self) -> None:
        engine = _make_engine()
        cfg = ConsumptionConfig()
        r_idle = engine.compute_consumption(100, 0, 0.0, int(ActivityLevel.IDLE), 1.0)
        r_def = engine.compute_consumption(100, 0, 0.0, int(ActivityLevel.DEFENSE), 1.0)
        r_combat = engine.compute_consumption(100, 0, 0.0, int(ActivityLevel.COMBAT), 1.0)
        assert r_idle.medical_units == pytest.approx(cfg.base_medical_per_person_per_hour * 100.0)
        assert r_def.medical_units == pytest.approx(r_idle.medical_units * 2.0)
        assert r_combat.medical_units == pytest.approx(r_idle.medical_units * 5.0)

    def test_zero_personnel_zero_class_i_and_medical(self) -> None:
        engine = _make_engine()
        r = engine.compute_consumption(0, 0, 0.0, int(ActivityLevel.IDLE), 1.0)
        assert r.ration_mre_units == 0.0
        assert r.water_liters == 0.0
        assert r.fuel_liters == 0.0
        assert r.medical_units == 0.0

    def test_as_dict_emits_only_cataloged_items_never_ammo_generic(self) -> None:
        loader = _catalog_loader()
        catalog = set(loader.available_items())
        engine = _make_engine()
        r = engine.compute_consumption(10, 5, 40.0, int(ActivityLevel.COMBAT), 1.0)
        payload = r.as_dict()
        assert int(SupplyClass.CLASS_V) not in payload
        for supply_class, items in payload.items():
            for item_id, qty in items.items():
                assert item_id != "ammo_generic"
                assert item_id in catalog
                assert int(loader.get_definition(item_id).supply_class_enum) == supply_class
                assert qty > 0.0


# ---------------------------------------------------------------------------
# Environmental coupling
# ---------------------------------------------------------------------------


class TestEnvironmentalEffects:
    def test_hot_weather_doubles_water_per_atp_4_44(self) -> None:
        engine = _make_engine()
        env_hot = EnvironmentConditions(temperature_c=40.0)
        env_normal = EnvironmentConditions(temperature_c=20.0)
        r_hot = engine.compute_consumption(10, 0, 0.0, int(ActivityLevel.IDLE), 1.0, env_hot)
        r_normal = engine.compute_consumption(10, 0, 0.0, int(ActivityLevel.IDLE), 1.0, env_normal)
        assert r_hot.water_liters == pytest.approx(r_normal.water_liters * 2.0)

    def test_cold_weather_increases_fuel_for_both_idle_and_march(self) -> None:
        engine = _make_engine()
        env_cold = EnvironmentConditions(temperature_c=-15.0)
        env_normal = EnvironmentConditions(temperature_c=20.0)
        for activity in (ActivityLevel.IDLE, ActivityLevel.MARCH):
            r_cold = engine.compute_consumption(0, 1, 40.0, int(activity), 1.0, env_cold)
            r_normal = engine.compute_consumption(0, 1, 40.0, int(activity), 1.0, env_normal)
            assert r_cold.fuel_liters == pytest.approx(r_normal.fuel_liters * 1.25)

    @pytest.mark.parametrize(
        ("ground_state", "expected_mult"),
        [
            (GroundState.DRY, 1.0),
            (GroundState.WET, 1.15),
            (GroundState.MUD, 1.8),
            (GroundState.SNOW, 1.25),
            (GroundState.ICE, 1.1),
        ],
    )
    def test_ground_state_penalizes_mobile_fuel_only(
        self,
        ground_state: GroundState,
        expected_mult: float,
    ) -> None:
        engine = _make_engine()
        env_ground = EnvironmentConditions(ground_state=int(ground_state))
        env_dry = EnvironmentConditions(ground_state=int(GroundState.DRY))

        r_march = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.MARCH), 1.0, env_ground)
        r_march_dry = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.MARCH), 1.0, env_dry)
        assert r_march.fuel_liters == pytest.approx(r_march_dry.fuel_liters * expected_mult)

        # Stationary IDLE does not incur surface rolling resistance drag.
        r_idle = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.IDLE), 1.0, env_ground)
        r_idle_dry = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.IDLE), 1.0, env_dry)
        assert r_idle.fuel_liters == pytest.approx(r_idle_dry.fuel_liters)

    def test_combined_cold_and_mud_during_march(self) -> None:
        engine = _make_engine()
        env = EnvironmentConditions(
            temperature_c=-15.0,
            ground_state=int(GroundState.MUD),
        )
        r = engine.compute_consumption(0, 1, 40.0, int(ActivityLevel.MARCH), 1.0, env)
        # 40 (idle base) * 4.0 (march) * 1.8 (mud) * 1.25 (cold) = 360.0
        assert r.fuel_liters == pytest.approx(360.0)


# ---------------------------------------------------------------------------
# Profile-backed demand & fail-closed validation
# ---------------------------------------------------------------------------


class TestProfileDemandAndValidation:
    def test_compute_profile_demand_combines_regimes_and_overrides(self) -> None:
        loader = _catalog_loader()
        engine = _make_engine()
        demand = engine.compute_profile_demand(
            idle_rates_per_hour={
                int(SupplyClass.CLASS_III): {"fuel_diesel": 40.0},
                int(SupplyClass.CLASS_I): {"water_potable": 4.0},
            },
            activity_rate_overrides={
                ActivityLevel.COMBAT: {
                    int(SupplyClass.CLASS_III): {"fuel_diesel": 300.0},
                },
            },
            activity_seconds_by_regime={
                "MARCH:TEMPERATE:MUD": 1800.0,
                "COMBAT:HOT:DRY": 1800.0,
            },
            item_loader=loader,
        )
        # March: 0.5h * 40 * 4.0 * 1.8 = 144.0 L diesel; 0.5h * 4 * 1.5 = 3.0 L water
        # Combat (explicit override): 0.5h * 300 * 1.0 = 150.0 L diesel; no water in override
        assert demand[int(SupplyClass.CLASS_III)]["fuel_diesel"] == pytest.approx(294.0)
        assert demand[int(SupplyClass.CLASS_I)]["water_potable"] == pytest.approx(3.0)

    def test_compute_profile_demand_rejects_uncataloged_item(self) -> None:
        loader = _catalog_loader()
        engine = _make_engine()
        with pytest.raises(ValueError, match="ammo_generic"):
            engine.compute_profile_demand(
                idle_rates_per_hour={
                    int(SupplyClass.CLASS_V): {"ammo_generic": 10.0},
                },
                activity_rate_overrides=None,
                activity_seconds_by_regime={"COMBAT:TEMPERATE:DRY": 3600.0},
                item_loader=loader,
            )

    @pytest.mark.parametrize("bad_activity", [99, -1, True, "COMBAT"])
    def test_compute_consumption_rejects_invalid_activity(
        self,
        bad_activity: object,
    ) -> None:
        engine = _make_engine()
        with pytest.raises(ValueError, match="activity"):
            engine.compute_consumption(
                4,
                1,
                40.0,
                bad_activity,  # type: ignore[arg-type]
                1.0,
            )

    @pytest.mark.parametrize("bad_ground", [99, -1, True])
    def test_compute_consumption_rejects_invalid_ground_state(
        self,
        bad_ground: object,
    ) -> None:
        engine = _make_engine()
        env = EnvironmentConditions(ground_state=bad_ground)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="ground state"):
            engine.compute_consumption(4, 1, 40.0, int(ActivityLevel.MARCH), 1.0, env)

    def test_compute_consumption_rejects_nonfinite_temperature_and_negative_dt(
        self,
    ) -> None:
        engine = _make_engine()
        with pytest.raises(ValueError, match="temperature_c"):
            engine.compute_consumption(
                4,
                1,
                40.0,
                int(ActivityLevel.IDLE),
                1.0,
                EnvironmentConditions(temperature_c=math.nan),
            )
        with pytest.raises(ValueError, match="dt_hours"):
            engine.compute_consumption(4, 1, 40.0, int(ActivityLevel.IDLE), -1.0)

    def test_config_rejects_typos_and_inverted_thresholds(self) -> None:
        with pytest.raises(ValidationError, match="march_fuel_multipler"):
            ConsumptionConfig.model_validate({"march_fuel_multipler": 3.0})
        with pytest.raises(ValidationError, match="cold_weather_threshold_c"):
            ConsumptionConfig(
                cold_weather_threshold_c=40.0,
                hot_weather_threshold_c=35.0,
            )


# ---------------------------------------------------------------------------
# Naval fuel consumption
# ---------------------------------------------------------------------------


class TestNavalFuelConsumption:
    def test_cubic_law(self) -> None:
        engine = _make_engine()
        fuel = engine.fuel_consumption_naval(
            speed_mps=15.0,
            dt_hours=1.0,
            max_speed_mps=15.0,
            fuel_capacity_liters=10000.0,
            design_endurance_hours=100.0,
        )
        assert fuel == pytest.approx(100.0)

    def test_half_speed_one_eighth_fuel(self) -> None:
        engine = _make_engine()
        fuel_full = engine.fuel_consumption_naval(
            speed_mps=20.0,
            dt_hours=1.0,
            max_speed_mps=20.0,
            fuel_capacity_liters=10000.0,
            design_endurance_hours=100.0,
        )
        fuel_half = engine.fuel_consumption_naval(
            speed_mps=10.0,
            dt_hours=1.0,
            max_speed_mps=20.0,
            fuel_capacity_liters=10000.0,
            design_endurance_hours=100.0,
        )
        assert fuel_half == pytest.approx(fuel_full * 0.125)

    def test_zero_speed_and_zero_max_speed(self) -> None:
        engine = _make_engine()
        assert engine.fuel_consumption_naval(0.0, 1.0, 15.0, 10000.0, 100.0) == 0.0
        assert engine.fuel_consumption_naval(10.0, 1.0, 0.0, 10000.0, 100.0) == 0.0


# ---------------------------------------------------------------------------
# ConsumptionResult & state protocol
# ---------------------------------------------------------------------------


class TestConsumptionResultAndState:
    def test_as_dict_excludes_zeros(self) -> None:
        r = ConsumptionResult(ration_mre_units=10.0)
        d = r.as_dict()
        assert d == {int(SupplyClass.CLASS_I): {"ration_mre": 10.0}}

    def test_get_set_state_and_reject_corrupt_state(self) -> None:
        engine = _make_engine()
        state = engine.get_state()
        assert state == {}
        engine2 = _make_engine()
        engine2.set_state(state)
        assert engine2.get_state() == {}
        with pytest.raises(ValueError, match="empty dict"):
            engine2.set_state({"unexpected": 1})
