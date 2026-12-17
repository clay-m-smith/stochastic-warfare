"""Production v119 TYPED_ATOMIC checkpoint and REM-016 aggregation proofs for Phase 126 / REM-039."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.core.rng import ModuleId
from stochastic_warfare.entities.equipment import EquipmentCategory
from stochastic_warfare.logistics.maintenance import MaintenanceStatus
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.simulation.aggregation import (
    AggregationConfig,
    AggregationEngine,
)
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.context_checkpoint import (
    _LEGACY_CONTEXT_CHECKPOINT_OWNER_NAMES,
    _TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES,
    CheckpointOwnerDisposition,
)
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)

DATA_DIR = Path("data")
LOGISTICS_SCENARIO = Path("data/scenarios/test_campaign_logistics/scenario.yaml")
BLUE_0 = "blue_m1a2_0000"
BLUE_1 = "blue_m1a2_0001"


def _item(supply_class: str, item_id: str, quantity: float) -> dict[str, Any]:
    return {
        "supply_class": supply_class,
        "item_id": item_id,
        "quantity": quantity,
    }


def _checkpoint_payload(
    *,
    blue_count: int = 1,
    maintenance_enabled: bool = True,
    base_mtbf_hours: float = 1e6,
    spare_parts_per_repair: float = 1.0,
    max_concurrent_repairs_per_unit: int = 1,
    blue_ground_spares: float = 6.0,
    blue_electronics_spares: float = 6.0,
    tick_duration_seconds: float = 3600.0,
) -> dict[str, Any]:
    payload = load_campaign_scenario_config(LOGISTICS_SCENARIO).model_dump(mode="python")
    payload["name"] = "Phase 126 Maintenance Checkpoint Proof"
    payload["duration_hours"] = 96.0
    payload["tick_duration_seconds"] = tick_duration_seconds
    payload.pop("tick_resolution", None)
    payload["reinforcements"] = []
    payload["victory_conditions"] = [{"type": "time_expired"}]
    payload["deployment"] = {"mode": "manual"}
    payload["terrain"]["width_m"] = 60_000
    payload["terrain"]["height_m"] = 20_000
    payload["calibration_overrides"] = {
        "visibility_m": 10_000.0,
        "defensive_sides": ["red"],
    }
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
        side["depots"] = []

    if blue_count == 1:
        payload["sides"][0]["units"] = [
            {"unit_type": "m1a2", "count": 1, "position": [2_000.0, 10_000.0, 0.0]},
        ]
    else:
        payload["sides"][0]["units"] = [
            {"unit_type": "m1a2", "count": 1, "position": [2_000.0, 9_500.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [2_200.0, 10_500.0, 0.0]},
        ]
    payload["sides"][1]["units"] = [
        {"unit_type": "m1a2", "count": 1, "position": [50_000.0, 10_000.0, 0.0]},
    ]
    payload["sides"][0]["depots"] = [
        {
            "depot_id": "blue_depot",
            "position": [500.0, 10_000.0],
            "depot_type": "DEPOT",
            "condition": 1.0,
            "capacity_tons": 500.0,
            "throughput_tons_per_hour": 100.0,
            "initial_inventory": [
                _item("CLASS_I", "water_potable", 5000.0),
                _item("CLASS_IX", "spare_parts_ground", 20.0),
                _item("CLASS_IX", "spare_parts_electronics", 20.0),
            ],
        },
    ]

    blue_inv = [
        _item("CLASS_I", "water_potable", 100.0),
        _item("CLASS_IX", "spare_parts_ground", blue_ground_spares),
        _item("CLASS_IX", "spare_parts_electronics", blue_electronics_spares),
    ]
    blue_max = [
        _item("CLASS_I", "water_potable", 100.0),
        _item("CLASS_IX", "spare_parts_ground", 10.0),
        _item("CLASS_IX", "spare_parts_electronics", 10.0),
    ]
    red_inv = [
        _item("CLASS_I", "water_potable", 100.0),
        _item("CLASS_IX", "spare_parts_ground", 6.0),
        _item("CLASS_IX", "spare_parts_electronics", 6.0),
    ]

    payload["logistics"] = {
        "enabled": True,
        "update_interval_seconds": 3600.0,
        "maintenance": {
            "enabled": maintenance_enabled,
            "auto_repair": True,
            "base_mtbf_hours": base_mtbf_hours,
            "spare_parts_per_repair": spare_parts_per_repair,
            "max_concurrent_repairs_per_unit": max_concurrent_repairs_per_unit,
        },
        "unit_profiles": [
            {
                "side": "blue",
                "unit_type": "m1a2",
                "initial_inventory": blue_inv,
                "maximum_inventory": blue_max,
                "idle_consumption_per_hour": [],
            },
            {
                "side": "red",
                "unit_type": "m1a2",
                "initial_inventory": red_inv,
                "maximum_inventory": blue_max,
                "idle_consumption_per_hour": [],
            },
        ],
        "route_templates": [
            {
                "route_id": "blue_spares_route",
                "side": "blue",
                "depot_id": "blue_depot",
                "unit_types": ["m1a2"],
                "transport_mode": "ROAD",
                "transport_speed_kph": 40.0,
                "capacity_tons_per_hour": 100.0,
                "condition": 1.0,
            },
        ],
    }
    return payload


def _build_session(
    payload: dict[str, Any],
    *,
    variant_id: str = "rem039-cp",
    seed: int = 1260,
    enable_strategic_movement: bool = True,
) -> RuntimeSession:
    config = CampaignScenarioConfig.model_validate(payload)
    prepared = SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        [AnalysisVariant(variant_id=variant_id)],
    )
    return prepared.build(
        variant_id,
        seed=seed,
        max_ticks=100,
        campaign_config=CampaignConfig(
            enable_maintenance=True,
            enable_supply_network=True,
            enable_strategic_movement=enable_strategic_movement,
        ),
        strict_mode=True,
    )


def _assert_single_authority_bindings(session: RuntimeSession) -> None:
    """Verify every concrete unit's maintenance records share exact EquipmentItem identity."""
    ctx = session.context
    maint = ctx.maintenance_engine
    assert maint is not None and maint.runtime_owned
    agg_ids = (
        set(ctx.aggregation_engine._aggregates)
        if ctx.aggregation_engine is not None
        else set()
    )
    for unit in ctx.all_units():
        if unit.entity_id in agg_ids:
            continue
        eq_by_id = {eq.equipment_id: eq for eq in unit.equipment}
        for eq_id, eq in eq_by_id.items():
            rec = maint.get_record(unit.entity_id, eq_id)
            assert rec.bound_equipment is eq
            assert rec.condition == pytest.approx(eq.condition)
            assert rec.operational is eq.operational
        for attachment in ctx.unit_weapons.get(unit.entity_id, ()):
            assert attachment.weapon.equipment is eq_by_id[attachment.weapon.equipment.equipment_id]
        for sensor in ctx.unit_sensors.get(unit.entity_id, ()):
            assert sensor.equipment is eq_by_id[sensor.equipment.equipment_id]


