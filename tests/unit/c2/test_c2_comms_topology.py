"""Unit tests for Phase 123 / REM-036 C2 communications topology, routing, and atomic state."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from stochastic_warfare.c2.communications import (
    CommEquipmentDefinition,
    CommEquipmentLoader,
    CommLink,
    CommType,
    CommunicationsConfig,
    CommunicationsEngine,
    CommsInterceptedEvent,
    EmconState,
    _UnitCommsState,
)
from stochastic_warfare.c2.courier import CourierEngine
from stochastic_warfare.c2.events import (
    CommsLostEvent,
    CommsRestoredEvent,
    MultiHopMessageEvent,
    OrderIssuedEvent,
    OrderReceivedEvent,
)
from stochastic_warfare.c2.orders.propagation import (
    OrderAcknowledgedEvent,
    OrderFailedEvent,
    OrderPropagationEngine,
)
from stochastic_warfare.c2.orders.types import (
    MissionType,
    Order,
    OrderPriority,
    OrderStatus,
    OrderType,
)
from stochastic_warfare.c2.visual_signals import VisualSignalEngine
from stochastic_warfare.core.era import Era, get_era_config
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.organization.echelons import EchelonLevel
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    CommJammingZoneConfig,
    CommLinkConfig,
    CommNetConfig,
    CommunicationsScenarioConfig,
    CommUnitAssignmentConfig,
    SideConfig,
    TerrainConfig,
    parse_campaign_scenario_config,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
_TS = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _base_scenario_dict(communications: dict | None = None) -> dict:
    raw = {
        "name": "C2 Schema Unit Test",
        "date": "2024-06-15T12:00:00Z",
        "duration_hours": 1.0,
        "terrain": {"width_m": 20000.0, "height_m": 20000.0, "terrain_type": "flat_desert"},
        "sides": [
            {"side": "blue", "units": [{"unit_type": "m1a2_abrams", "count": 2}]},
            {"side": "red", "units": [{"unit_type": "t72m", "count": 2}]},
        ],
    }
    if communications is not None:
        raw["communications"] = communications
    return raw


class TestCommunicationsSchemaValidation:
    """Strict Pydantic v2 topology schema validation."""

    def test_valid_topology_parses_strictly(self) -> None:
        cfg = parse_campaign_scenario_config(
            _base_scenario_dict(
                {
                    "enabled": True,
                    "enable_multi_hop": True,
                    "max_relay_hops": 4,
                    "enable_network_degradation": True,
                    "env_factor": 0.95,
                    "require_acknowledgement": True,
                    "allow_interception": True,
                    "unit_assignments": [
                        {
                            "unit_id": "blue_m1a2_abrams_0000",
                            "side": "blue",
                            "role": "hq",
                            "equipment_ids": ["sincgars_vhf", "harris_hf"],
                            "emcon_state": "RADIATE",
                        },
                        {
                            "unit_id": "blue_m1a2_abrams_0001",
                            "side": "blue",
                            "role": "subordinate",
                            "hq_id": "blue_m1a2_abrams_0000",
                            "equipment_ids": ["sincgars_vhf"],
                            "emcon_state": "MINIMIZE",
                        },
                    ],
                    "links": [
                        {
                            "link_id": "lnk_hq_sub",
                            "side": "blue",
                            "from_unit_id": "blue_m1a2_abrams_0000",
                            "to_unit_id": "blue_m1a2_abrams_0001",
                            "equipment_id": "sincgars_vhf",
                            "bidirectional": True,
                            "operational": True,
                            "max_range_m": 7500.0,
                            "latency_s": 0.8,
                            "reliability": 0.9,
                        },
                    ],
                    "jamming_zones": [
                        {
                            "zone_id": "jam_vhf_1",
                            "center": [5000.0, 5000.0],
                            "radius_m": 2000.0,
                            "band": "RADIO_VHF",
                            "strength": 0.6,
                        },
                    ],
                },
            ),
        )
        assert cfg.communications.enabled is True
        assert len(cfg.communications.unit_assignments) == 2
        assert cfg.communications.links[0].link_id == "lnk_hq_sub"
        assert cfg.communications.jamming_zones[0].band == "RADIO_VHF"

    def test_misspelled_root_comms_field_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["comms_config"] = {"enabled": True}
        with pytest.raises(ValueError, match="unknown scenario root|communications"):
            parse_campaign_scenario_config(raw)

    def test_extra_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CommunicationsScenarioConfig(enabled=False, bogus_flag=True)  # type: ignore[call-arg]

    def test_enabled_requires_assignments(self) -> None:
        with pytest.raises(ValidationError, match="at least one unit_assignment"):
            CommunicationsScenarioConfig(enabled=True, unit_assignments=[])

    def test_rejects_self_link_and_duplicate_links(self) -> None:
        with pytest.raises(ValidationError, match="cannot connect unit .* to itself"):
            CommLinkConfig(
                link_id="self",
                side="blue",
                from_unit_id="u1",
                to_unit_id="u1",
                equipment_id="sincgars_vhf",
            )

        a1 = CommUnitAssignmentConfig(unit_id="hq", side="blue", role="hq", equipment_ids=["sincgars_vhf"])
        a2 = CommUnitAssignmentConfig(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["sincgars_vhf"])
        l1 = CommLinkConfig(link_id="l1", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="sincgars_vhf", bidirectional=True)
        l2 = CommLinkConfig(link_id="l2", side="blue", from_unit_id="sub", to_unit_id="hq", equipment_id="sincgars_vhf", bidirectional=True)
        with pytest.raises(ValidationError, match="duplicate communications link"):
            CommunicationsScenarioConfig(enabled=True, unit_assignments=[a1, a2], links=[l1, l2])

    def test_rejects_cyclic_hq_chain_and_wrong_side_links(self) -> None:
        hq1 = CommUnitAssignmentConfig(unit_id="hq1", side="blue", role="hq", hq_id="hq2", equipment_ids=["sincgars_vhf"])
        hq2 = CommUnitAssignmentConfig(unit_id="hq2", side="blue", role="hq", hq_id="hq1", equipment_ids=["sincgars_vhf"])
        with pytest.raises(ValidationError, match="cycle"):
            CommunicationsScenarioConfig(enabled=True, unit_assignments=[hq1, hq2])

        blue_hq = CommUnitAssignmentConfig(unit_id="b_hq", side="blue", role="hq", equipment_ids=["sincgars_vhf"])
        red_hq = CommUnitAssignmentConfig(unit_id="r_hq", side="red", role="hq", equipment_ids=["sincgars_vhf"])
        red_sub = CommUnitAssignmentConfig(unit_id="r_sub", side="red", role="subordinate", hq_id="r_hq", equipment_ids=["sincgars_vhf"])
        cross = CommLinkConfig(link_id="cross", side="blue", from_unit_id="b_hq", to_unit_id="r_sub", equipment_id="sincgars_vhf")
        with pytest.raises(ValidationError, match="crosses sides"):
            CommunicationsScenarioConfig(enabled=True, unit_assignments=[blue_hq, red_hq, red_sub], links=[cross])

        # Non-HQ roles (subordinate/relay) must always declare a commanding hq_id
        with pytest.raises(ValidationError, match="must specify hq_id"):
            CommUnitAssignmentConfig(unit_id="orphan_sub", side="blue", role="subordinate", equipment_ids=["sincgars_vhf"])
        with pytest.raises(ValidationError, match="must specify hq_id"):
            CommUnitAssignmentConfig(unit_id="orphan_relay", side="blue", role="relay", equipment_ids=["sincgars_vhf"])

    def test_rejects_missing_endpoint_equipment_and_non_rf_jamming(self) -> None:
        hq = CommUnitAssignmentConfig(unit_id="hq", side="blue", role="hq", equipment_ids=["sincgars_vhf"])
        sub = CommUnitAssignmentConfig(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["harris_hf"])
        link = CommLinkConfig(link_id="bad_eq", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="sincgars_vhf")
        with pytest.raises(ValidationError, match="not assigned to to_unit_id"):
            CommunicationsScenarioConfig(enabled=True, unit_assignments=[hq, sub], links=[link])

        with pytest.raises(ValidationError, match="RF comm band"):
            CommJammingZoneConfig(zone_id="j1", center=[0.0, 0.0], radius_m=1000.0, band="WIRE", strength=0.5)  # type: ignore[arg-type]

    def test_rejects_unknown_side_and_net_collision(self) -> None:
        hq = CommUnitAssignmentConfig(unit_id="hq", side="green", role="hq", equipment_ids=["sincgars_vhf"])
        with pytest.raises(ValidationError, match="unknown side"):
            CampaignScenarioConfig(
                name="unknown side",
                date="2024-06-15T12:00:00Z",
                duration_hours=1.0,
                terrain=TerrainConfig(width_m=10000.0, height_m=10000.0),
                sides=[SideConfig(side="blue", units=[]), SideConfig(side="red", units=[])],
                communications=CommunicationsScenarioConfig(enabled=True, unit_assignments=[hq]),
            )

        b_hq = CommUnitAssignmentConfig(unit_id="hq", side="blue", role="hq", equipment_ids=["sincgars_vhf"])
        b_sub = CommUnitAssignmentConfig(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["sincgars_vhf"])
        link = CommLinkConfig(link_id="l1", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="sincgars_vhf")
        net = CommNetConfig(net_id="cmd", side="blue", net_type="command", equipment_id="sincgars_vhf", hq_unit_id="hq", member_unit_ids=["sub"])
        with pytest.raises(ValidationError, match="duplicates existing link"):
            CommunicationsScenarioConfig(enabled=True, unit_assignments=[b_hq, b_sub], links=[link], nets=[net])

    def test_rejects_nonfinite_and_bool_numbers(self) -> None:
        with pytest.raises(ValidationError):
            CommunicationsScenarioConfig(enabled=False, env_factor=float("nan"))
        with pytest.raises(ValidationError):
            CommunicationsScenarioConfig(enabled=False, max_relay_hops=True)  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="both courier_type and signal_type"):
            CommUnitAssignmentConfig(
                unit_id="u1",
                side="blue",
                role="hq",
                equipment_ids=["mounted_courier"],
                courier_type="MOUNTED_ADC",
                signal_type="BANNER",
            )


class TestCatalogAndEraLoading:
    """Strict catalog equipment validation across base and all historical eras."""

    @pytest.mark.parametrize(
        ("era", "expected_era_comm_ids"),
        [
            ("modern", {"sincgars_vhf", "harris_hf", "satcom_uhf", "link11", "link16", "fbcb2_data", "field_wire", "vlf_receiver"}),
            ("ww2", {"radio_scr300_ww2", "field_telephone_ww2"}),
            ("ww1", {"field_telephone_ww1", "runner_messenger_ww1"}),
            ("napoleonic", {"mounted_courier", "drum_bugle_signals"}),
            ("ancient_medieval", {"banner_signal", "battle_horn"}),
        ],
    )
    def test_load_for_era_loads_valid_definitions(self, era: str, expected_era_comm_ids: set[str]) -> None:
        loader = CommEquipmentLoader.load_for_era(DATA_DIR, era)
        available = set(loader.available_equipment())
        assert expected_era_comm_ids.issubset(available)

    def test_invalid_equipment_definition_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CommEquipmentDefinition(
                comm_id="bad",
                comm_type="LASER_MAGIC",
                display_name="Invalid",
                max_range_m=1000.0,
                bandwidth_bps=1000.0,
                base_latency_s=0.1,
                base_reliability=0.9,
                intercept_risk=0.1,
                jam_resistance=0.5,
                requires_los=True,
            )


class TestTopologyRoutingPhysicsAndAtomicPersistence:
    """Multi-hop routing, receiver jamming, interception, acknowledgement, era links, and atomic checkpoints."""

    def _build_relay_network(
        self,
        *,
        seed: int = 123,
        bidirectional: bool = True,
        allow_interception: bool = True,
        require_acknowledgement: bool = True,
        era: str = "modern",
    ) -> tuple[CommunicationsEngine, OrderPropagationEngine, EventBus]:
        bus = EventBus()
        rng = RNGManager(seed).get_stream(ModuleId.C2)
        loader = CommEquipmentLoader.load_for_era(DATA_DIR, era)
        comms = CommunicationsEngine(
            bus,
            rng,
            equipment_loader=loader,
            config=CommunicationsConfig(enable_multi_hop=True, max_relay_hops=4),
        )
        comms.configure_topology(
            units=[
                _UnitCommsState(unit_id="hq", side="blue", role="hq", equipment_ids=["sincgars_vhf", "field_wire"]),
                _UnitCommsState(unit_id="relay", side="blue", role="relay", hq_id="hq", equipment_ids=["sincgars_vhf"]),
                _UnitCommsState(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["sincgars_vhf", "field_wire"]),
            ],
            links=[
                CommLink(link_id="l_hq_relay", side="blue", from_unit_id="hq", to_unit_id="relay", equipment_id="sincgars_vhf", bidirectional=bidirectional),
                CommLink(link_id="l_relay_sub", side="blue", from_unit_id="relay", to_unit_id="sub", equipment_id="sincgars_vhf", bidirectional=bidirectional),
            ],
            enable_multi_hop=True,
            max_relay_hops=4,
            require_acknowledgement=require_acknowledgement,
            allow_interception=allow_interception,
        )
        prop = OrderPropagationEngine(comms, None, bus, rng)
        return comms, prop, bus

    def test_multi_hop_relay_delivery_ack_and_destroyed_relay_failure(self) -> None:
        comms, prop, bus = self._build_relay_network(seed=12301)
        positions = {
            "hq": Position(0.0, 0.0, 0.0),
            "relay": Position(5_500.0, 0.0, 0.0),
            "sub": Position(11_000.0, 0.0, 0.0),  # 11 km > SINCGARS 8 km direct range!
        }
        multi_events: list[MultiHopMessageEvent] = []
        issued: list[OrderIssuedEvent] = []
        received: list[OrderReceivedEvent] = []
        acked: list[OrderAcknowledgedEvent] = []
        failed: list[OrderFailedEvent] = []
        lost: list[CommsLostEvent] = []
        bus.subscribe(MultiHopMessageEvent, multi_events.append)
        bus.subscribe(OrderIssuedEvent, issued.append)
        bus.subscribe(OrderReceivedEvent, received.append)
        bus.subscribe(OrderAcknowledgedEvent, acked.append)
        bus.subscribe(OrderFailedEvent, failed.append)
        bus.subscribe(CommsLostEvent, lost.append)

        # Connected 2-hop relay works
        assert comms.compute_c2_effectiveness("sub", positions) > 0.8
        order = Order(
            order_id="ord_relay_1",
            issuer_id="hq",
            recipient_id="sub",
            timestamp=_TS,
            order_type=OrderType.FRAGO,
            echelon_level=int(EchelonLevel.SQUAD),
            priority=OrderPriority.FLASH,
            mission_type=int(MissionType.ATTACK),
        )
        res = prop.propagate_topology_order(order, unit_positions=positions, timestamp=_TS, elapsed_s=10.0)
        assert res.success is True
        assert res.route == ("hq", "relay", "sub")
        assert res.link_ids == ("l_hq_relay", "l_relay_sub")
        assert res.hop_count == 2
        assert res.acknowledged is True
        assert len(issued) == 1
        assert len(multi_events) >= 2  # forward + return ACK multi-hop

        # Order is IN_TRANSIT until due_time_s, then matures into RECEIVED + ACKNOWLEDGED
        rec = prop.get_order_record("ord_relay_1")
        assert rec is not None
        assert rec.status == OrderStatus.IN_TRANSIT
        assert len(received) == 0
        assert len(acked) == 0

        prop.advance_in_flight(elapsed_s=rec.due_time_s + 1.0, timestamp=_TS, active_unit_ids=("hq", "relay", "sub"))
        assert rec.status == OrderStatus.ACKNOWLEDGED
        assert len(received) == 1
        assert len(acked) == 1
        assert acked[0].order_id == "ord_relay_1"

        # Destroy relay -> immediate CommsLostEvent, c2_effectiveness drops to 0.0, next order fails
        comms.set_unit_operational("relay", False, timestamp=_TS, cause="node_destroyed")
        assert comms.compute_c2_effectiveness("sub", positions) == 0.0
        order2 = Order(
            order_id="ord_relay_2",
            issuer_id="hq",
            recipient_id="sub",
            timestamp=_TS,
            order_type=OrderType.FRAGO,
            echelon_level=int(EchelonLevel.SQUAD),
            priority=OrderPriority.FLASH,
            mission_type=int(MissionType.ATTACK),
        )
        res2 = prop.propagate_topology_order(order2, unit_positions=positions, timestamp=_TS, elapsed_s=50.0)
        assert res2.success is False
        assert res2.failure_cause in {"node_destroyed", "no_route"}
        assert len(failed) == 1
        assert failed[0].order_id == "ord_relay_2"

    def test_unidirectional_link_receives_without_ack_and_marks_degraded(self) -> None:
        comms, prop, bus = self._build_relay_network(seed=12302, bidirectional=False)
        positions = {
            "hq": Position(0.0, 0.0, 0.0),
            "relay": Position(4_000.0, 0.0, 0.0),
            "sub": Position(8_000.0, 0.0, 0.0),
        }
        lost: list[CommsLostEvent] = []
        bus.subscribe(CommsLostEvent, lost.append)

        order = Order(
            order_id="ord_unidir",
            issuer_id="hq",
            recipient_id="sub",
            timestamp=_TS,
            order_type=OrderType.WARNO,
            echelon_level=int(EchelonLevel.INDIVIDUAL),
            priority=OrderPriority.FLASH,
            mission_type=int(MissionType.DEFEND),
        )
        res = prop.propagate_topology_order(order, unit_positions=positions, timestamp=_TS, elapsed_s=5.0)
        assert res.success is True
        assert res.acknowledged is False
        assert res.degraded is True
        assert any(e.cause.startswith("ack_") for e in lost)

    def test_receiver_side_jamming_and_interception_events(self) -> None:
        bus = EventBus()
        rng = RNGManager(777).get_stream(ModuleId.C2)
        loader = CommEquipmentLoader.load_for_era(DATA_DIR, "modern")
        comms = CommunicationsEngine(bus, rng, equipment_loader=loader)
        comms.configure_topology(
            units=[
                _UnitCommsState(unit_id="hq", side="blue", role="hq", equipment_ids=["harris_hf", "field_wire"]),
                _UnitCommsState(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["harris_hf", "field_wire"]),
            ],
            links=[
                CommLink(link_id="l_hf", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="harris_hf"),
            ],
            allow_interception=True,
        )
        positions = {
            "hq": Position(0.0, 0.0, 0.0),
            "sub": Position(10_000.0, 0.0, 0.0),  # receiver 10 km away
        }
        clean_eff = comms.compute_c2_effectiveness("sub", positions)
        # Jam ONLY receiver position (HQ is outside jamming radius!)
        comms.apply_jamming(Position(10_000.0, 0.0, 0.0), 1_500.0, CommType.RADIO_HF, 1.0, zone_id="jam_rx")
        jammed_eff = comms.compute_c2_effectiveness("sub", positions)
        assert jammed_eff < clean_eff

        intercepts: list[CommsInterceptedEvent] = []
        bus.subscribe(CommsInterceptedEvent, intercepts.append)
        comms.clear_jamming()
        for idx in range(30):
            comms.send_topology_message("hq", "sub", positions, timestamp=_TS, message_id=f"m{idx}")
        assert len(intercepts) > 0
        assert all(e.link_id == "l_hf" and e.equipment_id == "harris_hf" for e in intercepts)

        # EMCON SILENT blocks RF emission and causes zero new interceptions
        before_count = len(intercepts)
        comms.set_emcon("hq", EmconState.SILENT, _TS)
        res = comms.send_topology_message("hq", "sub", positions, timestamp=_TS, message_id="silent")
        assert res.success is False
        assert res.failure_cause == "emcon_silent"
        assert len(intercepts) == before_count

    def test_link_restore_event_and_era_courier_and_visual_signals(self) -> None:
        # Napoleonic CourierEngine routing
        bus_nap = EventBus()
        rng_nap = RNGManager(55).get_stream(ModuleId.C2)
        courier = CourierEngine(rng=rng_nap)
        comms_nap = CommunicationsEngine(
            bus_nap,
            rng_nap,
            equipment_loader=CommEquipmentLoader.load_for_era(DATA_DIR, "napoleonic"),
            courier_engine=courier,
        )
        restored_events: list[CommsRestoredEvent] = []
        bus_nap.subscribe(CommsRestoredEvent, restored_events.append)
        comms_nap.configure_topology(
            units=[
                _UnitCommsState(unit_id="hq", side="blue", role="hq", equipment_ids=["mounted_courier"], courier_type="MOUNTED_ADC"),
                _UnitCommsState(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["mounted_courier"], courier_type="MOUNTED_ADC"),
            ],
            links=[
                CommLink(link_id="l_adc", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="mounted_courier"),
            ],
        )
        nap_pos = {"hq": Position(0.0, 0.0, 0.0), "sub": Position(2_000.0, 0.0, 0.0)}
        res_nap = comms_nap.send_topology_message("hq", "sub", nap_pos, timestamp=_TS, elapsed_s=0.0, message_id="adc1")
        assert res_nap.success is True
        assert res_nap.latency_s == pytest.approx(2_000.0 / 5.0)
        assert courier.available_couriers("hq") == 3
        comms_nap.destroy_link("l_adc", timestamp=_TS)
        comms_nap.set_link_operational("l_adc", True, timestamp=_TS)
        assert len(restored_events) == 1

        # Ancient VisualSignalEngine routing
        bus_anc = EventBus()
        rng_anc = RNGManager(56).get_stream(ModuleId.C2)
        visual = VisualSignalEngine(rng=rng_anc)
        comms_anc = CommunicationsEngine(
            bus_anc,
            rng_anc,
            equipment_loader=CommEquipmentLoader.load_for_era(DATA_DIR, "ancient_medieval"),
            visual_signals_engine=visual,
        )
        comms_anc.configure_topology(
            units=[
                _UnitCommsState(unit_id="hq", side="blue", role="hq", equipment_ids=["banner_signal"], signal_type="BANNER"),
                _UnitCommsState(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["banner_signal"], signal_type="BANNER"),
            ],
            links=[
                CommLink(link_id="l_ban", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="banner_signal"),
            ],
        )
        anc_in = {"hq": Position(0.0, 0.0, 0.0), "sub": Position(600.0, 0.0, 0.0)}
        anc_out = {"hq": Position(0.0, 0.0, 0.0), "sub": Position(1_500.0, 0.0, 0.0)}
        assert comms_anc.compute_c2_effectiveness("sub", anc_in) > 0.0
        assert comms_anc.compute_c2_effectiveness("sub", anc_out) == 0.0

    def test_typed_atomic_stage_commit_rejects_foreign_and_corrupt_plans_atomically(self) -> None:
        comms, prop, _bus = self._build_relay_network(seed=901)
        comms.add_network_load(CommType.RADIO_VHF, 0.42)
        positions = {
            "hq": Position(0.0, 0.0, 0.0),
            "relay": Position(4_000.0, 0.0, 0.0),
            "sub": Position(8_000.0, 0.0, 0.0),
        }
        order = Order(
            order_id="ord_atomic",
            issuer_id="hq",
            recipient_id="sub",
            timestamp=_TS,
            order_type=OrderType.FRAGO,
            echelon_level=int(EchelonLevel.SQUAD),
            priority=OrderPriority.PRIORITY,
            mission_type=int(MissionType.ATTACK),
        )
        prop.propagate_topology_order(order, unit_positions=positions, timestamp=_TS, elapsed_s=12.0)

        comms_snap = copy.deepcopy(comms.get_state())
        prop_snap = copy.deepcopy(prop.get_state())
        assert comms_snap["network_loads"] == {str(int(CommType.RADIO_VHF)): 0.42}
        assert "ord_atomic" in prop_snap["orders"]

        # Foreign plan rejection
        other_comms, other_prop, _ = self._build_relay_network(seed=902)
        foreign_comms_plan = other_comms.stage_state(comms_snap)
        with pytest.raises(ValueError, match="does not belong"):
            comms.commit_state(foreign_comms_plan)
        foreign_prop_plan = other_prop.stage_state(prop_snap)
        with pytest.raises(ValueError, match="does not belong"):
            prop.commit_state(foreign_prop_plan)

        # Era-forbidden data_links injection rejected atomically on comms_engine
        bad_era = copy.deepcopy(comms_snap)
        bad_era["units"]["hq"]["equipment_ids"] = ["link16"]
        bad_era["units"]["relay"]["equipment_ids"] = ["link16"]
        bad_era["links"]["l_hq_relay"]["equipment_id"] = "link16"
        with pytest.raises(ValueError, match="era-forbidden data_links"):
            comms.stage_state(bad_era, era_config=get_era_config(Era.WW2.value))
        assert comms.get_state() == comms_snap

        # Corrupt order_propagation (unknown link_id / future issued_time_s) rejected atomically
        bad_prop = copy.deepcopy(prop_snap)
        bad_prop["orders"]["ord_atomic"]["link_ids"] = ["ghost_link", "l_relay_sub"]
        with pytest.raises(ValueError, match="unknown link"):
            prop.stage_state(bad_prop, expected_link_ids=comms.link_ids())
        assert prop.get_state() == prop_snap

        bad_prop_time = copy.deepcopy(prop_snap)
        bad_prop_time["orders"]["ord_atomic"]["issued_time_s"] = 999.0
        bad_prop_time["orders"]["ord_atomic"]["due_time_s"] = 1050.0
        with pytest.raises(ValueError, match="exceeds checkpoint elapsed_s"):
            prop.stage_state(bad_prop_time, expected_elapsed_s=20.0)
        assert prop.get_state() == prop_snap

        # Non-HQ unit with hq_id=None rejected in stage_state()
        bad_orphan = copy.deepcopy(comms_snap)
        bad_orphan["units"]["sub"]["hq_id"] = None
        with pytest.raises(ValueError, match="must specify hq_id"):
            comms.stage_state(bad_orphan)
        assert comms.get_state() == comms_snap

        # Non-RF jamming band (WIRE / MESSENGER) rejected in stage_state()
        for non_rf in (CommType.WIRE, CommType.MESSENGER):
            bad_jam = copy.deepcopy(comms_snap)
            bad_jam["jamming_zones"].append({
                "zone_id": "bad_non_rf",
                "center": [0.0, 0.0, 0.0],
                "radius_m": 1000.0,
                "band": int(non_rf),
                "strength": 0.5,
            })
            with pytest.raises(ValueError, match="cannot jam non-RF band"):
                comms.stage_state(bad_jam)
        assert comms.get_state() == comms_snap

        # Era-mismatched / unbound courier_type & signal_type rejected in stage_state()
        nap_loader = CommEquipmentLoader.load_for_era(DATA_DIR, "napoleonic")
        nap_unbound = CommunicationsEngine(EventBus(), RNGManager(903).get_stream(ModuleId.C2), equipment_loader=nap_loader)
        bad_courier_state = copy.deepcopy(comms_snap)
        bad_courier_state["units"]["hq"]["equipment_ids"] = ["mounted_courier"]
        bad_courier_state["units"]["hq"]["courier_type"] = "MOUNTED_ADC"
        bad_courier_state["units"]["relay"]["equipment_ids"] = ["mounted_courier"]
        bad_courier_state["units"]["sub"]["equipment_ids"] = ["mounted_courier"]
        bad_courier_state["links"]["l_hq_relay"]["equipment_id"] = "mounted_courier"
        bad_courier_state["links"]["l_relay_sub"]["equipment_id"] = "mounted_courier"
        with pytest.raises(ValueError, match="without a bound CourierEngine"):
            nap_unbound.stage_state(bad_courier_state)
        with pytest.raises(ValueError, match="only supported in era 'napoleonic'"):
            nap_unbound.stage_state(bad_courier_state, era_config=get_era_config(Era.WW1.value))

        anc_loader = CommEquipmentLoader.load_for_era(DATA_DIR, "ancient_medieval")
        anc_unbound = CommunicationsEngine(EventBus(), RNGManager(904).get_stream(ModuleId.C2), equipment_loader=anc_loader)
        bad_sig_state = copy.deepcopy(comms_snap)
        bad_sig_state["units"]["hq"]["equipment_ids"] = ["banner_signal"]
        bad_sig_state["units"]["hq"]["signal_type"] = "BANNER"
        bad_sig_state["units"]["relay"]["equipment_ids"] = ["banner_signal"]
        bad_sig_state["units"]["sub"]["equipment_ids"] = ["banner_signal"]
        bad_sig_state["links"]["l_hq_relay"]["equipment_id"] = "banner_signal"
        bad_sig_state["links"]["l_relay_sub"]["equipment_id"] = "banner_signal"
        with pytest.raises(ValueError, match="without a bound VisualSignalEngine"):
            anc_unbound.stage_state(bad_sig_state)
        with pytest.raises(ValueError, match="only supported in era 'ancient_medieval'"):
            anc_unbound.stage_state(bad_sig_state, era_config=get_era_config(Era.NAPOLEONIC.value))

    def test_courier_allow_interception_false_suppresses_interception_and_defensive_non_hq_guard(self) -> None:
        # allow_interception=False suppresses Napoleonic CourierEngine interception
        bus_off = EventBus()
        intercepted_off: list[CommsInterceptedEvent] = []
        bus_off.subscribe(CommsInterceptedEvent, intercepted_off.append)
        rng_off = RNGManager(555).get_stream(ModuleId.C2)
        courier_off = CourierEngine(rng=rng_off)
        comms_off = CommunicationsEngine(
            bus_off,
            rng_off,
            equipment_loader=CommEquipmentLoader.load_for_era(DATA_DIR, "napoleonic"),
            courier_engine=courier_off,
        )
        comms_off.configure_topology(
            units=[
                _UnitCommsState(unit_id="hq", side="blue", role="hq", equipment_ids=["mounted_courier"], courier_type="MOUNTED_ADC"),
                _UnitCommsState(unit_id="sub", side="blue", role="subordinate", hq_id="hq", equipment_ids=["mounted_courier"], courier_type="MOUNTED_ADC"),
            ],
            links=[
                CommLink(link_id="l_adc", side="blue", from_unit_id="hq", to_unit_id="sub", equipment_id="mounted_courier"),
            ],
            allow_interception=False,
        )
        # Use 12 km (inside 15 km mounted_courier range) so enemy_km would otherwise cause interception
        far_pos = {"hq": Position(0.0, 0.0, 0.0), "sub": Position(12_000.0, 0.0, 0.0)}
        for idx in range(4):
            res = comms_off.send_topology_message("hq", "sub", far_pos, timestamp=_TS, elapsed_s=float(idx), message_id=f"no_int_{idx}")
            assert res.success is True
            assert res.intercepted is False
            assert res.failure_cause == ""
        assert intercepted_off == []

        # Defensive runtime guard: non-HQ with hq_id=None fails closed (0.0 effectiveness & unassigned_hq)
        comms_guard, prop_guard, _ = self._build_relay_network(seed=910)
        comms_guard._units["sub"].hq_id = None
        positions = {
            "hq": Position(0.0, 0.0, 0.0),
            "relay": Position(4_000.0, 0.0, 0.0),
            "sub": Position(8_000.0, 0.0, 0.0),
        }
        assert comms_guard.compute_c2_effectiveness("sub", positions) == 0.0
        order = Order(
            order_id="ord_orphan",
            issuer_id="hq",
            recipient_id="sub",
            timestamp=_TS,
            order_type=OrderType.FRAGO,
            echelon_level=int(EchelonLevel.SQUAD),
            priority=OrderPriority.PRIORITY,
            mission_type=int(MissionType.ATTACK),
        )
        res_orphan = prop_guard.propagate_topology_order(order, unit_positions=positions, timestamp=_TS, elapsed_s=5.0)
        assert res_orphan.success is False
        assert res_orphan.failure_cause == "unassigned_hq"
