"""Production-path behavioral tests for Phase 124 / REM-037 scheduled CBRN & nuclear actions."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from api.run_manager import RunManager
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.equipment import EquipmentCategory
from stochastic_warfare.entities.personnel import PersonnelManager
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.engine import RuntimeExecutionMode
from stochastic_warfare.simulation.recorder import SimulationRecorder
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    ScenarioReferenceError,
)
from stochastic_warfare.tools.serializers import serialize_to_dict

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"


def _scenario_dict(
    *,
    era: str = "modern",
    blue_unit_type: str = "us_rifle_squad",
    red_unit_type: str = "m109a6",
    blue_pos: tuple[float, float] = (5000.0, 5000.0),
    red_pos: tuple[float, float] = (5000.0, 1000.0),
    tick_s: float = 10.0,
    duration_hours: float = 1.0,
    width_m: float = 10000.0,
    height_m: float = 10000.0,
    cbrn_config: dict[str, Any] | None = None,
    calibration_overrides: dict[str, Any] | None = None,
    blue_extra_units: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base = yaml.safe_load(
        (DATA_DIR / "scenarios/test_scenario/scenario.yaml").read_text(encoding="utf-8"),
    )
    blue_units: list[dict[str, Any]] = [
        {"unit_type": blue_unit_type, "count": 1, "position": [blue_pos[0], blue_pos[1]]},
    ]
    if blue_extra_units:
        blue_units.extend(blue_extra_units)
    cal: dict[str, Any] = {
        "roe_level": "WEAPONS_HOLD",
        "defensive_sides": ["blue", "red"],
    }
    if calibration_overrides:
        cal.update(calibration_overrides)
    payload: dict[str, Any] = {
        "name": "Phase 124 CBRN Production Control",
        "date": base["date"],
        "duration_hours": duration_hours,
        "era": era,
        "tick_duration_seconds": tick_s,
        "terrain": {
            "width_m": width_m,
            "height_m": height_m,
            "cell_size_m": 100.0,
            "base_elevation_m": 100.0,
            "terrain_type": "flat_desert",
        },
        "sides": [
            {"side": "blue", "units": blue_units},
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": red_unit_type,
                        "count": 1,
                        "position": [red_pos[0], red_pos[1]],
                    },
                ],
            },
        ],
        "calibration_overrides": cal,
    }
    if cbrn_config is not None:
        payload["cbrn_config"] = cbrn_config
    return payload


def _chem_asset(
    *,
    asset_id: str = "red_chem_1",
    owner_side: str = "red",
    owner_unit_id: str = "red_m109a6_0000",
    source_equipment_index: int = 0,
    weapon_id: str = "m284_155mm",
    delivery_method: str = "artillery",
    delivery_profile_id: str | None = "artillery_chemical_shell",
    allowed_agent_ids: list[str] | None = None,
    rounds_available: int = 6,
    reload_time_s: float = 0.0,
) -> dict[str, Any]:
    return {
        "asset_id": asset_id,
        "owner_side": owner_side,
        "owner_unit_id": owner_unit_id,
        "source_equipment_index": source_equipment_index,
        "weapon_id": weapon_id,
        "delivery_method": delivery_method,
        "delivery_profile_id": delivery_profile_id,
        "payload_kind": "chemical_biological_radiological",
        "allowed_agent_ids": allowed_agent_ids or ["sarin"],
        "rounds_available": rounds_available,
        "reload_time_s": reload_time_s,
    }


def _nuke_asset(
    *,
    asset_id: str = "red_nuke_1",
    owner_side: str = "red",
    owner_unit_id: str = "red_m109a6_0000",
    source_equipment_index: int = 0,
    weapon_id: str = "m284_155mm",
    delivery_method: str = "artillery",
    nuclear_weapon_id: str = "tactical_10kt",
    rounds_available: int = 1,
    reload_time_s: float = 0.0,
) -> dict[str, Any]:
    return {
        "asset_id": asset_id,
        "owner_side": owner_side,
        "owner_unit_id": owner_unit_id,
        "source_equipment_index": source_equipment_index,
        "weapon_id": weapon_id,
        "delivery_method": delivery_method,
        "payload_kind": "nuclear",
        "nuclear_weapon_id": nuclear_weapon_id,
        "rounds_available": rounds_available,
        "reload_time_s": reload_time_s,
    }


def _chem_action(
    *,
    action_id: str = "sarin_strike_1",
    asset_id: str = "red_chem_1",
    agent_id: str = "sarin",
    target_position: list[float] | None = None,
    time_s: float = 10.0,
    quantity_kg: float = 10.0,
    rounds_required: int = 3,
    authorized: bool = True,
    level: str = "theater_command",
    authority_id: str = "red_theater_cmd",
) -> dict[str, Any]:
    return {
        "action_type": "agent_release",
        "action_id": action_id,
        "asset_id": asset_id,
        "agent_id": agent_id,
        "target_position": target_position or [5000.0, 5000.0],
        "time_s": time_s,
        "quantity_kg": quantity_kg,
        "rounds_required": rounds_required,
        "authorization": {
            "authorized": authorized,
            "level": level,
            "authority_id": authority_id,
            "order_reference": "OPORD-CBRN-TEST",
        },
    }


def _nuke_action(
    *,
    action_id: str = "nuke_strike_1",
    asset_id: str = "red_nuke_1",
    nuclear_weapon_id: str = "tactical_10kt",
    target_position: list[float] | None = None,
    time_s: float = 10.0,
    yield_kt: float = 10.0,
    airburst: bool = False,
    authorized: bool = True,
    authority_id: str = "red_nca_cmd",
) -> dict[str, Any]:
    return {
        "action_type": "nuclear_detonation",
        "action_id": action_id,
        "asset_id": asset_id,
        "nuclear_weapon_id": nuclear_weapon_id,
        "target_position": target_position or [5000.0, 5000.0],
        "time_s": time_s,
        "yield_kt": yield_kt,
        "airburst": airburst,
        "rounds_required": 1,
        "authorization": {
            "authorized": authorized,
            "level": "national_command_authority",
            "authority_id": authority_id,
            "order_reference": "EAP-NUC-TEST",
        },
    }


def _make_started_recorder(ctx: Any) -> SimulationRecorder:
    recorder = SimulationRecorder(ctx.event_bus)
    recorder.start()
    return recorder


def _build_session(
    raw: dict[str, Any],
    *,
    seed: int = 42,
    max_ticks: int = 6,
) -> RuntimeSession:
    config = CampaignScenarioConfig.model_validate(raw)
    prepared: PreparedScenario = SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id="cbrn"),),
    )
    return prepared.build(
        "cbrn",
        seed=seed,
        max_ticks=max_ticks,
        campaign_config=CampaignConfig(enable_strategic_movement=False),
        recorder_factory=_make_started_recorder,
        execution_mode=RuntimeExecutionMode.STRICT,
    )


class TestPreflightAndEraGates:
    """Fail-closed preflight topology, authorization, and era/capability gates."""

    @pytest.mark.parametrize(
        ("era", "unit_type"),
        [
            ("ancient_medieval", "roman_legionary_cohort"),
            ("napoleonic", "british_line_infantry"),
            ("ww2", "sherman_m4a3"),
        ],
    )
    def test_cbrn_disabled_eras_reject_enable_cbrn(self, era: str, unit_type: str) -> None:
        raw = _scenario_dict(
            era=era,
            blue_unit_type=unit_type,
            red_unit_type=unit_type,
            cbrn_config={"enable_cbrn": True},
        )
        with pytest.raises(ScenarioReferenceError, match="disabled"):
            _build_session(raw)

    def test_ww1_rejects_nuclear_and_modern_nerve_agents_but_executes_historical_chlorine(self) -> None:
        # 1. WW1 nuclear action rejected fail-closed
        ww1_nuke = _scenario_dict(
            era="ww1",
            blue_unit_type="british_infantry_platoon",
            red_unit_type="fk96_battery",
            blue_pos=(5000.0, 5000.0),
            red_pos=(5000.0, 2000.0),
            cbrn_config={
                "enable_cbrn": True,
                "delivery_assets": [
                    _nuke_asset(
                        owner_unit_id="red_fk96_battery_0000",
                        weapon_id="77mm_fk96",
                    ),
                ],
                "scheduled_actions": [_nuke_action()],
            },
        )
        with pytest.raises(ScenarioReferenceError, match="Nuclear CBRN.*unsupported in era 'ww1'"):
            _build_session(ww1_nuke)

        # 2. WW1 modern nerve agent (sarin) rejected fail-closed
        ww1_sarin = _scenario_dict(
            era="ww1",
            blue_unit_type="british_infantry_platoon",
            red_unit_type="fk96_battery",
            blue_pos=(5000.0, 5000.0),
            red_pos=(5000.0, 2000.0),
            cbrn_config={
                "enable_cbrn": True,
                "delivery_assets": [
                    _chem_asset(
                        owner_unit_id="red_fk96_battery_0000",
                        weapon_id="77mm_fk96",
                        delivery_profile_id=None,
                        allowed_agent_ids=["sarin"],
                    ),
                ],
                "scheduled_actions": [_chem_action(agent_id="sarin", quantity_kg=10.0, rounds_required=1)],
            },
        )
        with pytest.raises(ScenarioReferenceError, match="unsupported in era 'ww1'"):
            _build_session(ww1_sarin)

        # 3. WW1 historical chlorine gas via FK96 field gun succeeds with _nuclear=None
        ww1_chlorine = _scenario_dict(
            era="ww1",
            blue_unit_type="british_infantry_platoon",
            red_unit_type="fk96_battery",
            blue_pos=(5000.0, 5000.0),
            red_pos=(5000.0, 2000.0),
            cbrn_config={
                "enable_cbrn": True,
                "auto_mopp_response": False,
                "delivery_assets": [
                    _chem_asset(
                        owner_unit_id="red_fk96_battery_0000",
                        weapon_id="77mm_fk96",
                        delivery_profile_id=None,
                        allowed_agent_ids=["chlorine"],
                        rounds_available=4,
                    ),
                ],
                "scheduled_actions": [
                    _chem_action(
                        action_id="ypres_chlorine_salvo",
                        agent_id="chlorine",
                        quantity_kg=400.0,
                        rounds_required=2,
                        time_s=10.0,
                    ),
                ],
            },
        )
        sess = _build_session(ww1_chlorine, max_ticks=3)
        assert sess.context.cbrn_engine is not None
        assert sess.context.cbrn_engine._nuclear is None
        sess.step()
        assert sess.context.cbrn_engine.scheduled_action_record("ypres_chlorine_salvo")["disposition"] == "executed"
        assert sess.context.cbrn_engine.delivery_asset_state("red_chem_1")["rounds_remaining"] == 2
        assert sess.context.cbrn_engine._contamination.is_contaminated(Position(5000.0, 5000.0, 0.0))

    @pytest.mark.parametrize(
        ("mutator", "expected_match"),
        [
            (
                lambda c: c["scheduled_actions"][0]["authorization"].__setitem__("authorized", False),
                "lacks release authorization",
            ),
            (
                lambda c: c["delivery_assets"][0].__setitem__("owner_unit_id", "red_m109a6_9999"),
                "not found on side",
            ),
            (
                lambda c: c["delivery_assets"][0].__setitem__("weapon_id", "wrong_weapon"),
                "cannot bind unique live weapon",
            ),
            (
                lambda c: c["delivery_assets"][0].__setitem__("source_equipment_index", 1)
                or c["delivery_assets"][0].__setitem__("weapon_id", "m2hb_50cal"),
                "incompatible with delivery_method",
            ),
            (
                lambda c: c["delivery_assets"][0].__setitem__("allowed_agent_ids", ["mustard_gas"])
                or c["scheduled_actions"][0].__setitem__("agent_id", "mustard_gas"),
                "unknown catalog agent",
            ),
            (
                lambda c: c["delivery_assets"][0].__setitem__("allowed_agent_ids", ["nuclear_fallout"])
                or c["scheduled_actions"][0].__setitem__("agent_id", "nuclear_fallout"),
                "cannot load 'nuclear_fallout'",
            ),
            (
                lambda c: c["scheduled_actions"][0].__setitem__("quantity_kg", 50.0),
                "exceeds .* capacity",
            ),
            (
                # m284_155mm min_range_m is 3000m; target at 1500m from red (5000,1000) is inside min range
                lambda c: c["scheduled_actions"][0].__setitem__("target_position", [5000.0, 2000.0]),
                "outside .* envelope",
            ),
        ],
    )
    def test_preflight_rejects_invalid_live_topology_fail_closed(
        self,
        mutator: Any,
        expected_match: str,
    ) -> None:
        cbrn = {
            "enable_cbrn": True,
            "delivery_assets": [_chem_asset()],
            "scheduled_actions": [_chem_action()],
        }
        mutator(cbrn)
        raw = _scenario_dict(cbrn_config=cbrn)
        with pytest.raises(ScenarioReferenceError, match=expected_match):
            _build_session(raw)

    def test_preflight_rejects_yield_exceeding_warhead_max(self) -> None:
        raw = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "delivery_assets": [_nuke_asset()],
                "scheduled_actions": [_nuke_action(yield_kt=25.0)],
            },
        )
        with pytest.raises(ScenarioReferenceError, match="exceeds catalog warhead"):
            _build_session(raw)


class TestEnabledDisabledAndAllFourDomains:
    """Enabled vs disabled A/B controls and chemical, biological, radiological, nuclear effects."""

    def test_enabled_vs_disabled_chemical_and_mopp0_vs_mopp4_controls(self) -> None:
        base_cbrn = {
            "enable_cbrn": True,
            "auto_mopp_response": True,
            "default_mopp_level": 0,
            "delivery_assets": [_chem_asset(rounds_available=6)],
            "scheduled_actions": [_chem_action(time_s=10.0, quantity_kg=10.0, rounds_required=3)],
        }
        disabled_cbrn = copy.deepcopy(base_cbrn)
        disabled_cbrn["enable_cbrn"] = False

        mopp4_cbrn = copy.deepcopy(base_cbrn)
        mopp4_cbrn["default_mopp_level"] = 4

        sess_disabled = _build_session(_scenario_dict(cbrn_config=disabled_cbrn), seed=42, max_ticks=4)
        sess_mopp0 = _build_session(_scenario_dict(cbrn_config=base_cbrn), seed=42, max_ticks=4)
        sess_mopp4 = _build_session(_scenario_dict(cbrn_config=mopp4_cbrn), seed=42, max_ticks=4)

        assert sess_disabled.context.cbrn_engine is None
        assert "cbrn_engine" not in sess_disabled.context.get_state()
        cbrn_rng_initial = copy.deepcopy(
            sess_disabled.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state,
        )

        for _ in range(3):
            sess_disabled.step()
            sess_mopp0.step()
            sess_mopp4.step()

        assert (
            sess_disabled.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state
            == cbrn_rng_initial
        )
        assert (
            sess_mopp0.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state
            != cbrn_rng_initial
        )

        # Disabled control: zero CBRN events, blue untouched at 9/9 effective
        blue_dis = sess_disabled.context.units_by_side["blue"][0]
        assert blue_dis.status is UnitStatus.ACTIVE
        assert PersonnelManager.effective_count(blue_dis.personnel) == 9
        assert not [e for e in sess_disabled.recorder.events if e.source == "cbrn"]

        # Enabled MOPP-0: sarin released once, inventory debited 6->3, real personnel casualties applied
        blue_m0 = sess_mopp0.context.units_by_side["blue"][0]
        cbrn_m0 = sess_mopp0.context.cbrn_engine
        assert cbrn_m0 is not None
        assert cbrn_m0.delivery_asset_state("red_chem_1")["rounds_remaining"] == 3
        assert cbrn_m0.scheduled_action_record("sarin_strike_1")["disposition"] == "executed"
        assert PersonnelManager.effective_count(blue_m0.personnel) < 9
        assert len(blue_m0.personnel) == 9  # Roster length preserved
        event_types_m0 = [e.event_type for e in sess_mopp0.recorder.events]
        assert "CBRNReleaseEvent" in event_types_m0
        assert "CBRNActionExecutedEvent" in event_types_m0
        assert "CBRNCasualtyEvent" in event_types_m0
        assert "PersonnelCasualtyEvent" in event_types_m0
        assert "DamageEvent" in event_types_m0

        # Enabled MOPP-4 control: same sarin cloud hits, but MOPP-4 prevents casualties
        blue_m4 = sess_mopp4.context.units_by_side["blue"][0]
        assert PersonnelManager.effective_count(blue_m4.personnel) == 9
        assert blue_m4.status is UnitStatus.ACTIVE
        assert sess_mopp4.context.cbrn_engine.get_mopp_level(blue_m4.entity_id) == 4

        # API frame & serializer exposure check
        frame = RunManager._capture_frame(3, sess_mopp0.context)
        blue_frame = next(u for u in frame["units"] if u["id"] == blue_m0.entity_id)
        assert blue_frame["hp"] < 1.0
        serialized_events = serialize_to_dict(sess_mopp0.recorder.events)
        assert any(ev["event_type"] == "CBRNActionExecutedEvent" for ev in serialized_events)

    def test_biological_and_radiological_scheduled_actions_produce_real_casualties(self) -> None:
        # Biological (anthrax)
        bio_raw = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "auto_mopp_response": False,
                "delivery_assets": [
                    _chem_asset(
                        delivery_profile_id=None,
                        allowed_agent_ids=["anthrax"],
                        rounds_available=4,
                    ),
                ],
                "scheduled_actions": [
                    _chem_action(
                        action_id="anthrax_release",
                        agent_id="anthrax",
                        quantity_kg=800.0,
                        rounds_required=2,
                        time_s=10.0,
                    ),
                ],
            },
        )
        bio_sess = _build_session(bio_raw, seed=11, max_ticks=5)
        for _ in range(3):
            bio_sess.step()
        blue_bio = bio_sess.context.units_by_side["blue"][0]
        assert bio_sess.context.cbrn_engine.scheduled_action_record("anthrax_release")["disposition"] == "executed"
        assert bio_sess.context.cbrn_engine.delivery_asset_state("red_chem_1")["rounds_remaining"] == 2
        assert bio_sess.context.cbrn_engine._casualty.get_dosage(blue_bio.entity_id, "anthrax") > 0.0
        assert PersonnelManager.effective_count(blue_bio.personnel) < 9

        # Radiological (Cs-137)
        rad_raw = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "auto_mopp_response": False,
                "delivery_assets": [
                    _chem_asset(
                        delivery_profile_id=None,
                        allowed_agent_ids=["cs137"],
                        rounds_available=4,
                    ),
                ],
                "scheduled_actions": [
                    _chem_action(
                        action_id="cs137_rdd_strike",
                        agent_id="cs137",
                        quantity_kg=250.0,
                        rounds_required=1,
                        time_s=10.0,
                    ),
                ],
            },
        )
        rad_sess = _build_session(rad_raw, seed=17, max_ticks=5)
        for _ in range(3):
            rad_sess.step()
        blue_rad = rad_sess.context.units_by_side["blue"][0]
        assert rad_sess.context.cbrn_engine.scheduled_action_record("cs137_rdd_strike")["disposition"] == "executed"
        assert rad_sess.context.cbrn_engine._casualty.get_radiation_dose_gy(blue_rad.entity_id) > 0.0
        assert PersonnelManager.effective_count(blue_rad.personnel) < 9

    def test_nuclear_ground_burst_vs_airburst_and_disabled_control(self) -> None:
        # Place one blue squad at ground zero (5000, 5000) and one blue tank at EMP range (5000, 7500)
        extra = [{"unit_type": "m1a2", "count": 1, "position": [5000.0, 7500.0]}]
        ground_cbrn = {
            "enable_cbrn": True,
            "auto_mopp_response": False,
            "delivery_assets": [_nuke_asset()],
            "scheduled_actions": [_nuke_action(time_s=10.0, yield_kt=10.0, airburst=False)],
        }
        air_cbrn = copy.deepcopy(ground_cbrn)
        air_cbrn["scheduled_actions"][0]["airburst"] = True
        disabled_cbrn = copy.deepcopy(ground_cbrn)
        disabled_cbrn["enable_cbrn"] = False

        sess_ground = _build_session(_scenario_dict(cbrn_config=ground_cbrn, blue_extra_units=extra), seed=42, max_ticks=4)
        sess_air = _build_session(_scenario_dict(cbrn_config=air_cbrn, blue_extra_units=extra), seed=42, max_ticks=4)
        sess_dis = _build_session(_scenario_dict(cbrn_config=disabled_cbrn, blue_extra_units=extra), seed=42, max_ticks=4)

        elev_before = float(sess_ground.context.heightmap.elevation_at(Position(5000.0, 5000.0, 0.0)))
        for _ in range(2):
            sess_ground.step()
            sess_air.step()
            sess_dis.step()

        # Disabled control: zero casualties, intact heightmap, intact electronics
        assert sess_dis.context.units_by_side["blue"][0].status is UnitStatus.ACTIVE
        assert float(sess_dis.context.heightmap.elevation_at(Position(5000.0, 5000.0, 0.0))) == elev_before

        # Ground burst: blue squad destroyed on authoritative personnel, crater formed,
        # fallout plume created, EMP disabled electronics on distant tank
        gz_unit = sess_ground.context.units_by_side["blue"][0]
        far_tank = sess_ground.context.units_by_side["blue"][1]
        assert gz_unit.status is UnitStatus.DESTROYED
        assert PersonnelManager.effective_count(gz_unit.personnel) == 0
        assert float(sess_ground.context.heightmap.elevation_at(Position(5000.0, 5000.0, 0.0))) < elev_before
        rec_g = sess_ground.context.cbrn_engine.scheduled_action_record("nuke_strike_1")
        assert rec_g["disposition"] == "executed"
        assert rec_g["rounds_expended"] == 1
        assert rec_g["effect_receipt"]["fallout_puff_id"] is not None
        assert sess_ground.context.cbrn_engine.delivery_asset_state("red_nuke_1")["rounds_remaining"] == 0
        # EMP disabled at least one electronic equipment item on the tank within EMP radius
        electronic_items = [
            e for e in far_tank.equipment
            if e.category in {EquipmentCategory.SENSOR, EquipmentCategory.COMMUNICATION, EquipmentCategory.NAVIGATION, EquipmentCategory.POWER}
        ]
        assert electronic_items
        if far_tank.entity_id in rec_g["effect_receipt"]["emp_affected_unit_ids"]:
            assert all(not e.operational for e in electronic_items)
        g_event_types = [e.event_type for e in sess_ground.recorder.events]
        assert "NuclearDetonationEvent" in g_event_types
        assert "EMPEvent" in g_event_types
        assert "FalloutPlumeEvent" in g_event_types
        assert "CBRNActionExecutedEvent" in g_event_types
        assert "UnitDestroyedEvent" in g_event_types

        # Airburst: destroys target, NO crater, NO fallout plume
        assert sess_air.context.units_by_side["blue"][0].status is UnitStatus.DESTROYED
        assert float(sess_air.context.heightmap.elevation_at(Position(5000.0, 5000.0, 0.0))) == elev_before
        rec_a = sess_air.context.cbrn_engine.scheduled_action_record("nuke_strike_1")
        assert rec_a["effect_receipt"]["fallout_puff_id"] is None
        assert "FalloutPlumeEvent" not in [e.event_type for e in sess_air.recorder.events]


class TestRuntimeFailureControlsAndDeterminism:
    """Unavailable launcher/inventory/reload/range/auth runtime failures & replay."""

    def test_inventory_exhaustion_and_reload_cooldown_controls(self) -> None:
        # 1. Inventory exhaustion: 1 round available, 2 actions each needing 1 round
        raw_inv = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "auto_mopp_response": False,
                "delivery_assets": [_chem_asset(rounds_available=1, reload_time_s=0.0)],
                "scheduled_actions": [
                    _chem_action(action_id="a1", time_s=10.0, quantity_kg=3.0, rounds_required=1),
                    _chem_action(action_id="a2", time_s=20.0, quantity_kg=3.0, rounds_required=1),
                ],
            },
        )
        sess = _build_session(raw_inv, seed=42, max_ticks=5)
        sess.step()  # t=10 -> a1 executes
        assert sess.context.cbrn_engine.scheduled_action_record("a1")["disposition"] == "executed"
        assert sess.context.cbrn_engine.delivery_asset_state("red_chem_1")["rounds_remaining"] == 0
        puffs_after_a1 = len(sess.context.cbrn_engine._dispersal.puffs)
        sess.step()  # t=20 -> a2 fails insufficient_delivery_inventory
        rec_a2 = sess.context.cbrn_engine.scheduled_action_record("a2")
        assert rec_a2["disposition"] == "failed"
        assert rec_a2["failure_reason"] == "insufficient_delivery_inventory"
        assert rec_a2["rounds_expended"] == 0
        assert len(sess.context.cbrn_engine._dispersal.puffs) == puffs_after_a1
        failed_events = [e for e in sess.recorder.events if e.event_type == "CBRNActionFailedEvent"]
        assert len(failed_events) == 1
        assert failed_events[0].data["reason"] == "insufficient_delivery_inventory"

        # 2. Reload cooldown: 2 rounds available, reload_time_s=60.0, actions at t=10 and t=20
        raw_reload = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "auto_mopp_response": False,
                "delivery_assets": [_chem_asset(rounds_available=2, reload_time_s=60.0)],
                "scheduled_actions": [
                    _chem_action(action_id="r1", time_s=10.0, quantity_kg=3.0, rounds_required=1),
                    _chem_action(action_id="r2", time_s=20.0, quantity_kg=3.0, rounds_required=1),
                ],
            },
        )
        sess_r = _build_session(raw_reload, seed=42, max_ticks=5)
        sess_r.step()
        sess_r.step()
        assert sess_r.context.cbrn_engine.scheduled_action_record("r1")["disposition"] == "executed"
        rec_r2 = sess_r.context.cbrn_engine.scheduled_action_record("r2")
        assert rec_r2["disposition"] == "failed"
        assert rec_r2["failure_reason"] == "delivery_asset_reloading"
        assert sess_r.context.cbrn_engine.delivery_asset_state("red_chem_1")["rounds_remaining"] == 1

    @pytest.mark.parametrize(
        ("fault_kind", "expected_reason"),
        [
            ("destroy_owner", "owner_unit_inactive"),
            ("break_weapon", "delivery_weapon_inoperable"),
            ("move_out_of_range", "target_out_of_range"),
            ("revoke_auth", "authorization_revoked"),
        ],
    )
    def test_runtime_launcher_and_auth_failure_precedence_consumes_zero_rng_and_rounds(
        self,
        fault_kind: str,
        expected_reason: str,
    ) -> None:
        raw = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "delivery_assets": [_nuke_asset(rounds_available=1)],
                "scheduled_actions": [_nuke_action(action_id="n1", time_s=20.0)],
            },
        )
        sess = _build_session(raw, seed=42, max_ticks=5)
        sess.step()  # t=10 (pending)
        rng_before = copy.deepcopy(
            sess.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state,
        )
        red_unit = sess.context.units_by_side["red"][0]
        if fault_kind == "destroy_owner":
            red_unit.status = UnitStatus.DESTROYED
        elif fault_kind == "break_weapon":
            sess.context.unit_weapons[red_unit.entity_id][0].source_equipment.operational = False
        elif fault_kind == "move_out_of_range":
            red_unit.position = Position(5000.0, 4000.0, 0.0)  # 1000m < 3000m min_range
        elif fault_kind == "revoke_auth":
            sess.context.cbrn_engine.revoke_authorization("n1")

        sess.step()  # t=20 -> fails closed
        rec = sess.context.cbrn_engine.scheduled_action_record("n1")
        assert rec["disposition"] == "failed"
        assert rec["failure_reason"] == expected_reason
        assert rec["rounds_expended"] == 0
        assert sess.context.cbrn_engine.delivery_asset_state("red_nuke_1")["rounds_remaining"] == 1
        assert sess.context.cbrn_engine._nuclear._detonation_count == 0
        assert sess.context.units_by_side["blue"][0].status is UnitStatus.ACTIVE
        rng_after = sess.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state
        assert rng_after == rng_before

        # Extra ticks never retry or double-emit
        sess.step()
        failed_events = [e for e in sess.recorder.events if e.event_type == "CBRNActionFailedEvent"]
        assert len(failed_events) == 1

    def test_same_seed_fresh_replays_match_byte_for_byte(self) -> None:
        raw = _scenario_dict(
            cbrn_config={
                "enable_cbrn": True,
                "auto_mopp_response": True,
                "delivery_assets": [
                    _chem_asset(asset_id="c1", rounds_available=6),
                    _nuke_asset(asset_id="n1", rounds_available=1),
                ],
                "scheduled_actions": [
                    _chem_action(action_id="a1", asset_id="c1", time_s=10.0, quantity_kg=10.0, rounds_required=3),
                    _nuke_action(action_id="a2", asset_id="n1", time_s=30.0, yield_kt=10.0, airburst=False),
                ],
            },
        )
        s1 = _build_session(raw, seed=77, max_ticks=5)
        s2 = _build_session(raw, seed=77, max_ticks=5)
        for _ in range(4):
            s1.step()
            s2.step()
        assert s1.engine.checkpoint() == s2.engine.checkpoint()
        assert s1.recorder.events == s2.recorder.events