def test_maintenance_engine_checkpoint_disposition_is_typed_atomic_v119() -> None:
    """maintenance_engine is TYPED_ATOMIC inside checkpoint format v119."""
    assert _CHECKPOINT_VERSION == 119
    assert "maintenance_engine" in _TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES
    assert "maintenance_engine" not in _LEGACY_CONTEXT_CHECKPOINT_OWNER_NAMES

    session = _build_session(_checkpoint_payload(), variant_id="rem039-disp")
    dispositions = {
        b.name: b.disposition
        for b in session.context._checkpoint_owner_bindings()
    }
    assert dispositions["maintenance_engine"] is CheckpointOwnerDisposition.TYPED_ATOMIC
    checkpoint_payload = json.loads(session.engine.checkpoint().decode("utf-8"))
    assert checkpoint_payload["checkpoint_version"] == 119
    state = session.engine.get_state()
    assert state["context"]["maintenance_engine"]["schema_version"] == 2
    assert state["context"]["maintenance_engine"]["runtime_owned"] is True


def test_maintenance_v119_fresh_and_inplace_byte_continuation() -> None:
    """Fresh and in-place v119 restores match uninterrupted continuation byte-for-byte."""
    payload = _checkpoint_payload(base_mtbf_hours=50.0)

    baseline = _build_session(payload, variant_id="rem039-base")
    blue = baseline.context.units_by_side["blue"][0]
    prop = next(e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION)
    wpn = next(e for e in blue.equipment if e.category is EquipmentCategory.WEAPON)
    prop.condition = 0.0
    prop.operational = False
    wpn.condition = 0.0
    wpn.operational = False

    # Step 2 ticks: both WEAPON (equip-0000) and PROPULSION (equip-0002) are PRIORITY_1;
    # deterministic tie-break by equipment_id starts repair on the lower-ID item first
    # while the higher-ID item queues in AWAITING_PARTS under max_concurrent_repairs_per_unit=1.
    for _ in range(2):
        assert baseline.step() is False

    maint = baseline.context.maintenance_engine
    active_eq_id, queued_eq_id = sorted([prop.equipment_id, wpn.equipment_id])
    assert maint.get_record(BLUE_0, active_eq_id).status is MaintenanceStatus.UNDER_REPAIR
    assert maint.get_record(BLUE_0, active_eq_id).reserved_spares_qty == pytest.approx(1.0)
    assert maint.get_record(BLUE_0, queued_eq_id).status is MaintenanceStatus.AWAITING_PARTS
    assert blue.max_speed == 0.0
    _assert_single_authority_bindings(baseline)

    midpoint_bytes = baseline.engine.checkpoint()

    # Continue uninterrupted baseline across both 4h repairs + movement tick (with stochastic RNG active).
    for _ in range(10):
        assert baseline.step() is False
    baseline_final_bytes = baseline.engine.checkpoint()
    assert maint.get_record(BLUE_0, active_eq_id).consumed_spares_qty >= 1.0
    assert maint.get_record(BLUE_0, queued_eq_id).consumed_spares_qty >= 1.0
    assert blue.position.easting > 2_000.0

    # 1. Fresh v119 byte restore continuation
    fresh = _build_session(payload, variant_id="rem039-fresh")
    fresh.engine.restore(midpoint_bytes)
    _assert_single_authority_bindings(fresh)
    for _ in range(10):
        assert fresh.step() is False
    assert fresh.engine.checkpoint() == baseline_final_bytes
    _assert_single_authority_bindings(fresh)

    # 2. In-place v119 byte restore from a deeply diverged advanced runtime
    inplace = _build_session(payload, variant_id="rem039-inplace")
    for _ in range(6):
        assert inplace.step() is False
    inplace.engine.restore(midpoint_bytes)
    _assert_single_authority_bindings(inplace)
    for _ in range(10):
        assert inplace.step() is False
    assert inplace.engine.checkpoint() == baseline_final_bytes
    _assert_single_authority_bindings(inplace)


