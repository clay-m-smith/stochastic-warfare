"""Production-path behavioral tests for Phase 126 / REM-039 maintenance lifecycle."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.core.rng import ModuleId
from stochastic_warfare.entities.equipment import EquipmentCategory
from stochastic_warfare.logistics.maintenance import MaintenanceStatus
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.movement_diagnostics import MovementReason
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
CLASS_IX = int(SupplyClass.CLASS_IX)
BLUE_UNIT = "blue_m1a2_0000"
RED_UNIT = "red_m1a2_0000"


def _item(supply_class: str, item_id: str, quantity: float) -> dict[str, Any]:
    return {
        "supply_class": supply_class,
        "item_id": item_id,
        "quantity": quantity,
    }


def _maintenance_payload(
    *,
    maintenance_enabled: bool = True,
    auto_repair: bool = True,
    base_mtbf_hours: float = 0.25,
    spare_parts_per_repair: float = 1.0,
    parts_wait_deadline_hours: float = 24.0,
    max_concurrent_repairs_per_unit: int = 1,
    blue_ground_spares: float = 4.0,
    blue_electronics_spares: float = 4.0,
    blue_max_spares: float = 8.0,
    depot_ground_spares: float = 10.0,
    depot_electronics_spares: float = 10.0,
    with_depot: bool = True,
    route_condition: float = 1.0,
    blue_position: list[float] | None = None,
    red_position: list[float] | None = None,
    tick_duration_seconds: float = 3600.0,
    update_interval_seconds: float = 3600.0,
    reinforcements: list[dict[str, Any]] | None = None,
    calibration_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = load_campaign_scenario_config(LOGISTICS_SCENARIO).model_dump(mode="python")
    payload["name"] = "Phase 126 Maintenance Lifecycle"
    payload["duration_hours"] = 96.0
    payload["tick_duration_seconds"] = tick_duration_seconds
    payload.pop("tick_resolution", None)
    payload["reinforcements"] = reinforcements or []
    payload["victory_conditions"] = [{"type": "time_expired"}]
    payload["deployment"] = {"mode": "manual"}
    payload["terrain"]["width_m"] = 60_000
    payload["terrain"]["height_m"] = 20_000
    payload["calibration_overrides"] = {
        "visibility_m": 10_000.0,
        **(calibration_overrides or {}),
    }

    blue_pos = blue_position or [2_000.0, 10_000.0, 0.0]
    red_pos = red_position or [50_000.0, 10_000.0, 0.0]
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
        side["depots"] = []
    payload["sides"][0]["units"] = [
        {"unit_type": "m1a2", "count": 1, "position": blue_pos},
    ]
    payload["sides"][1]["units"] = [
        {"unit_type": "m1a2", "count": 1, "position": red_pos},
    ]

    blue_initial: list[dict[str, Any]] = [_item("CLASS_I", "water_potable", 100.0)]
    blue_max: list[dict[str, Any]] = [_item("CLASS_I", "water_potable", 100.0)]
    if blue_max_spares > 0.0:
        blue_max.append(_item("CLASS_IX", "spare_parts_ground", blue_max_spares))
        blue_max.append(_item("CLASS_IX", "spare_parts_electronics", blue_max_spares))
        if blue_ground_spares > 0.0:
            blue_initial.append(_item("CLASS_IX", "spare_parts_ground", blue_ground_spares))
        if blue_electronics_spares > 0.0:
            blue_initial.append(
                _item("CLASS_IX", "spare_parts_electronics", blue_electronics_spares),
            )

    red_initial = [
        _item("CLASS_I", "water_potable", 100.0),
        _item("CLASS_IX", "spare_parts_ground", 8.0),
        _item("CLASS_IX", "spare_parts_electronics", 8.0),
    ]
    red_max = [
        _item("CLASS_I", "water_potable", 100.0),
        _item("CLASS_IX", "spare_parts_ground", 8.0),
        _item("CLASS_IX", "spare_parts_electronics", 8.0),
    ]

    routes: list[dict[str, Any]] = []
    if with_depot:
        depot_inv = [_item("CLASS_I", "water_potable", 5000.0)]
        if depot_ground_spares > 0.0:
            depot_inv.append(_item("CLASS_IX", "spare_parts_ground", depot_ground_spares))
        if depot_electronics_spares > 0.0:
            depot_inv.append(
                _item("CLASS_IX", "spare_parts_electronics", depot_electronics_spares),
            )
        payload["sides"][0]["depots"] = [
            {
                "depot_id": "blue_depot",
                "position": [500.0, 10_000.0],
                "depot_type": "DEPOT",
                "condition": 1.0,
                "capacity_tons": 500.0,
                "throughput_tons_per_hour": 100.0,
                "initial_inventory": depot_inv,
            },
        ]
        routes = [
            {
                "route_id": "blue_spares_route",
                "side": "blue",
                "depot_id": "blue_depot",
                "unit_types": ["m1a2"],
                "transport_mode": "ROAD",
                "transport_speed_kph": 40.0,
                "capacity_tons_per_hour": 100.0,
                "condition": route_condition,
            },
        ]

    payload["logistics"] = {
        "enabled": True,
        "update_interval_seconds": update_interval_seconds,
        "maintenance": {
            "enabled": maintenance_enabled,
            "auto_repair": auto_repair,
            "base_mtbf_hours": base_mtbf_hours,
            "spare_parts_per_repair": spare_parts_per_repair,
            "parts_wait_deadline_hours": parts_wait_deadline_hours,
            "max_concurrent_repairs_per_unit": max_concurrent_repairs_per_unit,
        },
        "unit_profiles": [
            {
                "side": "blue",
                "unit_type": "m1a2",
                "initial_inventory": blue_initial,
                "maximum_inventory": blue_max,
                "idle_consumption_per_hour": [],
            },
            {
                "side": "red",
                "unit_type": "m1a2",
                "initial_inventory": red_initial,
                "maximum_inventory": red_max,
                "idle_consumption_per_hour": [],
            },
        ],
        "route_templates": routes,
    }
    return payload


def _build_session(
    payload: dict[str, Any],
    *,
    variant_id: str = "rem039",
    seed: int = 126,
    enable_maintenance: bool = True,
    enable_supply_network: bool = True,
    enable_strategic_movement: bool = False,
    record_events: bool = True,
    max_ticks: int = 100,
) -> RuntimeSession:
    config = CampaignScenarioConfig.model_validate(payload)
    prepared = SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        [AnalysisVariant(variant_id=variant_id)],
    )
    session = prepared.build(
        variant_id,
        seed=seed,
        max_ticks=max_ticks,
        record_events=record_events,
        campaign_config=CampaignConfig(
            enable_maintenance=enable_maintenance,
            enable_supply_network=enable_supply_network,
            enable_strategic_movement=enable_strategic_movement,
        ),
        strict_mode=True,
    )
    if session.recorder is not None:
        session.recorder.start()
    return session


def test_automatic_registration_and_enabled_vs_disabled_controls() -> None:
    """Runtime loadouts register automatically; disabled control preserves state and RNG."""
    enabled_session = _build_session(
        _maintenance_payload(maintenance_enabled=True, base_mtbf_hours=0.2),
        variant_id="rem039-enabled",
        enable_maintenance=True,
    )
    disabled_session = _build_session(
        _maintenance_payload(maintenance_enabled=True, base_mtbf_hours=0.2),
        variant_id="rem039-disabled",
        enable_maintenance=False,
    )

    blue = enabled_session.context.units_by_side["blue"][0]
    maint = enabled_session.context.maintenance_engine
    assert maint is not None
    assert maint.runtime_owned is True
    for equip in blue.equipment:
        rec = maint.get_record(blue.entity_id, equip.equipment_id)
        assert rec.status is MaintenanceStatus.OPERATIONAL
        assert rec.condition == pytest.approx(equip.condition)
        assert rec.operational is True

    # Manual synthetic registration and literal parts calls must fail closed.
    with pytest.raises(ValueError, match="runtime-owned|synthetic"):
        maint.register_equipment(blue.entity_id, ["fake-eq-01"])
    with pytest.raises(ValueError, match="literal|StockpileManager"):
        maint.start_repair(blue.entity_id, blue.equipment[0].equipment_id, spare_parts_available=1.0)

    rng_before_disabled = copy.deepcopy(
        disabled_session.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value],
    )
    rng_before_enabled = copy.deepcopy(
        enabled_session.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value],
    )

    assert enabled_session.step() is False
    assert disabled_session.step() is False

    # Disabled control drew zero LOGISTICS RNG and broke nothing.
    assert (
        disabled_session.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value]
        == rng_before_disabled
    )
    assert all(
        disabled_session.context.maintenance_engine.get_record(
            BLUE_UNIT,
            equip.equipment_id,
        ).status
        is MaintenanceStatus.OPERATIONAL
        for equip in disabled_session.context.units_by_side["blue"][0].equipment
    )
    # Enabled run drew LOGISTICS RNG and experienced breakdowns.
    assert (
        enabled_session.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value]
        != rng_before_enabled
    )
    assert any(
        maint.get_record(BLUE_UNIT, equip.equipment_id).status
        is not MaintenanceStatus.OPERATIONAL
        for equip in blue.equipment
    )


def test_parts_available_vs_unavailable_drives_class_ix_and_mobility_capability() -> None:
    """Deadlined propulsion halts movement until real Class IX spares complete repair."""
    available_session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,  # isolate diagnosed propulsion fault deterministically
            blue_ground_spares=2.0,
            blue_electronics_spares=2.0,
            with_depot=False,
            tick_duration_seconds=3600.0,
            calibration_overrides={"defensive_sides": ["red"]},
        ),
        variant_id="rem039-avail",
        enable_strategic_movement=True,
    )
    unavailable_session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            blue_ground_spares=0.0,
            blue_electronics_spares=0.0,
            with_depot=False,
            tick_duration_seconds=3600.0,
            calibration_overrides={"defensive_sides": ["red"]},
        ),
        variant_id="rem039-unavail",
        enable_strategic_movement=True,
    )

    for session in (available_session, unavailable_session):
        blue = session.context.units_by_side["blue"][0]
        propulsion = next(
            e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION
        )
        propulsion.condition = 0.0
        propulsion.operational = False

    avail_blue = available_session.context.units_by_side["blue"][0]
    unavail_blue = unavailable_session.context.units_by_side["blue"][0]
    start_x_avail = avail_blue.position.easting
    start_x_unavail = unavail_blue.position.easting

    # Tick 1 (1h): diagnosis detects propulsion fault.
    # Available session reserves 1.0 spare_parts_ground and enters UNDER_REPAIR (halted).
    # Unavailable session stays AWAITING_PARTS with 0 spares consumed (halted).
    assert available_session.step() is False
    assert unavailable_session.step() is False

    prop_id = next(
        e.equipment_id
        for e in avail_blue.equipment
        if e.category is EquipmentCategory.PROPULSION
    )
    assert (
        available_session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.UNDER_REPAIR
    )
    assert (
        available_session.context.stockpile_manager.get_unit_spares_available(
            BLUE_UNIT,
            "spare_parts_ground",
        )
        == pytest.approx(1.0)
    )
    assert avail_blue.max_speed == 0.0
    assert avail_blue.position.easting == pytest.approx(start_x_avail)
    assert (
        available_session.context.movement_diagnostics.get_unit(BLUE_UNIT).reason_count(
            MovementReason.RESOURCE_BLOCKED,
        )
        > 0
    )

    assert (
        unavailable_session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.AWAITING_PARTS
    )
    assert unavail_blue.max_speed == 0.0
    assert unavail_blue.position.easting == pytest.approx(start_x_unavail)

    # Advance 4 more hours (repair_time_hours=4.0) + 1 movement tick:
    # Available unit finishes repair and advances eastward; unavailable unit remains halted.
    for _ in range(5):
        assert available_session.step() is False
        assert unavailable_session.step() is False

    assert (
        available_session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.OPERATIONAL
    )
    assert avail_blue.max_speed > 0.0
    assert avail_blue.position.easting > start_x_avail + 1_000.0

    assert (
        unavailable_session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.AWAITING_PARTS
    )
    assert unavail_blue.max_speed == 0.0
    assert unavail_blue.position.easting == pytest.approx(start_x_unavail)


def test_split_brain_maintenance_checkpoint_rejects_atomically() -> None:
    """Tampering with maintenance condition vs live equipment rejects before mutation."""
    session = _build_session(
        _maintenance_payload(base_mtbf_hours=0.2),
        variant_id="rem039-tamper",
    )
    assert session.step() is False
    valid_bytes = session.engine.checkpoint()
    corrupted = copy.deepcopy(session.engine.get_state())
    first_eq = session.context.units_by_side["blue"][0].equipment[0].equipment_id
    corrupted["context"]["maintenance_engine"]["records"][BLUE_UNIT][first_eq]["condition"] = 0.42

    with pytest.raises(ValueError, match="condition|equipment|maintenance"):
        session.engine.set_state(corrupted)
    assert session.engine.checkpoint() == valid_bytes


def test_depot_class_ix_resupply_vs_severed_route_and_empty_depot() -> None:
    """Reachable depot Class IX delivers real spares to repair; severed/empty depot cannot."""
    # Control A: 0 organic spares, healthy depot (10 kits) + intact route (condition=1.0).
    resupplied = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            blue_ground_spares=0.0,
            blue_electronics_spares=0.0,
            depot_ground_spares=10.0,
            with_depot=True,
            route_condition=1.0,
            calibration_overrides={"defensive_sides": ["red"]},
        ),
        variant_id="rem039-depot-ok",
        enable_strategic_movement=True,
    )
    # Control B: 0 organic spares, healthy depot (10 kits) + severed route (condition=0.0).
    severed = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            blue_ground_spares=0.0,
            blue_electronics_spares=0.0,
            depot_ground_spares=10.0,
            with_depot=True,
            route_condition=0.0,
            calibration_overrides={"defensive_sides": ["red"]},
        ),
        variant_id="rem039-depot-cut",
        enable_strategic_movement=True,
    )
    # Control C: 0 organic spares, empty depot (0 kits) + intact route (condition=1.0).
    empty_depot = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            blue_ground_spares=0.0,
            blue_electronics_spares=0.0,
            depot_ground_spares=0.0,
            with_depot=True,
            route_condition=1.0,
            calibration_overrides={"defensive_sides": ["red"]},
        ),
        variant_id="rem039-depot-empty",
        enable_strategic_movement=True,
    )

    for session in (resupplied, severed, empty_depot):
        blue = session.context.units_by_side["blue"][0]
        prop = next(e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION)
        prop.condition = 0.0
        prop.operational = False

    prop_id = next(
        e.equipment_id
        for e in resupplied.context.units_by_side["blue"][0].equipment
        if e.category is EquipmentCategory.PROPULSION
    )

    # Tick 1: Maintenance runs before depot delivery -> resupplied emits awaiting_depot_resupply
    # while LogisticsRuntime delivers real Class IX kits (depot stock drops below 10.0!);
    # severed & empty-depot controls emit insufficient_class_ix_spares and cannot fabricate kits.
    for session in (resupplied, severed, empty_depot):
        assert session.step() is False

    depot_after_ok = (
        resupplied.context.stockpile_manager.get_depot("blue_depot")
        .inventory.available(SupplyClass.CLASS_IX, "spare_parts_ground")
    )
    depot_after_cut = (
        severed.context.stockpile_manager.get_depot("blue_depot")
        .inventory.available(SupplyClass.CLASS_IX, "spare_parts_ground")
    )
    assert depot_after_ok < 10.0
    assert depot_after_cut == pytest.approx(10.0)

    ok_failures = [
        ev for ev in resupplied.recorder.events if ev.event_type == "MaintenanceFailedEvent"
    ]
    assert len(ok_failures) == 1
    assert ok_failures[0].data["reason"] == "awaiting_depot_resupply"
    assert ok_failures[0].data["reachable_depot_stock"] == pytest.approx(10.0)

    # Tick 2: Resupplied unit now has depot-delivered Class IX on hand -> automatically starts repair!
    for session in (resupplied, severed, empty_depot):
        assert session.step() is False

    assert (
        resupplied.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.UNDER_REPAIR
    )
    assert (
        severed.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.AWAITING_PARTS
    )
    assert (
        empty_depot.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status
        is MaintenanceStatus.AWAITING_PARTS
    )
    severed_failures = [
        ev for ev in severed.recorder.events if ev.event_type == "MaintenanceFailedEvent"
    ]
    assert len(severed_failures) == 1
    assert severed_failures[0].data["reason"] == "insufficient_class_ix_spares"
    assert severed_failures[0].data["reachable_depot_stock"] == pytest.approx(0.0)

    # Advance 5 more hours: resupplied unit completes repair and advances eastward;
    # severed and empty-depot controls remain halted at 2000 m.
    for _ in range(5):
        assert resupplied.step() is False
        assert severed.step() is False
        assert empty_depot.step() is False

    assert resupplied.context.units_by_side["blue"][0].max_speed > 0.0
    assert resupplied.context.units_by_side["blue"][0].position.easting > 3_000.0
    assert severed.context.units_by_side["blue"][0].max_speed == 0.0
    assert severed.context.units_by_side["blue"][0].position.easting == pytest.approx(2_000.0)
    assert empty_depot.context.units_by_side["blue"][0].max_speed == 0.0
    assert empty_depot.context.units_by_side["blue"][0].position.easting == pytest.approx(2_000.0)


def test_weapon_and_sensor_capability_gates_and_electronics_spares_isolation() -> None:
    """Deadlined weapons cannot fire until repaired; electronics cannot use ground spares."""
    # 1. Weapon combat capability proof via production BattleManager/SimulationEngine!
    # Both sides start with deadlined weapons at 1,500 m; Blue has Class IX ground spares
    # while Red has 0 ground spares so Blue repairs and fires while Red cannot!
    combat_payload = _maintenance_payload(
        base_mtbf_hours=1e6,
        blue_ground_spares=4.0,
        blue_electronics_spares=0.0,
        with_depot=False,
        blue_position=[10_000.0, 10_000.0, 0.0],
        red_position=[11_500.0, 10_000.0, 0.0],
        tick_duration_seconds=3600.0,
        calibration_overrides={
            "defensive_sides": ["blue", "red"],
        },
    )
    # Remove Red's ground spares so Red's deadlined weapons stay unable to fire.
    combat_payload["logistics"]["unit_profiles"][1]["initial_inventory"] = [
        _item("CLASS_I", "water_potable", 100.0),
    ]
    combat_session = _build_session(
        combat_payload,
        variant_id="rem039-combat",
        enable_strategic_movement=False,
    )
    blue = combat_session.context.units_by_side["blue"][0]
    red = combat_session.context.units_by_side["red"][0]
    blue_weapons = combat_session.context.unit_weapons[BLUE_UNIT]
    red_weapons = combat_session.context.unit_weapons[RED_UNIT]
    assert len(blue_weapons) >= 1
    for unit in (blue, red):
        for eq in unit.equipment:
            if eq.category is EquipmentCategory.WEAPON:
                eq.condition = 0.0
                eq.operational = False

    # Single authority: every WeaponInstance bound to broken weapons immediately reports can_fire() == False.
    assert all(
        not att.weapon.can_fire(att.weapon.definition.compatible_ammo[0])
        for att in blue_weapons
    )
    assert all(
        not att.weapon.can_fire(att.weapon.definition.compatible_ammo[0])
        for att in red_weapons
    )

    # Ticks 1..4 (4h repair in progress): neither side fires a single shot!
    for _ in range(4):
        assert combat_session.step() is False
    shots_during_repair = [
        ev
        for ev in combat_session.recorder.events
        if ev.event_type == "EngagementEvent"
    ]
    assert len(shots_during_repair) == 0
    assert all(
        not att.weapon.can_fire(att.weapon.definition.compatible_ammo[0])
        for att in blue_weapons
    )

    # Step 2 more hours: Blue finishes its 4h repair and fires; Red (0 spares) never fires!
    for _ in range(2):
        assert combat_session.step() is False

    assert any(
        att.weapon.can_fire(att.weapon.definition.compatible_ammo[0])
        for att in blue_weapons
    )
    assert all(
        not att.weapon.can_fire(att.weapon.definition.compatible_ammo[0])
        for att in red_weapons
    )
    blue_shots_after_repair = [
        ev
        for ev in combat_session.recorder.events
        if ev.event_type == "EngagementEvent" and ev.data.get("attacker_id") == BLUE_UNIT
    ]
    red_shots_total = [
        ev
        for ev in combat_session.recorder.events
        if ev.event_type == "EngagementEvent" and ev.data.get("attacker_id") == RED_UNIT
    ]
    assert len(blue_shots_after_repair) > 0
    assert len(red_shots_total) == 0

    # 2. Sensor / Electronics isolation proof: ground spares CANNOT repair a sensor!
    no_elec_session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            blue_ground_spares=8.0,
            blue_electronics_spares=0.0,
            with_depot=False,
        ),
        variant_id="rem039-no-elec",
    )
    with_elec_session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            blue_ground_spares=8.0,
            blue_electronics_spares=2.0,
            with_depot=False,
        ),
        variant_id="rem039-with-elec",
    )
    for session in (no_elec_session, with_elec_session):
        u = session.context.units_by_side["blue"][0]
        sns_eq = next(e for e in u.equipment if e.category is EquipmentCategory.SENSOR)
        sns_eq.condition = 0.0
        sns_eq.operational = False

    sns_id = next(
        e.equipment_id
        for e in no_elec_session.context.units_by_side["blue"][0].equipment
        if e.category is EquipmentCategory.SENSOR
    )
    for _ in range(5):
        assert no_elec_session.step() is False
        assert with_elec_session.step() is False

    # Ground spares stayed untouched (8.0) in both sessions!
    assert no_elec_session.context.stockpile_manager.get_unit_spares_available(
        BLUE_UNIT, "spare_parts_ground",
    ) == pytest.approx(8.0)
    assert with_elec_session.context.stockpile_manager.get_unit_spares_available(
        BLUE_UNIT, "spare_parts_ground",
    ) == pytest.approx(8.0)
    # Without electronics spares, sensor remains deadlined (operational=False);
    # with electronics spares, 1.0 kit is consumed and sensor recovers operational=True!
    assert (
        no_elec_session.context.maintenance_engine.get_record(BLUE_UNIT, sns_id).status
        is MaintenanceStatus.AWAITING_PARTS
    )
    assert no_elec_session.context.unit_sensors[BLUE_UNIT][0].operational is False
    assert (
        with_elec_session.context.maintenance_engine.get_record(BLUE_UNIT, sns_id).status
        is MaintenanceStatus.OPERATIONAL
    )
    assert with_elec_session.context.unit_sensors[BLUE_UNIT][0].operational is True
    assert with_elec_session.context.stockpile_manager.get_unit_spares_available(
        BLUE_UNIT, "spare_parts_electronics",
    ) == pytest.approx(1.0)


def test_doctrinal_repair_priority_order_under_concurrency_cap() -> None:
    """FM 4-30.31 / AR 750-1 priority: MOBILITY/FIREPOWER -> SENSING/C2 -> PROTECTION -> PMCS."""
    session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            max_concurrent_repairs_per_unit=1,
            blue_ground_spares=6.0,
            blue_electronics_spares=6.0,
            with_depot=False,
        ),
        variant_id="rem039-priority",
    )
    blue = session.context.units_by_side["blue"][0]
    maint = session.context.maintenance_engine
    prop = next(e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION)
    sns = next(e for e in blue.equipment if e.category is EquipmentCategory.SENSOR)
    prot = next(e for e in blue.equipment if e.category is EquipmentCategory.PROTECTION)
    wpn = next(e for e in blue.equipment if e.category is EquipmentCategory.WEAPON)

    # Fault propulsion (PRIORITY_1), sensor (PRIORITY_2), protection (PRIORITY_3);
    # set weapon MAINTENANCE_DUE (PRIORITY_4) despite its lower equipment_id!
    prop.condition = 0.0
    prop.operational = False
    sns.condition = 0.0
    sns.operational = False
    prot.condition = 0.0
    prot.operational = False
    wpn_rec = maint.get_record(BLUE_UNIT, wpn.equipment_id)
    wpn_rec.hours_since_maintenance = wpn_rec.maintenance_due_hours

    # Step 18 ticks (4 sequential 4h repairs).
    for _ in range(18):
        assert session.step() is False

    started_order = [
        ev.data["equipment_id"]
        for ev in session.recorder.events
        if ev.event_type == "MaintenanceStartedEvent" and ev.data["unit_id"] == BLUE_UNIT
    ]
    assert started_order[:4] == [
        prop.equipment_id,
        sns.equipment_id,
        prot.equipment_id,
        wpn.equipment_id,
    ]


def test_cancellation_on_rout_returns_parts_and_destruction_forfeits_parts() -> None:
    """Routing cancels active repair and returns unused Class IX; destruction forfeits it."""
    from stochastic_warfare.entities.base import UnitStatus

    payload = _maintenance_payload(
        base_mtbf_hours=1e6,
        blue_ground_spares=4.0,
        blue_electronics_spares=4.0,
        with_depot=False,
    )
    rout_session = _build_session(payload, variant_id="rem039-rout")
    dest_session = _build_session(payload, variant_id="rem039-dest")

    prop_id = ""
    for session in (rout_session, dest_session):
        blue = session.context.units_by_side["blue"][0]
        prop = next(e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION)
        prop_id = prop.equipment_id
        prop.condition = 0.0
        prop.operational = False
        assert session.step() is False
        assert session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status is (
            MaintenanceStatus.UNDER_REPAIR
        )
        assert session.context.stockpile_manager.get_unit_spares_available(
            BLUE_UNIT, "spare_parts_ground",
        ) == pytest.approx(3.0)

    # Interrupt A: unit routes -> repair cancelled, 1.0 kit returned (balance back to 4.0).
    rout_session.context.units_by_side["blue"][0].status = UnitStatus.ROUTING
    assert rout_session.step() is False
    assert rout_session.context.stockpile_manager.get_unit_spares_available(
        BLUE_UNIT, "spare_parts_ground",
    ) == pytest.approx(4.0)
    assert rout_session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status is (
        MaintenanceStatus.AWAITING_PARTS
    )
    rout_cancel = [
        ev for ev in rout_session.recorder.events if ev.event_type == "MaintenanceCancelledEvent"
    ]
    assert len(rout_cancel) == 1
    assert rout_cancel[0].data["reason"] == "unit_routing"
    assert rout_cancel[0].data["spares_returned"] == pytest.approx(1.0)
    assert rout_cancel[0].data["spares_forfeited"] == pytest.approx(0.0)

    # Interrupt B: unit destroyed -> repair cancelled, 1.0 kit forfeited (balance stays 3.0), DEADLINE.
    dest_session.context.units_by_side["blue"][0].status = UnitStatus.DESTROYED
    assert dest_session.step() is False
    assert dest_session.context.stockpile_manager.get_unit_spares_available(
        BLUE_UNIT, "spare_parts_ground",
    ) == pytest.approx(3.0)
    assert dest_session.context.maintenance_engine.get_record(BLUE_UNIT, prop_id).status is (
        MaintenanceStatus.DEADLINE
    )
    dest_cancel = [
        ev for ev in dest_session.recorder.events if ev.event_type == "MaintenanceCancelledEvent"
    ]
    assert len(dest_cancel) == 1
    assert dest_cancel[0].data["reason"] == "unit_destroyed"
    assert dest_cancel[0].data["spares_returned"] == pytest.approx(0.0)
    assert dest_cancel[0].data["spares_forfeited"] == pytest.approx(1.0)


def test_parts_wait_deadline_escalation_to_deadline() -> None:
    """Unrelieved AWAITING_PARTS escalates to DEADLINE after parts_wait_deadline_hours."""
    session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=1e6,
            parts_wait_deadline_hours=3.0,
            blue_ground_spares=0.0,
            blue_electronics_spares=0.0,
            with_depot=False,
        ),
        variant_id="rem039-deadline",
    )
    blue = session.context.units_by_side["blue"][0]
    prop = next(e for e in blue.equipment if e.category is EquipmentCategory.PROPULSION)
    prop.condition = 0.0
    prop.operational = False

    # Tick 1 (t=1h): fault detected -> AWAITING_PARTS + initial shortage event.
    assert session.step() is False
    rec = session.context.maintenance_engine.get_record(BLUE_UNIT, prop.equipment_id)
    assert rec.status is MaintenanceStatus.AWAITING_PARTS

    # Ticks 2..4 (t=2h, 3h, 4h): at t=4h, elapsed wait = 3.0h >= parts_wait_deadline_hours -> DEADLINE!
    for _ in range(3):
        assert session.step() is False
    assert rec.status is MaintenanceStatus.DEADLINE
    failed_reasons = [
        ev.data["reason"]
        for ev in session.recorder.events
        if ev.event_type == "MaintenanceFailedEvent" and ev.data["equipment_id"] == prop.equipment_id
    ]
    assert "insufficient_class_ix_spares" in failed_reasons
    assert "parts_wait_deadline_exceeded" in failed_reasons


def test_dynamic_reinforcement_auto_registers_and_repairs_from_class_ix() -> None:
    """Arriving dynamic reinforcements register live equipment and repair via Class IX."""
    payload = _maintenance_payload(
        base_mtbf_hours=1e6,
        blue_ground_spares=4.0,
        blue_electronics_spares=4.0,
        with_depot=False,
        reinforcements=[
            {
                "side": "blue",
                "arrival_time_s": 3600.0,
                "units": [{"unit_type": "m1a2", "count": 1}],
                "position": [2_500.0, 10_000.0],
            },
        ],
    )
    session = _build_session(payload, variant_id="rem039-reinf")
    assert len(session.context.units_by_side["blue"]) == 1

    # Step 2 ticks so reinforcement arrives at t=3600s and auto-registers into MaintenanceEngine.
    assert session.step() is False
    assert session.step() is False
    blue_units = session.context.units_by_side["blue"]
    assert len(blue_units) == 2
    reinf_unit = next(u for u in blue_units if u.entity_id != BLUE_UNIT)

    maint = session.context.maintenance_engine
    for eq in reinf_unit.equipment:
        rec = maint.get_record(reinf_unit.entity_id, eq.equipment_id)
        assert rec.bound_equipment is eq
        assert rec.status is MaintenanceStatus.OPERATIONAL

    # Degrade reinforcement propulsion -> repairs automatically from its own Class IX profile!
    prop = next(e for e in reinf_unit.equipment if e.category is EquipmentCategory.PROPULSION)
    prop.condition = 0.0
    prop.operational = False
    assert session.step() is False
    assert maint.get_record(reinf_unit.entity_id, prop.equipment_id).status is (
        MaintenanceStatus.UNDER_REPAIR
    )
    assert session.context.stockpile_manager.get_unit_spares_available(
        reinf_unit.entity_id, "spare_parts_ground",
    ) == pytest.approx(3.0)

    # v119 checkpoint/restore roundtrip with arrived reinforcement mid-repair succeeds cleanly.
    ckpt_bytes = session.engine.checkpoint()
    fresh = _build_session(payload, variant_id="rem039-reinf-fresh")
    fresh.engine.restore(ckpt_bytes)
    assert fresh.engine.checkpoint() == ckpt_bytes


def test_recorder_and_fastapi_events_endpoint_expose_maintenance_events(
    tmp_path: Path,
) -> None:
    """SimulationRecorder and FastAPI GET /api/runs/{id}/events expose all maintenance events."""
    import asyncio
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.database import Database
    from api.dependencies import get_db
    from api.routers.runs import router as runs_router
    from api.schemas import EventItem
    from stochastic_warfare.tools.serializers import serialize_to_dict

    session = _build_session(
        _maintenance_payload(
            base_mtbf_hours=0.2,
            max_concurrent_repairs_per_unit=2,
            blue_ground_spares=2.0,
            blue_electronics_spares=0.0,
            with_depot=False,
        ),
        variant_id="rem039-api-events",
    )
    # Also fault blue's sensor so MaintenanceFailedEvent (missing electronics spares)
    # fires alongside stochastic breakdowns, started, and completed repairs.
    sns_eq = next(
        e
        for e in session.context.units_by_side["blue"][0].equipment
        if e.category is EquipmentCategory.SENSOR
    )
    sns_eq.condition = 0.0
    sns_eq.operational = False
    for _ in range(6):
        assert session.step() is False

    serialized_events = [serialize_to_dict(ev) for ev in session.recorder.events]
    observed_types = {ev["event_type"] for ev in serialized_events}
    assert "EquipmentBreakdownEvent" in observed_types
    assert "MaintenanceStartedEvent" in observed_types
    assert "MaintenanceCompletedEvent" in observed_types
    assert "MaintenanceFailedEvent" in observed_types
    for ev in serialized_events:
        validated = EventItem.model_validate(ev)
        assert validated.event_type == ev["event_type"]

    # Serve through the real FastAPI runs router backed by a temp SQLite Database.
    db_path = tmp_path / "rem039_events.db"
    db = Database(db_path)

    async def _seed_db() -> None:
        await db.initialize()
        await db.create_run(
            "run-rem039",
            "Phase 126 Maintenance",
            str(LOGISTICS_SCENARIO),
            seed=126,
            max_ticks=100,
        )
        await db.update_run_status(
            "run-rem039",
            "completed",
            events_json=json.dumps(serialized_events),
        )

    asyncio.run(_seed_db())

    app = FastAPI()
    app.include_router(runs_router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            for ev_type in (
                "EquipmentBreakdownEvent",
                "MaintenanceStartedEvent",
                "MaintenanceCompletedEvent",
                "MaintenanceFailedEvent",
            ):
                resp = client.get(
                    f"/api/runs/run-rem039/events?event_type={ev_type}&limit=50",
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["total"] >= 1
                assert all(item["event_type"] == ev_type for item in body["events"])
    finally:
        asyncio.run(db.close())
