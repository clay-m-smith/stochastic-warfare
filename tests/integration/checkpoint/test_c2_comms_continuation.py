"""Production v119 TYPED_ATOMIC checkpoint continuation and atomic rollback tests for Phase 123 / REM-036."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.c2.ai.ooda import OODAPhase
from stochastic_warfare.c2.communications import CommType, EmconState
from stochastic_warfare.c2.orders.types import OrderStatus
from stochastic_warfare.entities.organization.echelons import EchelonLevel
from stochastic_warfare.simulation.aggregation_state import unsupported_aggregation_owner_names
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.context_checkpoint import (
    CheckpointOwnerDisposition,
    _checkpoint_owner_disposition,
)
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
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
    CommunicationsScenarioConfig,
    CommUnitAssignmentConfig,
    SideConfig,
    TerrainConfig,
    TickResolutionConfig,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
VARIANT_ID = "c2-checkpoint-default"


def _make_checkpoint_config() -> CampaignScenarioConfig:
    return CampaignScenarioConfig(
        name="Phase 123 C2 Checkpoint Continuation",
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
                    InitialUnitConfig(unit_type="m1a2", count=1, position=[1_000.0, 5_000.0]),
                    InitialUnitConfig(unit_type="m1a2", count=1, position=[6_000.0, 5_000.0]),
                    InitialUnitConfig(unit_type="m1a2", count=1, position=[11_000.0, 5_000.0]),
                ],
                experience_level=0.8,
                morale_initial="STEADY",
                commander_profile="aggressive_armor",
                doctrine_template="us_combined_arms",
            ),
            SideConfig(
                side="red",
                units=[
                    InitialUnitConfig(unit_type="t72m", count=1, position=[11_800.0, 5_000.0]),
                    InitialUnitConfig(unit_type="t72m", count=1, position=[12_000.0, 5_200.0]),
                ],
                experience_level=0.6,
                morale_initial="STEADY",
                commander_profile="cautious_infantry",
                doctrine_template="russian_deep_operations",
            ),
        ],
        calibration_overrides=CalibrationSchema(
            enable_c2_friction=True,
            c2_min_effectiveness=0.0,
            planning_available_time_s=60.0,
            order_propagation_delay_sigma=0.2,
            order_misinterpretation_base=0.05,
        ),
        communications=CommunicationsScenarioConfig(
            enabled=True,
            enable_multi_hop=True,
            max_relay_hops=4,
            enable_network_degradation=True,
            env_factor=0.98,
            require_acknowledgement=True,
            allow_interception=True,
            unit_assignments=[
                CommUnitAssignmentConfig(
                    unit_id="blue_m1a2_0000",
                    side="blue",
                    role="hq",
                    equipment_ids=["sincgars_vhf", "harris_hf"],
                ),
                CommUnitAssignmentConfig(
                    unit_id="blue_m1a2_0001",
                    side="blue",
                    role="relay",
                    hq_id="blue_m1a2_0000",
                    equipment_ids=["sincgars_vhf"],
                ),
                CommUnitAssignmentConfig(
                    unit_id="blue_m1a2_0002",
                    side="blue",
                    role="subordinate",
                    hq_id="blue_m1a2_0000",
                    equipment_ids=["sincgars_vhf", "harris_hf"],
                ),
            ],
            links=[
                CommLinkConfig(
                    link_id="l_hq_relay",
                    side="blue",
                    from_unit_id="blue_m1a2_0000",
                    to_unit_id="blue_m1a2_0001",
                    equipment_id="sincgars_vhf",
                ),
                CommLinkConfig(
                    link_id="l_relay_sub",
                    side="blue",
                    from_unit_id="blue_m1a2_0001",
                    to_unit_id="blue_m1a2_0002",
                    equipment_id="sincgars_vhf",
                ),
                CommLinkConfig(
                    link_id="l_hq_sub_hf",
                    side="blue",
                    from_unit_id="blue_m1a2_0000",
                    to_unit_id="blue_m1a2_0002",
                    equipment_id="harris_hf",
                ),
            ],
            jamming_zones=[
                CommJammingZoneConfig(
                    zone_id="jam_hf_1",
                    center=[11_000.0, 5_000.0],
                    radius_m=2_000.0,
                    band="RADIO_HF",
                    strength=0.4,
                ),
            ],
        ),
    )


def _prepare(config: CampaignScenarioConfig | None = None) -> PreparedScenario:
    return SimulationRuntimeFactory().prepare_config(
        config or _make_checkpoint_config(),
        DATA_DIR,
        variants=(AnalysisVariant(variant_id=VARIANT_ID),),
    )


def _build_session(prepared: PreparedScenario, *, seed: int = 123_700) -> RuntimeSession:
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=120,
        strict_mode=True,
        record_events=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    for attachments in session.context.unit_weapons.values():
        for attachment in attachments:
            for ammo_id in attachment.weapon.ammo_state.rounds_by_type:
                attachment.weapon.ammo_state.rounds_by_type[ammo_id] = 0

    # Use SQUAD echelon so FRAGO planning delay (~15s) leaves orders genuinely IN_TRANSIT across ticks!
    ooda = session.context.ooda_engine
    assert ooda is not None
    ooda_state = ooda.get_state()
    for cmd in ooda_state["commanders"].values():
        cmd["echelon_level"] = int(EchelonLevel.SQUAD)
        cmd["phase"] = int(OODAPhase.OBSERVE)
        cmd["phase_timer"] = 5.0
        cmd["phase_duration"] = 5.0
    ooda.set_state(ooda_state)
    return session


def _advance_until_in_flight_order(session: RuntimeSession, *, max_ticks: int = 40) -> int:
    for tick in range(1, max_ticks + 1):
        assert session.step() is False
        if session.context.order_propagation.in_flight_orders():
            return tick
        ooda = session.context.ooda_engine
        assert ooda is not None
        ooda_state = ooda.get_state()
        for cmd in ooda_state["commanders"].values():
            if cmd["phase_timer"] > 5.0:
                cmd["phase_timer"] = 5.0
                cmd["phase_duration"] = 5.0
        ooda.set_state(ooda_state)
    raise AssertionError("No IN_TRANSIT order appeared within max_ticks")


def _capture_snapshot(session: RuntimeSession) -> dict[str, Any]:
    ctx = session.context
    assert session.recorder is not None
    return {
        "clock": copy.deepcopy(ctx.clock.get_state()),
        "rng": copy.deepcopy(ctx.rng_manager.get_state()),
        "comms": copy.deepcopy(ctx.comms_engine.get_state()),
        "order_propagation": copy.deepcopy(ctx.order_propagation.get_state()),
        "recorder": copy.deepcopy(session.recorder.get_state()),
    }


def _mutate_checkpoint(checkpoint_bytes: bytes, mutator: Any) -> bytes:
    payload = json.loads(checkpoint_bytes.decode("utf-8"))
    mutator(payload)
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _normalize_stratagem_uuids(checkpoint_bytes: bytes) -> dict[str, Any]:
    """Normalize only StratagemEngine's pre-existing uuid4 plan keys for exact comparison.

    Every other section (including comms_engine, order_propagation, rng, clock,
    units, battle, fog_of_war, ooda_engine, and recorder) is compared strictly
    unmodified.
    """
    payload = json.loads(checkpoint_bytes.decode("utf-8"))
    strat = payload["context"].get("stratagem_engine")
    if isinstance(strat, dict):
        active_plans = strat.get("active_plans", {})
        activation_ticks = strat.get("activation_ticks", {})
        normalized_plans = sorted(
            (
                {
                    **{k: v for k, v in plan.items() if k != "stratagem_id"},
                    "activation_tick": activation_ticks.get(sid),
                }
                for sid, plan in active_plans.items()
            ),
            key=lambda p: json.dumps(p, sort_keys=True),
        )
        payload["context"]["stratagem_engine"] = {
            "normalized_active_plans": normalized_plans,
        }
    return payload


class TestV119TypedAtomicC2Continuation:
    """Fresh and in-place v119 continuation with live topology and in-flight orders."""

    def test_v119_version_preserved_and_typed_atomic_dispositions(self) -> None:
        assert _CHECKPOINT_VERSION == 119
        assert _checkpoint_owner_disposition("comms_engine") is CheckpointOwnerDisposition.TYPED_ATOMIC
        assert _checkpoint_owner_disposition("order_propagation") is CheckpointOwnerDisposition.TYPED_ATOMIC

    def test_fresh_and_inplace_v119_continuation_with_in_flight_orders_is_byte_exact(self) -> None:
        prepared = _prepare()
        control = _build_session(prepared, seed=123_701)

        # Advance until orders are genuinely IN_TRANSIT with active network loads
        t_split = _advance_until_in_flight_order(control)
        assert t_split > 0
        assert len(control.context.order_propagation.in_flight_orders()) > 0
        assert control.context.comms_engine.get_state()["network_loads"]

        # Mutate EMCON & destroy alternate link right at split so full mutable state is covered
        control.context.comms_engine.set_emcon(
            "blue_m1a2_0001",
            EmconState.MINIMIZE,
            control.context.clock.current_time,
        )
        control.context.comms_engine.destroy_link(
            "l_hq_sub_hf",
            timestamp=control.context.clock.current_time,
        )

        checkpoint_t = control.engine.checkpoint()
        snap_t = _capture_snapshot(control)
        assert json.loads(checkpoint_t.decode("utf-8"))["checkpoint_version"] == 119

        # Advance control past order maturity so IN_TRANSIT orders deliver & acknowledge
        for _ in range(15):
            assert control.step() is False
        assert any(
            rec.status in (OrderStatus.RECEIVED, OrderStatus.ACKNOWLEDGED)
            for rec in control.context.order_propagation.order_records()
        )
        control_final_bytes = control.engine.checkpoint()
        control_final_snap = _capture_snapshot(control)

        # 1. Fresh runtime restore -> byte-exact at T and exact at T + 15
        fresh = _build_session(prepared, seed=999_999)
        fresh.engine.restore(checkpoint_t)
        assert _capture_snapshot(fresh) == snap_t
        assert fresh.engine.checkpoint() == checkpoint_t
        for _ in range(15):
            assert fresh.step() is False
        assert _capture_snapshot(fresh) == control_final_snap
        assert _normalize_stratagem_uuids(fresh.engine.checkpoint()) == _normalize_stratagem_uuids(
            control_final_bytes,
        )

        # 2. In-place restore into the already-advanced control runtime -> identical continuation
        control.engine.restore(checkpoint_t)
        assert _capture_snapshot(control) == snap_t
        assert control.engine.checkpoint() == checkpoint_t
        for _ in range(15):
            assert control.step() is False
        assert _capture_snapshot(control) == control_final_snap
        assert _normalize_stratagem_uuids(control.engine.checkpoint()) == _normalize_stratagem_uuids(
            control_final_bytes,
        )

    @pytest.mark.parametrize(
        ("label", "mutator", "error_pattern"),
        [
            (
                "comms_extra_key",
                lambda p: p["context"]["comms_engine"].__setitem__("extra_bogus", 1),
                "comms_engine|invalid key topology",
            ),
            (
                "comms_unknown_unit",
                lambda p: p["context"]["comms_engine"]["units"].__setitem__(
                    "ghost_unit",
                    {
                        "unit_id": "ghost_unit",
                        "side": "blue",
                        "role": "subordinate",
                        "hq_id": "blue_m1a2_0000",
                        "equipment_ids": ["sincgars_vhf"],
                        "emcon_state": 0,
                        "courier_type": None,
                        "signal_type": None,
                        "operational": True,
                    },
                ),
                "unknown roster unit",
            ),
            (
                "comms_wrong_unit_side",
                lambda p: p["context"]["comms_engine"]["units"]["blue_m1a2_0002"].__setitem__("side", "red"),
                "disagrees with restored roster side",
            ),
            (
                "comms_unknown_equipment",
                lambda p: p["context"]["comms_engine"]["units"]["blue_m1a2_0002"].__setitem__(
                    "equipment_ids",
                    ["fake_radio"],
                ),
                "unknown equipment",
            ),
            (
                "comms_hardware_exceeding_range",
                lambda p: p["context"]["comms_engine"]["links"]["l_hq_relay"].__setitem__(
                    "max_range_m",
                    999_999.0,
                ),
                "max_range_m",
            ),
            (
                "comms_bool_as_hops",
                lambda p: p["context"]["comms_engine"].__setitem__("max_relay_hops", True),
                "strict integer",
            ),
            (
                "comms_missing_when_enabled",
                lambda p: p["context"].pop("comms_engine"),
                "missing comms_engine|key topology",
            ),
            (
                "comms_subordinate_without_hq",
                lambda p: p["context"]["comms_engine"]["units"]["blue_m1a2_0002"].__setitem__("hq_id", None),
                "must specify hq_id",
            ),
            (
                "comms_non_rf_jamming_wire",
                lambda p: p["context"]["comms_engine"]["jamming_zones"].append(
                    {
                        "zone_id": "wire_jam",
                        "center": [0.0, 0.0, 0.0],
                        "radius_m": 1_000.0,
                        "band": int(CommType.WIRE),
                        "strength": 0.5,
                    },
                ),
                "cannot jam non-RF band",
            ),
            (
                "comms_era_mismatched_courier_type",
                lambda p: p["context"]["comms_engine"]["units"]["blue_m1a2_0000"].__setitem__(
                    "courier_type",
                    "MOUNTED_ADC",
                ),
                "only supported in era 'napoleonic'",
            ),
            (
                "prop_unknown_link_id",
                lambda p: next(iter(p["context"]["order_propagation"]["orders"].values())).__setitem__(
                    "link_ids",
                    ["ghost_link"] * len(next(iter(p["context"]["order_propagation"]["orders"].values()))["link_ids"]),
                ),
                "unknown link",
            ),
            (
                "prop_unknown_recipient",
                lambda p: next(iter(p["context"]["order_propagation"]["orders"].values())).__setitem__(
                    "recipient_id",
                    "ghost_recipient",
                ),
                "unknown recipient",
            ),
            (
                "prop_future_issued_time",
                lambda p: next(iter(p["context"]["order_propagation"]["orders"].values())).update(
                    {"issued_time_s": 99_999.0, "due_time_s": 100_050.0},
                ),
                "exceeds checkpoint elapsed_s",
            ),
            (
                "prop_in_transit_with_delivered_ts",
                lambda p: next(
                    rec
                    for rec in p["context"]["order_propagation"]["orders"].values()
                    if rec["status"] == int(OrderStatus.IN_TRANSIT)
                ).__setitem__(
                    "delivered_time_s",
                    next(
                        rec
                        for rec in p["context"]["order_propagation"]["orders"].values()
                        if rec["status"] == int(OrderStatus.IN_TRANSIT)
                    )["issued_time_s"],
                ),
                "IN_TRANSIT order .* cannot have delivery",
            ),
            (
                "prop_order_sequence_too_small",
                lambda p: p["context"]["order_propagation"].__setitem__("order_sequence", 0),
                "order_sequence",
            ),
            (
                "prop_extra_key",
                lambda p: p["context"]["order_propagation"].__setitem__("bogus", 123),
                "invalid key topology",
            ),
        ],
    )
    def test_corrupted_comms_or_propagation_checkpoint_rolls_back_atomically(
        self,
        label: str,
        mutator: Any,
        error_pattern: str,
    ) -> None:
        del label
        prepared = _prepare()
        session = _build_session(prepared, seed=123_702)
        _advance_until_in_flight_order(session)
        valid_bytes = session.engine.checkpoint()

        # Advance live session further so we verify ZERO mutation on rejected restore
        for _ in range(3):
            assert session.step() is False
        live_before = _capture_snapshot(session)
        live_bytes_before = session.engine.checkpoint()

        corrupt_bytes = _mutate_checkpoint(valid_bytes, mutator)
        with pytest.raises(ValueError, match=error_pattern):
            session.engine.restore(corrupt_bytes)

        # Live runtime state (comms, order_propagation, clock, RNG, recorder) is 100% untouched!
        assert _capture_snapshot(session) == live_before
        assert session.engine.checkpoint() == live_bytes_before

        # And subsequent valid restore still succeeds cleanly!
        session.engine.restore(valid_bytes)
        assert session.engine.checkpoint() == valid_bytes

    def test_aggregation_fails_closed_for_populated_comms_and_order_propagation_and_fow_cop_guard_intact(self) -> None:
        prepared = _prepare()
        session = _build_session(prepared, seed=123_703)
        _advance_until_in_flight_order(session)

        # Both populated comms_engine and populated order_propagation are rejected by aggregation
        unsupported = unsupported_aggregation_owner_names(session.context)
        assert "comms_engine" in unsupported
        assert "order_propagation" in unsupported

        # Verify REM-036 FOW COP/data-link boundary remains fail-closed (never silently drops state)
        session.context.fog_of_war.set_data_link_networks({"link16": ["blue_m1a2_0000", "blue_m1a2_0002"]})
        with pytest.raises(ValueError, match="REM-036"):
            session.context.fog_of_war.validate_checkpoint_boundary()