def test_maintenance_split_brain_tamper_matrix_rejects_atomically() -> None:
    """Every split-brain maintenance corruption rejects before mutating live state."""
    payload = _checkpoint_payload(base_mtbf_hours=1e6)
    source = _build_session(payload, variant_id="rem039-src")
    blue = source.context.units_by_side["blue"][0]
    prop = next(e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION)
    wpn = next(e for e in blue.equipment if e.category is EquipmentCategory.WEAPON)
    sns = next(e for e in blue.equipment if e.category is EquipmentCategory.SENSOR)
    prop.condition = 0.0
    prop.operational = False
    wpn.condition = 0.0
    wpn.operational = False
    assert source.step() is False

    midpoint = copy.deepcopy(source.engine.get_state())
    active_eq_id, queued_eq_id = sorted([prop.equipment_id, wpn.equipment_id])
    sns_id = sns.equipment_id
    assert (
        midpoint["context"]["maintenance_engine"]["records"][BLUE_0][active_eq_id]["status"]
        == int(MaintenanceStatus.UNDER_REPAIR)
    )
    assert (
        midpoint["context"]["maintenance_engine"]["records"][BLUE_0][queued_eq_id]["status"]
        == int(MaintenanceStatus.AWAITING_PARTS)
    )

    # Build a diverged in-place receiver as well as a fresh receiver.
    inplace = _build_session(payload, variant_id="rem039-inplace-reject")
    for _ in range(3):
        assert inplace.step() is False

    def _assert_atomic_reject(tampered: dict[str, Any], match: str) -> None:
        fresh = _build_session(payload, variant_id="rem039-fresh-reject")
        fresh_before = fresh.engine.checkpoint()
        with pytest.raises(ValueError, match=match):
            fresh.engine.set_state(copy.deepcopy(tampered))
        assert fresh.engine.checkpoint() == fresh_before
        _assert_single_authority_bindings(fresh)

        inplace_before = inplace.engine.checkpoint()
        with pytest.raises(ValueError, match=match):
            inplace.engine.set_state(copy.deepcopy(tampered))
        assert inplace.engine.checkpoint() == inplace_before
        _assert_single_authority_bindings(inplace)

    # 1. Maintenance condition diverges from Unit.equipment
    t_cond = copy.deepcopy(midpoint)
    t_cond["context"]["maintenance_engine"]["records"][BLUE_0][sns_id]["condition"] = 0.42
    _assert_atomic_reject(t_cond, "condition")

    # 2. Maintenance operational diverges from Unit.equipment
    t_op = copy.deepcopy(midpoint)
    t_op["context"]["maintenance_engine"]["records"][BLUE_0][sns_id]["operational"] = False
    t_op["context"]["maintenance_engine"]["records"][BLUE_0][sns_id]["status"] = int(
        MaintenanceStatus.AWAITING_PARTS,
    )
    _assert_atomic_reject(t_op, "operational")

    # 3. Weapon instance state diverges from maintenance / equipment
    t_wpn = copy.deepcopy(midpoint)
    t_wpn["context"]["unit_weapon_states"][BLUE_0][0]["equipment_operational"] = True
    _assert_atomic_reject(t_wpn, "equipment|weapon")

    # 4. Sensor instance state diverges from maintenance / equipment
    t_sns = copy.deepcopy(midpoint)
    t_sns["context"]["unit_sensor_states"][BLUE_0][0]["equipment_condition"] = 0.25
    _assert_atomic_reject(t_sns, "equipment|sensor")

    # 5. UNDER_REPAIR with zero reserved Class IX spares
    t_zero_res = copy.deepcopy(midpoint)
    t_zero_res["context"]["maintenance_engine"]["records"][BLUE_0][active_eq_id][
        "reserved_spares_qty"
    ] = 0.0
    _assert_atomic_reject(t_zero_res, "reservation")

    # 6. UNDER_REPAIR with wrong Class IX reservation quantity
    t_bad_qty = copy.deepcopy(midpoint)
    t_bad_qty["context"]["maintenance_engine"]["records"][BLUE_0][active_eq_id][
        "reserved_spares_qty"
    ] = 0.25
    _assert_atomic_reject(t_bad_qty, "reservation")

    # 7. UNDER_REPAIR with mismatched Class IX item
    t_bad_item = copy.deepcopy(midpoint)
    t_bad_item["context"]["maintenance_engine"]["records"][BLUE_0][active_eq_id][
        "reserved_spares_item_id"
    ] = "spare_parts_electronics"
    _assert_atomic_reject(t_bad_item, "reservation")

    # 8. UNDER_REPAIR item removed from StockpileManager unit_max_supplies
    t_undeclared_ix = copy.deepcopy(midpoint)
    class_ix_key = str(int(SupplyClass.CLASS_IX))
    t_undeclared_ix["context"]["logistics_runtime"]["stockpile"]["unit_max_supplies"][BLUE_0][
        class_ix_key
    ].pop("spare_parts_ground")
    t_undeclared_ix["context"]["logistics_runtime"]["stockpile"]["unit_inventories"][BLUE_0][
        "items"
    ][class_ix_key].pop("spare_parts_ground", None)
    _assert_atomic_reject(t_undeclared_ix, "Class IX|stockpile|profile|maximum")

    # 9. Exceeds max_concurrent_repairs_per_unit
    t_conc = copy.deepcopy(midpoint)
    q_rec = t_conc["context"]["maintenance_engine"]["records"][BLUE_0][queued_eq_id]
    q_rec["status"] = int(MaintenanceStatus.UNDER_REPAIR)
    q_rec["repair_start_time"] = 1.0
    q_rec["estimated_repair_hours"] = 4.0
    q_rec["reserved_spares_item_id"] = "spare_parts_ground"
    q_rec["reserved_spares_qty"] = 1.0
    _assert_atomic_reject(t_conc, "concurrency")

    # 10. Propulsion non-operational while Unit.max_speed > 0
    t_speed = copy.deepcopy(midpoint)
    t_speed["context"]["units_by_side"]["blue"][0]["max_speed"] = 18.0
    _assert_atomic_reject(t_speed, "mobility|max_speed")

    # 11. Extra unknown unit in maintenance records
    t_extra_unit = copy.deepcopy(midpoint)
    t_extra_unit["context"]["maintenance_engine"]["records"]["ghost_unit"] = {}
    t_extra_unit["context"]["maintenance_engine"]["unit_base_max_speeds"]["ghost_unit"] = 10.0
    _assert_atomic_reject(t_extra_unit, "topology")

    # 12. Extra synthetic equipment record
    t_extra_eq = copy.deepcopy(midpoint)
    synthetic = copy.deepcopy(
        t_extra_eq["context"]["maintenance_engine"]["records"][BLUE_0][sns_id],
    )
    synthetic["equipment_id"] = "synthetic_ghost_eq"
    t_extra_eq["context"]["maintenance_engine"]["records"][BLUE_0]["synthetic_ghost_eq"] = synthetic
    _assert_atomic_reject(t_extra_eq, "equipment topology")

    # 13. Wrong doctrinal Class IX spares mapping
    t_wrong_spares = copy.deepcopy(midpoint)
    t_wrong_spares["context"]["maintenance_engine"]["records"][BLUE_0][sns_id][
        "required_spares_item_id"
    ] = "spare_parts_naval"
    _assert_atomic_reject(t_wrong_spares, "Class IX item mismatch")

    # 14. Flip runtime_owned flag
    t_flag = copy.deepcopy(midpoint)
    t_flag["context"]["maintenance_engine"]["runtime_owned"] = False
    _assert_atomic_reject(t_flag, "runtime_owned")

    # 15. Missing maintenance_engine key in v119 checkpoint
    t_missing = copy.deepcopy(midpoint)
    del t_missing["context"]["maintenance_engine"]
    _assert_atomic_reject(t_missing, "missing.*maintenance_engine")

    # 16. Foreign and mutated MaintenanceRestorePlan rejected by commit_state()
    other = _build_session(payload, variant_id="rem039-foreign-plan")
    other_plan = other.context.maintenance_engine.stage_state(
        other.context.maintenance_engine.get_state(),
    )
    with pytest.raises(ValueError, match="foreign or was mutated"):
        source.context.maintenance_engine.commit_state(other_plan)
    own_plan = source.context.maintenance_engine.stage_state(
        source.context.maintenance_engine.get_state(),
    )
    tampered_plan = replace(own_plan, sim_time=own_plan.sim_time + 5.0)
    with pytest.raises(ValueError, match="foreign or was mutated"):
        source.context.maintenance_engine.commit_state(tampered_plan)


