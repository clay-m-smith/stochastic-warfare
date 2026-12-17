"""Production-path behavioral tests for Phase 123 / REM-036 C2 communications topology."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from api.schemas import EventItem
from stochastic_warfare.c2.ai.ooda import OODAPhase
from stochastic_warfare.tools.serializers import serialize_to_dict
from stochastic_warfare.core.types import ModuleId
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.organization.echelons import EchelonLevel
from stochastic_warfare.simulation.battle import BattleManager
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.force_builder import InitialUnitConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    CommJammingZoneConfig,
    CommLinkConfig,
    CommNetConfig,
    CommunicationsScenarioConfig,
    CommUnitAssignmentConfig,
    ScenarioReferenceError,
    SideConfig,
    TerrainConfig,
    TickResolutionConfig,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
VARIANT_ID = "c2-comms-default"


def _make_modern_config(
    *,
    communications: CommunicationsScenarioConfig,
    blue_positions: tuple[tuple[float, float], ...] = (
        (1_000.0, 5_000.0),
        (4_000.0, 5_000.0),
        (6_000.0, 5_000.0),
    ),
    red_positions: tuple[tuple[float, float], ...] = (
        (6_800.0, 5_000.0),
        (7_000.0, 5_200.0),
    ),
    enable_c2_friction: bool = False,
    c2_min_effectiveness: float = 0.0,
    enable_command_hierarchy: bool = False,
) -> CampaignScenarioConfig:
    return CampaignScenarioConfig(
        name="Phase 123 C2 Comms Topology Test",
        date="2024-06-15T12:00:00Z",
        duration_hours=1.0,
        latitude=32.0,
        longitude=44.0,
        era="modern",
        tick_duration_seconds=5.0,
        tick_resolution=TickResolutionConfig(strategic_s=60.0, operational_s=30.0, tactical_s=5.0),
        terrain=TerrainConfig(
            width_m=25_000.0,
            height_m=15_000.0,
            cell_size_m=100.0,
            terrain_type="flat_desert",
        ),
        sides=[
            SideConfig(
                side="blue",
                units=[
                    InitialUnitConfig(unit_type="m1a2", count=1, position=[x, y])
                    for x, y in blue_positions
                ],
                experience_level=0.8,
                morale_initial="STEADY",
                commander_profile="aggressive_armor",
                doctrine_template="us_combined_arms",
            ),
            SideConfig(
                side="red",
                units=[
                    InitialUnitConfig(unit_type="t72m", count=1, position=[x, y])
                    for x, y in red_positions
                ],
                experience_level=0.6,
                morale_initial="STEADY",
                commander_profile="cautious_infantry",
                doctrine_template="russian_deep_operations",
            ),
        ],
        calibration_overrides=CalibrationSchema(
            enable_c2_friction=enable_c2_friction,
            c2_min_effectiveness=c2_min_effectiveness,
            enable_command_hierarchy=enable_command_hierarchy,
            planning_available_time_s=60.0,
            order_propagation_delay_sigma=0.0,
            order_misinterpretation_base=0.0,
        ),
        communications=communications,
    )


def _prepare(config: CampaignScenarioConfig) -> PreparedScenario:
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        variants=(AnalysisVariant(variant_id=VARIANT_ID),),
    )


def _build_session(
    config: CampaignScenarioConfig,
    *,
    seed: int = 123_001,
    max_ticks: int = 80,
    disarm_units: bool = True,
    echelon_level: EchelonLevel = EchelonLevel.INDIVIDUAL,
    fast_ooda_s: float | None = 5.0,
) -> RuntimeSession:
    prepared = _prepare(config)
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=max_ticks,
        strict_mode=True,
        record_events=True,
    )
    assert session.recorder is not None
    session.recorder.start()

    if disarm_units:
        for attachments in session.context.unit_weapons.values():
            for attachment in attachments:
                for ammo_id in attachment.weapon.ammo_state.rounds_by_type:
                    attachment.weapon.ammo_state.rounds_by_type[ammo_id] = 0

    if fast_ooda_s is not None and session.context.ooda_engine is not None:
        ooda_state = session.context.ooda_engine.get_state()
        for cmd in ooda_state["commanders"].values():
            cmd["echelon_level"] = int(echelon_level)
            cmd["phase"] = int(OODAPhase.OBSERVE)
            cmd["phase_timer"] = float(fast_ooda_s)
            cmd["phase_duration"] = float(fast_ooda_s)
        session.context.ooda_engine.set_state(ooda_state)
    return session


def _step_with_fast_ooda(session: RuntimeSession, ticks: int, *, fast_s: float = 5.0) -> None:
    """Advance production engine while keeping OODA phase durations short for focused testing."""
    for _ in range(ticks):
        if session.step():
            break
        ooda = session.context.ooda_engine
        if ooda is not None:
            ooda_state = ooda.get_state()
            changed = False
            for cmd in ooda_state["commanders"].values():
                if cmd["phase_timer"] > fast_s:
                    cmd["phase_timer"] = fast_s
                    cmd["phase_duration"] = fast_s
                    changed = True
            if changed:
                ooda.set_state(ooda_state)


def _events(session: RuntimeSession, event_type: str | None = None) -> list[Any]:
    assert session.recorder is not None
    if event_type is None:
        return list(session.recorder.events)
    return [ev for ev in session.recorder.events if ev.event_type == event_type]


def _relay_topology(
    *,
    enabled: bool = True,
    equipment_id: str = "sincgars_vhf",
    include_links: bool = True,
    jamming_zones: list[CommJammingZoneConfig] | None = None,
    hq_emcon: str = "RADIATE",
    sub_emcon: str = "RADIATE",
    bidirectional: bool = True,
    extra_equip: list[str] | None = None,
    use_net: bool = False,
) -> CommunicationsScenarioConfig:
    hq_eq = [equipment_id, *(extra_equip or [])]
    relay_eq = [equipment_id]
    sub_eq = [equipment_id, *(extra_equip or [])]
    assignments = [
        CommUnitAssignmentConfig(
            unit_id="blue_m1a2_0000",
            side="blue",
            role="hq",
            equipment_ids=hq_eq,
            emcon_state=hq_emcon,  # type: ignore[arg-type]
        ),
        CommUnitAssignmentConfig(
            unit_id="blue_m1a2_0001",
            side="blue",
            role="relay",
            hq_id="blue_m1a2_0000",
            equipment_ids=relay_eq,
        ),
        CommUnitAssignmentConfig(
            unit_id="blue_m1a2_0002",
            side="blue",
            role="subordinate",
            hq_id="blue_m1a2_0000",
            equipment_ids=sub_eq,
            emcon_state=sub_emcon,  # type: ignore[arg-type]
        ),
    ]
    links: list[CommLinkConfig] = []
    nets: list[CommNetConfig] = []
    if include_links:
        if use_net:
            nets = [
                CommNetConfig(
                    net_id="blue_cmd_net",
                    side="blue",
                    net_type="command",
                    equipment_id=equipment_id,
                    hq_unit_id="blue_m1a2_0000",
                    member_unit_ids=["blue_m1a2_0001", "blue_m1a2_0002"],
                    bidirectional=bidirectional,
                ),
            ]
        else:
            links = [
                CommLinkConfig(
                    link_id="blue_hq_to_relay",
                    side="blue",
                    from_unit_id="blue_m1a2_0000",
                    to_unit_id="blue_m1a2_0001",
                    equipment_id=equipment_id,
                    bidirectional=bidirectional,
                ),
                CommLinkConfig(
                    link_id="blue_relay_to_sub",
                    side="blue",
                    from_unit_id="blue_m1a2_0001",
                    to_unit_id="blue_m1a2_0002",
                    equipment_id=equipment_id,
                    bidirectional=bidirectional,
                ),
            ]
            if extra_equip:
                links.append(
                    CommLinkConfig(
                        link_id="blue_hq_to_sub_alt",
                        side="blue",
                        from_unit_id="blue_m1a2_0000",
                        to_unit_id="blue_m1a2_0002",
                        equipment_id=extra_equip[0],
                        bidirectional=bidirectional,
                    ),
                )
    return CommunicationsScenarioConfig(
        enabled=enabled,
        enable_multi_hop=True,
        max_relay_hops=4,
        enable_network_degradation=False,
        env_factor=1.0,
        require_acknowledgement=True,
        allow_interception=True,
        unit_assignments=assignments,
        links=links,
        nets=nets,
        jamming_zones=jamming_zones or [],
    )


class TestProductionEnabledDisabledAndConnectedControls:
    """Prove enabled vs disabled and connected vs disconnected production controls."""

    def test_enabled_vs_disabled_comms_topology_control(self) -> None:
        # Exact same scenario with communications.enabled=True vs False
        cfg_enabled = _make_modern_config(
            communications=_relay_topology(enabled=True, use_net=True),
            enable_command_hierarchy=True,
        )
        cfg_disabled = _make_modern_config(
            communications=_relay_topology(enabled=False, use_net=True),
            enable_command_hierarchy=True,
        )

        s_on = _build_session(cfg_enabled, seed=12310)
        s_off = _build_session(cfg_disabled, seed=12310)

        assert s_on.context.comms_engine.topology_enabled is True
        assert s_off.context.comms_engine.topology_enabled is False
        assert s_off.context.comms_engine.link_ids() == ()
        assert len(s_on.context.comms_engine.link_ids()) == 2

        _step_with_fast_ooda(s_on, 16)
        _step_with_fast_ooda(s_off, 16)

        # Enabled control routes REAL HQ->subordinate orders (never self-to-self!)
        on_issued = _events(s_on, "OrderIssuedEvent")
        off_issued = _events(s_off, "OrderIssuedEvent")
        assert len(on_issued) > 0
        assert len(off_issued) == 0

        for ev in on_issued:
            assert ev.data["issuer_id"] == "blue_m1a2_0000"
            assert ev.data["recipient_id"] != ev.data["issuer_id"]

        on_acked = _events(s_on, "OrderAcknowledgedEvent")
        assert len(on_acked) > 0
        assert len(s_on.context.order_propagation.order_records()) > 0
        assert len(s_off.context.order_propagation.order_records()) == 0

        # Disabled control never degraded C2 effectiveness
        off_bm = s_off.engine.battle_manager
        on_bm = s_on.engine.battle_manager
        assert off_bm._cached_assessments["blue_m1a2_0002"].c2_effectiveness == pytest.approx(1.0)
        assert on_bm._cached_assessments["blue_m1a2_0002"].c2_effectiveness == pytest.approx(0.92, abs=0.05)

    def test_connected_vs_disconnected_and_out_of_range_outcome_differences(self) -> None:
        # 1. Connected 2-hop VHF relay across 11 km (HQ at 1km -> relay at 6.5km -> sub at 12km)
        relay_positions = (
            (1_000.0, 5_000.0),
            (6_500.0, 5_000.0),
            (12_000.0, 5_000.0),
        )
        red_near_sub = ((12_800.0, 5_000.0), (13_000.0, 5_200.0))

        cfg_connected = _make_modern_config(
            communications=_relay_topology(enabled=True, include_links=True),
            blue_positions=relay_positions,
            red_positions=red_near_sub,
        )
        cfg_disconnected = _make_modern_config(
            communications=_relay_topology(enabled=True, include_links=False),
            blue_positions=relay_positions,
            red_positions=red_near_sub,
        )
        # Out of range: relay is 10 km from HQ (> 8 km SINCGARS max range)
        cfg_out_of_range = _make_modern_config(
            communications=_relay_topology(enabled=True, include_links=True),
            blue_positions=(
                (1_000.0, 5_000.0),
                (11_000.0, 5_000.0),
                (12_000.0, 5_000.0),
            ),
            red_positions=red_near_sub,
        )

        s_conn = _build_session(cfg_connected, seed=12320)
        s_disc = _build_session(cfg_disconnected, seed=12320)
        s_oor = _build_session(cfg_out_of_range, seed=12320)

        _step_with_fast_ooda(s_conn, 16)
        _step_with_fast_ooda(s_disc, 16)
        _step_with_fast_ooda(s_oor, 16)

        # Connected subordinate receives 2-hop relayed orders and makes tactical decisions
        conn_decisions = [e for e in _events(s_conn, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]
        disc_decisions = [e for e in _events(s_disc, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]
        oor_decisions = [e for e in _events(s_oor, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]

        assert len(conn_decisions) > 0
        assert len(disc_decisions) == 0
        assert len(oor_decisions) == 0

        # Multi-hop relay proof: route traversed HQ -> relay -> sub
        conn_multihop = [
            e
            for e in _events(s_conn, "MultiHopMessageEvent")
            if e.data["from_unit_id"] == "blue_m1a2_0000" and e.data["to_unit_id"] == "blue_m1a2_0002"
        ]
        assert len(conn_multihop) > 0
        assert all(e.data["hop_count"] == 2 and e.data["success"] is True for e in conn_multihop)

        # Disconnected & out-of-range publish explicit CommsLostEvent + OrderFailedEvent and 0.0 c2_effectiveness
        assert s_conn.engine.battle_manager._cached_assessments["blue_m1a2_0002"].c2_effectiveness > 0.7
        assert s_disc.engine.battle_manager._cached_assessments["blue_m1a2_0002"].c2_effectiveness == 0.0
        assert s_oor.engine.battle_manager._cached_assessments["blue_m1a2_0002"].c2_effectiveness == 0.0

        disc_failed = [e for e in _events(s_disc, "OrderFailedEvent") if e.data["recipient_id"] == "blue_m1a2_0002"]
        oor_failed = [e for e in _events(s_oor, "OrderFailedEvent") if e.data["recipient_id"] == "blue_m1a2_0002"]
        assert len(disc_failed) > 0
        assert len(oor_failed) > 0
        assert any(e.data["cause"] == "no_route" for e in disc_failed)


class TestDestroyedLinksNodesDegradationAndEmcon:
    """Prove destroyed-link, destroyed-relay, destroyed-HQ, jamming, EMCON, and interception controls."""

    def test_destroyed_link_relay_and_hq_controls_alter_outcomes(self) -> None:
        positions = (
            (1_000.0, 5_000.0),
            (6_500.0, 5_000.0),
            (12_000.0, 5_000.0),
        )
        red_pos = ((12_800.0, 5_000.0), (13_000.0, 5_200.0))
        cfg = _make_modern_config(
            communications=_relay_topology(enabled=True, include_links=True),
            blue_positions=positions,
            red_positions=red_pos,
        )

        # Case A: Destroy link blue_relay_to_sub mid-run
        s_link = _build_session(cfg, seed=12330)
        s_link.context.comms_engine.destroy_link("blue_relay_to_sub", timestamp=s_link.context.clock.current_time)
        _step_with_fast_ooda(s_link, 14)
        assert any(e.data["cause"] == "link_destroyed" for e in _events(s_link, "CommsLostEvent"))
        assert not [e for e in _events(s_link, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]
        assert any(e.data["recipient_id"] == "blue_m1a2_0002" for e in _events(s_link, "OrderFailedEvent"))

        # Case B: Destroy relay unit (UnitStatus.DESTROYED) -> SimulationEngine syncs topology
        s_relay = _build_session(cfg, seed=12330)
        relay_unit = next(u for u in s_relay.context.units_by_side["blue"] if u.entity_id == "blue_m1a2_0001")
        relay_unit.status = UnitStatus.DESTROYED
        _step_with_fast_ooda(s_relay, 14)
        assert s_relay.context.comms_engine.is_unit_operational("blue_m1a2_0001") is False
        assert any(e.data["cause"] == "node_destroyed" for e in _events(s_relay, "CommsLostEvent"))
        assert not [e for e in _events(s_relay, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]

        # Case C: Destroy HQ unit -> subordinate orders fail immediately with cause="hq_destroyed"
        s_hq = _build_session(cfg, seed=12330)
        hq_unit = next(u for u in s_hq.context.units_by_side["blue"] if u.entity_id == "blue_m1a2_0000")
        hq_unit.status = UnitStatus.DESTROYED
        _step_with_fast_ooda(s_hq, 14)
        hq_failed = [e for e in _events(s_hq, "OrderFailedEvent") if e.data["recipient_id"] == "blue_m1a2_0002"]
        assert len(hq_failed) > 0
        assert all(e.data["cause"] == "hq_destroyed" for e in hq_failed)
        assert not [e for e in _events(s_hq, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]

    def test_jamming_emcon_and_interception_controls(self) -> None:
        # Jammed vs unjammed HF over subordinate position
        jam_zone = CommJammingZoneConfig(
            zone_id="jam_hf_sub",
            center=[6_000.0, 5_000.0],
            radius_m=1_500.0,
            band="RADIO_HF",
            strength=1.0,  # jam_resistance=0.4 -> jam_factor=0.4 -> reliability drops sharply
        )
        cfg_clear = _make_modern_config(
            communications=_relay_topology(enabled=True, equipment_id="harris_hf", use_net=True),
        )
        cfg_jammed = _make_modern_config(
            communications=_relay_topology(
                enabled=True,
                equipment_id="harris_hf",
                use_net=True,
                jamming_zones=[jam_zone],
            ),
        )
        s_clear = _build_session(cfg_clear, seed=12340)
        s_jammed = _build_session(cfg_jammed, seed=12340)
        _step_with_fast_ooda(s_clear, 24)
        _step_with_fast_ooda(s_jammed, 24)

        clear_eff = s_clear.engine.battle_manager._cached_assessments["blue_m1a2_0002"].c2_effectiveness
        jam_eff = s_jammed.engine.battle_manager._cached_assessments["blue_m1a2_0002"].c2_effectiveness
        assert jam_eff < clear_eff
        assert len(_events(s_clear, "CommsInterceptedEvent")) > 0
        assert any(e.data["cause"] == "jammed" for e in _events(s_jammed, "CommsLostEvent"))

        # EMCON SILENT on HQ blocks VHF, while alternate field_wire still succeeds!
        cfg_silent_rf = _make_modern_config(
            communications=_relay_topology(enabled=True, equipment_id="sincgars_vhf", hq_emcon="SILENT"),
        )
        cfg_silent_wire = _make_modern_config(
            communications=_relay_topology(
                enabled=True,
                equipment_id="sincgars_vhf",
                hq_emcon="SILENT",
                extra_equip=["field_wire"],
            ),
        )
        s_rf = _build_session(cfg_silent_rf, seed=12341)
        s_wire = _build_session(cfg_silent_wire, seed=12341)
        _step_with_fast_ooda(s_rf, 14)
        _step_with_fast_ooda(s_wire, 14)
        assert not [e for e in _events(s_rf, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]
        assert len([e for e in _events(s_wire, "DecisionMadeEvent") if e.data["unit_id"] == "blue_m1a2_0002"]) > 0

        # EMCON SILENT on subordinate receives forward order but fails return ACK
        cfg_sub_silent = _make_modern_config(
            communications=_relay_topology(enabled=True, equipment_id="sincgars_vhf", use_net=True, sub_emcon="SILENT"),
        )
        s_sub_silent = _build_session(cfg_sub_silent, seed=12342)
        _step_with_fast_ooda(s_sub_silent, 16)
        sub_orders = [
            rec
            for rec in s_sub_silent.context.order_propagation.order_records()
            if rec.recipient_id == "blue_m1a2_0002"
        ]
        assert len(sub_orders) > 0
        assert all(rec.acknowledged is False and rec.degraded is True for rec in sub_orders)
        assert any(e.data["cause"] == "ack_emcon_silent" for e in _events(s_sub_silent, "CommsLostEvent"))


class TestEraGatesLoaderPreflightAndEraLinks:
    """Prove era-forbidden data_links/space/ew rejection, loader preflight, and era courier/visual links."""

    def _ww2_base_config(self, comms: CommunicationsScenarioConfig) -> CampaignScenarioConfig:
        return CampaignScenarioConfig(
            name="WW2 Era Gate Test",
            date="1944-06-06T06:00:00Z",
            duration_hours=1.0,
            era="ww2",
            tick_duration_seconds=5.0,
            terrain=TerrainConfig(width_m=10_000.0, height_m=10_000.0, terrain_type="flat_desert"),
            sides=[
                SideConfig(
                    side="blue",
                    units=[
                        InitialUnitConfig(unit_type="sherman_m4a3", count=1, position=[1_000.0, 5_000.0]),
                        InitialUnitConfig(unit_type="sherman_m4a3", count=1, position=[3_000.0, 5_000.0]),
                    ],
                    commander_profile="aggressive_patton",
                ),
                SideConfig(
                    side="red",
                    units=[InitialUnitConfig(unit_type="panzer_iv_h", count=1, position=[3_600.0, 5_000.0])],
                    commander_profile="operational_zhukov",
                ),
            ],
            communications=comms,
        )

    @pytest.mark.parametrize("forbidden_eq", ["link16", "link11", "fbcb2_data"])
    def test_ww2_rejects_era_forbidden_data_links(self, forbidden_eq: str) -> None:
        comms = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_sherman_m4a3_0000", side="blue", role="hq", equipment_ids=[forbidden_eq]),
                CommUnitAssignmentConfig(unit_id="blue_sherman_m4a3_0001", side="blue", role="subordinate", hq_id="blue_sherman_m4a3_0000", equipment_ids=[forbidden_eq]),
            ],
            links=[
                CommLinkConfig(link_id="dl", side="blue", from_unit_id="blue_sherman_m4a3_0000", to_unit_id="blue_sherman_m4a3_0001", equipment_id=forbidden_eq),
            ],
        )
        cfg = self._ww2_base_config(comms)
        with pytest.raises(ScenarioReferenceError, match="forbids 'data_links'"):
            _prepare(cfg).build(VARIANT_ID, seed=1, max_ticks=20)

    def test_ww2_rejects_satcom_and_ew_jamming_but_accepts_ww2_radio(self) -> None:
        sat_comms = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_sherman_m4a3_0000", side="blue", role="hq", equipment_ids=["satcom_uhf"]),
            ],
        )
        with pytest.raises(ScenarioReferenceError, match="forbids 'space'"):
            _prepare(self._ww2_base_config(sat_comms)).build(VARIANT_ID, seed=1, max_ticks=20)

        jam_comms = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_sherman_m4a3_0000", side="blue", role="hq", equipment_ids=["radio_scr300_ww2"]),
            ],
            jamming_zones=[
                CommJammingZoneConfig(zone_id="j_ww2", center=[2_000.0, 5_000.0], radius_m=500.0, band="RADIO_VHF", strength=0.5),
            ],
        )
        with pytest.raises(ScenarioReferenceError, match="disables 'ew'"):
            _prepare(self._ww2_base_config(jam_comms)).build(VARIANT_ID, seed=1, max_ticks=20)

        valid_ww2 = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_sherman_m4a3_0000", side="blue", role="hq", equipment_ids=["radio_scr300_ww2"]),
                CommUnitAssignmentConfig(unit_id="blue_sherman_m4a3_0001", side="blue", role="subordinate", hq_id="blue_sherman_m4a3_0000", equipment_ids=["radio_scr300_ww2"]),
            ],
            links=[
                CommLinkConfig(link_id="scr300_link", side="blue", from_unit_id="blue_sherman_m4a3_0000", to_unit_id="blue_sherman_m4a3_0001", equipment_id="radio_scr300_ww2"),
            ],
        )
        session = _prepare(self._ww2_base_config(valid_ww2)).build(VARIANT_ID, seed=1, max_ticks=20)
        assert session.context.comms_engine.topology_enabled is True
        assert session.context.comms_engine.link_ids() == ("scr300_link",)

    def test_loader_rejects_unknown_equipment_wrong_owner_and_impossible_hardware_bounds(self) -> None:
        # Unknown equipment
        bad_eq = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_m1a2_0000", side="blue", role="hq", equipment_ids=["nonexistent_radio"]),
            ],
        )
        with pytest.raises(ScenarioReferenceError, match="unknown comms equipment"):
            _prepare(_make_modern_config(communications=bad_eq)).build(VARIANT_ID, seed=1, max_ticks=20)

        # Wrong owner side (assign red unit to blue)
        wrong_owner = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="red_t72m_0000", side="blue", role="hq", equipment_ids=["sincgars_vhf"]),
            ],
        )
        with pytest.raises(ScenarioReferenceError, match="belongs to side 'red'"):
            _prepare(_make_modern_config(communications=wrong_owner)).build(VARIANT_ID, seed=1, max_ticks=20)

        # Impossible max_range_m > catalog hardware 8000 m
        impossible_range = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_m1a2_0000", side="blue", role="hq", equipment_ids=["sincgars_vhf"]),
                CommUnitAssignmentConfig(unit_id="blue_m1a2_0001", side="blue", role="subordinate", hq_id="blue_m1a2_0000", equipment_ids=["sincgars_vhf"]),
            ],
            links=[
                CommLinkConfig(
                    link_id="impossible",
                    side="blue",
                    from_unit_id="blue_m1a2_0000",
                    to_unit_id="blue_m1a2_0001",
                    equipment_id="sincgars_vhf",
                    max_range_m=50_000.0,
                ),
            ],
        )
        with pytest.raises(ScenarioReferenceError, match="exceeds equipment .* physical max_range_m"):
            _prepare(_make_modern_config(communications=impossible_range)).build(VARIANT_ID, seed=1, max_ticks=20)

        # Impossible reliability > catalog hardware base_reliability
        impossible_rel = CommunicationsScenarioConfig(
            enabled=True,
            unit_assignments=[
                CommUnitAssignmentConfig(unit_id="blue_m1a2_0000", side="blue", role="hq", equipment_ids=["sincgars_vhf"]),
                CommUnitAssignmentConfig(unit_id="blue_m1a2_0001", side="blue", role="subordinate", hq_id="blue_m1a2_0000", equipment_ids=["sincgars_vhf"]),
            ],
            links=[
                CommLinkConfig(
                    link_id="impossible_rel",
                    side="blue",
                    from_unit_id="blue_m1a2_0000",
                    to_unit_id="blue_m1a2_0001",
                    equipment_id="sincgars_vhf",
                    reliability=0.99,
                ),
            ],
        )
        with pytest.raises(ScenarioReferenceError, match="exceeds equipment .* base_reliability"):
            _prepare(_make_modern_config(communications=impossible_rel)).build(VARIANT_ID, seed=1, max_ticks=20)

    def test_napoleonic_courier_and_ancient_visual_signal_production_wiring(self) -> None:
        nap_cfg = CampaignScenarioConfig(
            name="Napoleonic Courier Topology",
            date="1815-06-18T11:00:00Z",
            duration_hours=1.0,
            era="napoleonic",
            tick_duration_seconds=5.0,
            terrain=TerrainConfig(width_m=10_000.0, height_m=10_000.0, terrain_type="flat_desert"),
            sides=[
                SideConfig(
                    side="blue",
                    units=[
                        InitialUnitConfig(unit_type="french_line_infantry", count=1, position=[1_000.0, 5_000.0]),
                        InitialUnitConfig(unit_type="french_line_infantry", count=1, position=[2_000.0, 5_000.0]),
                    ],
                ),
                SideConfig(
                    side="red",
                    units=[InitialUnitConfig(unit_type="british_line_infantry", count=1, position=[2_500.0, 5_000.0])],
                ),
            ],
            communications=CommunicationsScenarioConfig(
                enabled=True,
                unit_assignments=[
                    CommUnitAssignmentConfig(
                        unit_id="blue_french_line_infantry_0000",
                        side="blue",
                        role="hq",
                        equipment_ids=["mounted_courier"],
                        courier_type="MOUNTED_ADC",
                    ),
                    CommUnitAssignmentConfig(
                        unit_id="blue_french_line_infantry_0001",
                        side="blue",
                        role="subordinate",
                        hq_id="blue_french_line_infantry_0000",
                        equipment_ids=["mounted_courier"],
                        courier_type="MOUNTED_ADC",
                    ),
                ],
                links=[
                    CommLinkConfig(
                        link_id="adc_link",
                        side="blue",
                        from_unit_id="blue_french_line_infantry_0000",
                        to_unit_id="blue_french_line_infantry_0001",
                        equipment_id="mounted_courier",
                    ),
                ],
            ),
        )
        s_nap = _prepare(nap_cfg).build(VARIANT_ID, seed=12350, max_ticks=20)
        assert s_nap.context.courier_engine is not None
        pos_nap = {u.entity_id: u.position for u in s_nap.context.units_by_side["blue"]}
        res_nap = s_nap.context.comms_engine.send_topology_message(
            "blue_french_line_infantry_0000",
            "blue_french_line_infantry_0001",
            pos_nap,
            timestamp=s_nap.context.clock.current_time,
            message_id="nap_1",
        )
        assert res_nap.success is True
        assert res_nap.latency_s == pytest.approx(200.0)
        assert s_nap.context.courier_engine.available_couriers("blue_french_line_infantry_0000") == 3

        anc_cfg = CampaignScenarioConfig(
            name="Ancient Banner Topology",
            date="0001-06-15T12:00:00Z",
            duration_hours=1.0,
            era="ancient_medieval",
            tick_duration_seconds=5.0,
            terrain=TerrainConfig(width_m=10_000.0, height_m=10_000.0, terrain_type="flat_desert"),
            sides=[
                SideConfig(
                    side="blue",
                    units=[
                        InitialUnitConfig(unit_type="roman_legionary_cohort", count=1, position=[1_000.0, 5_000.0]),
                        InitialUnitConfig(unit_type="roman_legionary_cohort", count=1, position=[1_500.0, 5_000.0]),
                    ],
                ),
                SideConfig(
                    side="red",
                    units=[InitialUnitConfig(unit_type="carthaginian_infantry", count=1, position=[1_900.0, 5_000.0])],
                ),
            ],
            communications=CommunicationsScenarioConfig(
                enabled=True,
                unit_assignments=[
                    CommUnitAssignmentConfig(
                        unit_id="blue_roman_legionary_cohort_0000",
                        side="blue",
                        role="hq",
                        equipment_ids=["banner_signal"],
                        signal_type="BANNER",
                    ),
                    CommUnitAssignmentConfig(
                        unit_id="blue_roman_legionary_cohort_0001",
                        side="blue",
                        role="subordinate",
                        hq_id="blue_roman_legionary_cohort_0000",
                        equipment_ids=["banner_signal"],
                        signal_type="BANNER",
                    ),
                ],
                links=[
                    CommLinkConfig(
                        link_id="banner_link",
                        side="blue",
                        from_unit_id="blue_roman_legionary_cohort_0000",
                        to_unit_id="blue_roman_legionary_cohort_0001",
                        equipment_id="banner_signal",
                    ),
                ],
            ),
        )
        s_anc = _prepare(anc_cfg).build(VARIANT_ID, seed=12351, max_ticks=20)
        assert s_anc.context.visual_signals_engine is not None
        pos_anc = {u.entity_id: u.position for u in s_anc.context.units_by_side["blue"]}
        res_anc = s_anc.context.comms_engine.send_topology_message(
            "blue_roman_legionary_cohort_0000",
            "blue_roman_legionary_cohort_0001",
            pos_anc,
            timestamp=s_anc.context.clock.current_time,
            message_id="anc_1",
        )
        assert res_anc.success is True
        assert res_anc.latency_s == pytest.approx(0.0)

        # Napoleonic allow_interception=False guarantees zero courier interception over long link
        nap_no_int_cfg = nap_cfg.model_copy(
            update={
                "sides": [
                    SideConfig(
                        side="blue",
                        units=[
                            InitialUnitConfig(unit_type="french_line_infantry", count=1, position=[1_000.0, 5_000.0]),
                            InitialUnitConfig(unit_type="french_line_infantry", count=1, position=[9_000.0, 5_000.0]),
                        ],
                    ),
                    SideConfig(
                        side="red",
                        units=[InitialUnitConfig(unit_type="british_line_infantry", count=1, position=[9_500.0, 5_000.0])],
                    ),
                ],
                "communications": nap_cfg.communications.model_copy(update={"allow_interception": False}),
            },
        )
        s_nap_off = _build_session(nap_no_int_cfg, seed=12352, max_ticks=20)
        pos_nap_off = {u.entity_id: u.position for u in s_nap_off.context.units_by_side["blue"]}
        for idx in range(4):
            r_off = s_nap_off.context.comms_engine.send_topology_message(
                "blue_french_line_infantry_0000",
                "blue_french_line_infantry_0001",
                pos_nap_off,
                timestamp=s_nap_off.context.clock.current_time,
                message_id=f"nap_noint_{idx}",
            )
            assert r_off.success is True
            assert r_off.intercepted is False
        assert _events(s_nap_off, "CommsInterceptedEvent") == []

        # Era-mismatched courier_type in WW1 and signal_type in Napoleonic fail closed at preflight
        ww1_bad_courier = CampaignScenarioConfig(
            name="WW1 Mismatched Courier Type",
            date="1916-07-01T07:30:00Z",
            duration_hours=1.0,
            era="ww1",
            tick_duration_seconds=5.0,
            terrain=TerrainConfig(width_m=10_000.0, height_m=10_000.0, terrain_type="flat_desert"),
            sides=[
                SideConfig(
                    side="blue",
                    units=[
                        InitialUnitConfig(unit_type="british_infantry_platoon", count=1, position=[1_000.0, 5_000.0]),
                        InitialUnitConfig(unit_type="british_infantry_platoon", count=1, position=[2_000.0, 5_000.0]),
                    ],
                ),
                SideConfig(
                    side="red",
                    units=[InitialUnitConfig(unit_type="german_sturmtruppen", count=1, position=[3_000.0, 5_000.0])],
                ),
            ],
            communications=CommunicationsScenarioConfig(
                enabled=True,
                unit_assignments=[
                    CommUnitAssignmentConfig(
                        unit_id="blue_british_infantry_platoon_0000",
                        side="blue",
                        role="hq",
                        equipment_ids=["runner_messenger_ww1"],
                        courier_type="MOUNTED_ADC",
                    ),
                    CommUnitAssignmentConfig(
                        unit_id="blue_british_infantry_platoon_0001",
                        side="blue",
                        role="subordinate",
                        hq_id="blue_british_infantry_platoon_0000",
                        equipment_ids=["runner_messenger_ww1"],
                    ),
                ],
                links=[
                    CommLinkConfig(
                        link_id="ww1_runner",
                        side="blue",
                        from_unit_id="blue_british_infantry_platoon_0000",
                        to_unit_id="blue_british_infantry_platoon_0001",
                        equipment_id="runner_messenger_ww1",
                    ),
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="CourierEngine is only instantiated for era 'napoleonic'"):
            _prepare(ww1_bad_courier).build(VARIANT_ID, seed=12353, max_ticks=20)

        nap_bad_signal = nap_cfg.model_copy(
            update={
                "communications": CommunicationsScenarioConfig(
                    enabled=True,
                    unit_assignments=[
                        CommUnitAssignmentConfig(
                            unit_id="blue_french_line_infantry_0000",
                            side="blue",
                            role="hq",
                            equipment_ids=["mounted_courier"],
                            signal_type="BANNER",
                        ),
                        CommUnitAssignmentConfig(
                            unit_id="blue_french_line_infantry_0001",
                            side="blue",
                            role="subordinate",
                            hq_id="blue_french_line_infantry_0000",
                            equipment_ids=["mounted_courier"],
                        ),
                    ],
                ),
            },
        )
        with pytest.raises(ScenarioReferenceError, match="VisualSignalEngine is only instantiated for era 'ancient_medieval'"):
            _prepare(nap_bad_signal).build(VARIANT_ID, seed=12354, max_ticks=20)


class TestEventsApiExposureDeterminismAndStrictErrors:
    """Prove exact recorder/API exposure, same-seed C2 RNG determinism, and strict non-swallowing."""

    def test_recorder_api_schema_exposure_and_deterministic_c2_rng_replay(self) -> None:
        cfg = _make_modern_config(
            communications=_relay_topology(enabled=True, equipment_id="harris_hf", use_net=True),
        )

        def run_once() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
            session = _build_session(cfg, seed=12360)
            combat_rng_before = copy.deepcopy(session.context.rng_manager.get_stream(ModuleId.COMBAT).bit_generator.state)
            _step_with_fast_ooda(session, 16)
            combat_rng_after = copy.deepcopy(session.context.rng_manager.get_stream(ModuleId.COMBAT).bit_generator.state)
            assert combat_rng_before == combat_rng_after

            assert session.recorder is not None
            api_events = [EventItem.model_validate(serialize_to_dict(ev)).model_dump() for ev in session.recorder.events]
            return (
                copy.deepcopy(session.context.comms_engine.get_state()),
                copy.deepcopy(session.context.order_propagation.get_state()),
                copy.deepcopy(session.context.rng_manager.get_state()),
                api_events,
            )

        first = run_once()
        second = run_once()
        assert first == second

        event_types = {e["event_type"] for e in first[3]}
        assert {"OrderIssuedEvent", "OrderReceivedEvent", "OrderAcknowledgedEvent"}.issubset(event_types)

    def test_compute_c2_effectiveness_does_not_swallow_errors_without_degraded_handler(self) -> None:
        cfg = _make_modern_config(communications=_relay_topology(enabled=True))
        session = _build_session(cfg, seed=12361)

        def explode(*_args: Any, **_kwargs: Any) -> float:
            raise RuntimeError("injected comms failure")

        session.context.comms_engine.compute_c2_effectiveness = explode  # type: ignore[method-assign]
        ooda_rt = session.engine.battle_manager._build_ooda_runtime(session.context)

        with pytest.raises(RuntimeError, match="injected comms failure"):
            BattleManager._compute_c2_effectiveness(
                ooda_rt,
                "blue_m1a2_0002",
                "blue",
                failure_handler=None,
            )

    def test_battle_ooda_propagation_fails_closed_for_non_hq_without_hq_id(self) -> None:
        cfg = _make_modern_config(communications=_relay_topology(enabled=True))
        session = _build_session(cfg, seed=12362)
        # Simulate defensive runtime corruption: subordinate has hq_id cleared directly
        session.context.comms_engine._units["blue_m1a2_0002"].hq_id = None
        ooda_rt = session.engine.battle_manager._build_ooda_runtime(session.context)
        eff = BattleManager._compute_c2_effectiveness(ooda_rt, "blue_m1a2_0002", "blue")
        assert eff == 0.0
        res = session.engine.battle_manager._propagate_ooda_decision(
            session.context,
            unit_id="blue_m1a2_0002",
            timestamp=session.context.clock.current_time,
        )
        assert res is not None
        assert res.success is False
        assert res.failure_cause == "unassigned_hq"