def test_maintenance_aggregation_attrition_checkpoint_disaggregation_continuation() -> None:
    """REM-016 aggregate -> checkpoint -> attrition -> disaggregate preserves maintenance authority."""
    payload = _checkpoint_payload(blue_count=2, base_mtbf_hours=1e6)
    payload["logistics"]["maintenance"]["deadline_condition_threshold"] = 0.15
    # Mixed ground task force (m1a2 + us_m2a3_bradley): same Domain.LAND so manual
    # aggregate() forms a composite "mixed" proxy while step() does not auto-merge
    # same-type pairs before/after our explicit roundtrip assertions.
    payload["sides"][0]["units"] = [
        {"unit_type": "m1a2", "count": 1, "position": [2_000.0, 9_500.0, 0.0]},
        {"unit_type": "us_m2a3_bradley", "count": 1, "position": [2_200.0, 10_500.0, 0.0]},
    ]
    payload["logistics"]["unit_profiles"].append(
        {
            "side": "blue",
            "unit_type": "us_m2a3_bradley",
            "initial_inventory": [
                _item("CLASS_I", "water_potable", 100.0),
                _item("CLASS_IX", "spare_parts_ground", 6.0),
                _item("CLASS_IX", "spare_parts_electronics", 6.0),
            ],
            "maximum_inventory": [
                _item("CLASS_I", "water_potable", 100.0),
                _item("CLASS_IX", "spare_parts_ground", 10.0),
                _item("CLASS_IX", "spare_parts_electronics", 10.0),
            ],
            "idle_consumption_per_hour": [],
        },
    )
    payload["logistics"]["route_templates"][0]["unit_types"] = ["m1a2", "us_m2a3_bradley"]

    session = _build_session(
        payload,
        variant_id="rem039-agg",
        enable_strategic_movement=False,
    )
    ctx = session.context
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        min_units_to_aggregate=2,
        aggregation_distance_m=50_000.0,
    )
    ctx.aggregation_engine = AggregationEngine(
        config=agg_cfg,
        rng=ctx.rng_manager.get_stream(ModuleId.CORE),
        event_bus=ctx.event_bus,
    )

    blue_0 = ctx.units_by_side["blue"][0]
    blue_1 = ctx.units_by_side["blue"][1]
    b0_id = blue_0.entity_id
    b1_id = blue_1.entity_id
    prop_0 = next(e for e in blue_0.equipment if e.category is EquipmentCategory.PROPULSION)
    prop_0.condition = 0.0
    prop_0.operational = False

    # Tick 1: blue_0 propulsion enters UNDER_REPAIR (1.0 Class IX kit reserved, max_speed=0).
    assert session.step() is False
    assert ctx.maintenance_engine.get_record(b0_id, prop_0.equipment_id).status is (
        MaintenanceStatus.UNDER_REPAIR
    )
    assert ctx.maintenance_engine.get_record(b0_id, prop_0.equipment_id).reserved_spares_qty == (
        pytest.approx(1.0)
    )
    assert blue_0.max_speed == 0.0

    # Aggregate blue_0 + blue_1 -> suspended_archives holds both; proxy has NO maintenance record!
    agg = ctx.aggregation_engine.aggregate([b0_id, b1_id], ctx)
    assert agg is not None
    agg_id = agg.aggregate_id
    maint_state_agg = ctx.maintenance_engine.get_state()
    assert agg_id not in maint_state_agg["records"]
    assert b0_id not in maint_state_agg["records"]
    assert b1_id not in maint_state_agg["records"]
    assert set(maint_state_agg["suspended_archives"][agg_id]["records"]) == {b0_id, b1_id}

    # Step while aggregated (no proxy failure) and checkpoint while aggregated.
    assert session.step() is False
    agg_bytes = session.engine.checkpoint()

    # Fresh restore while aggregated matches byte-for-byte.
    fresh_agg = _build_session(
        payload,
        variant_id="rem039-agg-fresh",
        enable_strategic_movement=False,
    )
    fresh_agg.context.aggregation_engine = AggregationEngine(
        config=agg_cfg,
        rng=fresh_agg.context.rng_manager.get_stream(ModuleId.CORE),
        event_bus=fresh_agg.context.event_bus,
    )
    fresh_agg.engine.restore(agg_bytes)
    assert fresh_agg.engine.checkpoint() == agg_bytes

    # Tampering archived constituent condition rejects atomically before mutation!
    bad_agg_state = copy.deepcopy(fresh_agg.engine.get_state())
    b1_first_eq = blue_1.equipment[0].equipment_id
    bad_agg_state["context"]["maintenance_engine"]["suspended_archives"][agg_id]["records"][
        b1_id
    ][b1_first_eq]["condition"] = 0.33
    with pytest.raises(ValueError, match="Archived maintenance condition|maintenance"):
        fresh_agg.engine.set_state(bad_agg_state)
    assert fresh_agg.engine.checkpoint() == agg_bytes

    # Apply heavy equipment degradation attrition (0.90 -> blue_1 condition drops to 0.10 <= 0.15)
    # and disaggregate!
    ctx.aggregation_engine.apply_aggregate_losses(
        agg_id,
        ctx,
        equipment_degradation_fraction=0.90,
    )
    restored_ids = ctx.aggregation_engine.disaggregate(agg_id, ctx)
    assert set(restored_ids) == {b0_id, b1_id}
    assert ctx.maintenance_engine.get_state()["suspended_archives"] == {}
    _assert_single_authority_bindings(session)

    # Verify blue_0 preserved its UNDER_REPAIR escrow and blue_1 transitioned to AWAITING_PARTS
    # with operational=False across live EquipmentItem, WeaponInstance, SensorInstance, and mobility!
    restored_b0 = next(u for u in ctx.units_by_side["blue"] if u.entity_id == b0_id)
    restored_b1 = next(u for u in ctx.units_by_side["blue"] if u.entity_id == b1_id)
    assert ctx.maintenance_engine.get_record(b0_id, prop_0.equipment_id).status is (
        MaintenanceStatus.UNDER_REPAIR
    )
    assert restored_b0.max_speed == 0.0
    for eq in restored_b1.equipment:
        rec = ctx.maintenance_engine.get_record(b1_id, eq.equipment_id)
        assert eq.condition == pytest.approx(0.10)
        assert eq.operational is False
        assert rec.status is MaintenanceStatus.AWAITING_PARTS
    for att in ctx.unit_weapons[b1_id]:
        assert att.weapon.can_fire(att.weapon.definition.compatible_ammo[0]) is False
    assert restored_b1.max_speed == 0.0

    # Post-disaggregation checkpoint + fresh restore continuation matches uninterrupted run byte-for-byte!
    post_disagg_bytes = session.engine.checkpoint()
    for _ in range(5):
        assert session.step() is False
    final_bytes = session.engine.checkpoint()

    # blue_0 completed its preserved repair and regained mobility!
    assert ctx.maintenance_engine.get_record(b0_id, prop_0.equipment_id).status is (
        MaintenanceStatus.OPERATIONAL
    )
    assert restored_b0.max_speed > 0.0

    resumed = _build_session(
        payload,
        variant_id="rem039-agg-resume",
        enable_strategic_movement=False,
    )
    resumed.context.aggregation_engine = AggregationEngine(
        config=agg_cfg,
        rng=resumed.context.rng_manager.get_stream(ModuleId.CORE),
        event_bus=resumed.context.event_bus,
    )
    resumed.engine.restore(post_disagg_bytes)
    _assert_single_authority_bindings(resumed)
    for _ in range(5):
        assert resumed.step() is False
    assert resumed.engine.checkpoint() == final_bytes


def test_engine_driven_auto_aggregation_coordinates_active_maintenance() -> None:
    """Automatic SimulationEngine aggregation cleanly suspends runtime-owned maintenance."""
    payload = _checkpoint_payload(blue_count=2, base_mtbf_hours=1e6)
    session = _build_session(
        payload,
        variant_id="rem039-auto-agg",
        enable_strategic_movement=False,
    )
    ctx = session.context
    ctx.aggregation_engine = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=ctx.rng_manager.get_stream(ModuleId.CORE),
        event_bus=ctx.event_bus,
    )
    assert session.step() is False
    assert len(ctx.aggregation_engine._aggregates) == 1
    agg_id = next(iter(ctx.aggregation_engine._aggregates))
    maint_state = ctx.maintenance_engine.get_state()
    assert agg_id not in maint_state["records"]
    assert set(maint_state["suspended_archives"][agg_id]["records"]) == {BLUE_0, BLUE_1}
    # Checkpoint while auto-aggregated validates strictly.
    assert len(session.engine.checkpoint()) > 0


def test_legacy_populated_maintenance_rejects_aggregation_fail_closed() -> None:
    """Non-runtime-owned MaintenanceEngine with synthetic records still fails closed on aggregate()."""
    payload = _checkpoint_payload(blue_count=2, maintenance_enabled=False)
    session = _build_session(
        payload,
        variant_id="rem039-agg-legacy",
        enable_strategic_movement=False,
    )
    ctx = session.context
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        min_units_to_aggregate=2,
        aggregation_distance_m=200_000.0,
    )
    ctx.aggregation_engine = AggregationEngine(
        config=agg_cfg,
        rng=ctx.rng_manager.get_stream(ModuleId.CORE),
        event_bus=ctx.event_bus,
    )
    assert ctx.maintenance_engine.runtime_owned is False
    ctx.maintenance_engine.register_equipment(BLUE_0, ["legacy_synthetic_item"])
    before = session.engine.checkpoint()

    with pytest.raises(ValueError, match="uncoordinated|maintenance_engine"):
        ctx.aggregation_engine.aggregate([BLUE_0, BLUE_1], ctx)
    assert session.engine.checkpoint() == before
