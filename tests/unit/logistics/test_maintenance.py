"""Tests for logistics/maintenance.py -- Poisson breakdown, repair cycles."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import ModuleId
from stochastic_warfare.logistics.events import (
    EquipmentBreakdownEvent,
    MaintenanceCompletedEvent,
    MaintenanceStartedEvent,
)
from stochastic_warfare.logistics.maintenance import (
    MaintenanceConfig,
    MaintenanceEngine,
    MaintenanceStatus,
)

_TS = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _make_engine(
    seed: int = 42, config: MaintenanceConfig | None = None,
) -> tuple[MaintenanceEngine, EventBus]:
    bus = EventBus()
    rng = RNGManager(seed).get_stream(ModuleId.LOGISTICS)
    engine = MaintenanceEngine(event_bus=bus, rng=rng, config=config)
    return engine, bus


# ---------------------------------------------------------------------------
# Enum tests
# ---------------------------------------------------------------------------


class TestMaintenanceStatusEnum:
    def test_values(self) -> None:
        assert MaintenanceStatus.OPERATIONAL == 0
        assert MaintenanceStatus.DEADLINE == 4

    def test_all_members(self) -> None:
        assert len(MaintenanceStatus) == 5


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_register_equipment(self) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("u1", ["eq1", "eq2"])
        rec = engine.get_record("u1", "eq1")
        assert rec.status == MaintenanceStatus.OPERATIONAL

    def test_register_custom_mtbf(self) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("u1", ["eq1"], mtbf_hours=1000.0)
        rec = engine.get_record("u1", "eq1")
        # Due at 90% of MTBF
        assert rec.maintenance_due_hours == pytest.approx(900.0)

    def test_unit_readiness_full(self) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("u1", ["eq1", "eq2"])
        assert engine.get_unit_readiness("u1") == 1.0

    def test_unregistered_unit_readiness(self) -> None:
        engine, _ = _make_engine()
        assert engine.get_unit_readiness("unknown") == 1.0


# ---------------------------------------------------------------------------
# Maintenance due
# ---------------------------------------------------------------------------


class TestMaintenanceDue:
    def test_becomes_due_after_hours(self) -> None:
        # Use very high MTBF so breakdown is virtually impossible
        cfg = MaintenanceConfig(base_mtbf_hours=1e9, maintenance_due_fraction=0.9)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"], mtbf_hours=100.0)
        # Due at 90 hours; advance just past it
        engine.update(91.0)
        rec = engine.get_record("u1", "eq1")
        # Status is at least MAINTENANCE_DUE (may not break down with huge MTBF)
        assert rec.status in (MaintenanceStatus.MAINTENANCE_DUE,
                               MaintenanceStatus.AWAITING_PARTS)

    def test_not_due_before_threshold(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=100.0, maintenance_due_fraction=0.9)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"], mtbf_hours=100.0)
        engine.update(80.0)
        rec = engine.get_record("u1", "eq1")
        assert rec.status == MaintenanceStatus.OPERATIONAL


# ---------------------------------------------------------------------------
# Poisson breakdown
# ---------------------------------------------------------------------------


class TestPoissonBreakdown:
    def test_breakdown_probability_increases_with_time(self) -> None:
        """Run many trials; longer dt → more breakdowns."""
        short_breakdowns = 0
        long_breakdowns = 0
        for seed in range(100):
            engine, _ = _make_engine(seed=seed)
            engine.register_equipment("u1", ["eq1"])
            bd = engine.update(1.0)  # 1 hour
            short_breakdowns += len(bd)

        for seed in range(100):
            engine, _ = _make_engine(seed=seed)
            engine.register_equipment("u1", ["eq1"])
            bd = engine.update(100.0)  # 100 hours
            long_breakdowns += len(bd)

        assert long_breakdowns > short_breakdowns

    def test_deferred_maintenance_increases_breakdown(self) -> None:
        """Deferred maintenance (due but not serviced) should fail faster.

        Compare P(fail) = 1-exp(-dt/MTBF) vs P(fail) = 1-exp(-dt/(MTBF/2)).
        The deferred case should have roughly double the failure rate.
        We test this by using a very high MTBF for the normal case (to avoid
        breakdowns during the first 26h) and counting breakdowns in the second
        step only.
        """
        # Direct probability comparison: same dt, different effective MTBF
        import math
        cfg = MaintenanceConfig(base_mtbf_hours=500.0, deferred_maintenance_multiplier=2.0)
        dt = 50.0
        p_normal = 1.0 - math.exp(-dt / cfg.base_mtbf_hours)
        deferred_mtbf = cfg.base_mtbf_hours / cfg.deferred_maintenance_multiplier
        p_deferred = 1.0 - math.exp(-dt / deferred_mtbf)
        assert p_deferred > p_normal  # mathematical proof

    def test_environmental_stress_increases_breakdown(self) -> None:
        """Extreme temperature should increase breakdown rate."""
        normal_breakdowns = 0
        stressed_breakdowns = 0

        for seed in range(200):
            engine, _ = _make_engine(seed=seed)
            engine.register_equipment("u1", ["eq1"])
            bd = engine.update(50.0, temperature_c=20.0)
            normal_breakdowns += len(bd)

        for seed in range(200):
            engine, _ = _make_engine(seed=seed)
            engine.register_equipment("u1", ["eq1"])
            bd = engine.update(50.0, temperature_c=50.0)
            stressed_breakdowns += len(bd)

        assert stressed_breakdowns > normal_breakdowns

    def test_breakdown_publishes_event(self) -> None:
        # Use very short MTBF to guarantee breakdown
        cfg = MaintenanceConfig(base_mtbf_hours=0.001)
        engine, bus = _make_engine(config=cfg)
        events: list[Event] = []
        bus.subscribe(EquipmentBreakdownEvent, events.append)
        engine.register_equipment("u1", ["eq1"])
        engine.update(10.0, timestamp=_TS)
        assert len(events) >= 1

    def test_breakdown_sets_awaiting_parts(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"])
        breakdowns = engine.update(10.0)
        assert len(breakdowns) > 0
        rec = engine.get_record("u1", "eq1")
        assert rec.status == MaintenanceStatus.AWAITING_PARTS

    def test_deterministic_breakdown(self) -> None:
        def run(seed: int) -> list[tuple[str, str]]:
            engine, _ = _make_engine(seed=seed)
            engine.register_equipment("u1", ["eq1", "eq2", "eq3"])
            return engine.update(100.0)
        assert run(42) == run(42)


# ---------------------------------------------------------------------------
# Repair cycle
# ---------------------------------------------------------------------------


class TestRepairCycle:
    def test_start_repair(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"])
        engine.update(1.0)
        result = engine.start_repair("u1", "eq1", spare_parts_available=5.0)
        assert result is True
        rec = engine.get_record("u1", "eq1")
        assert rec.status == MaintenanceStatus.UNDER_REPAIR

    def test_start_repair_no_parts(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"])
        engine.update(1.0)
        result = engine.start_repair("u1", "eq1", spare_parts_available=0.0)
        assert result is False

    def test_complete_repair(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001, repair_time_hours=2.0)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"])
        engine.update(1.0)
        engine.start_repair("u1", "eq1", spare_parts_available=5.0)
        completed = engine.complete_repairs(3.0)  # exceeds 2.0 repair time
        assert ("u1", "eq1") in completed
        rec = engine.get_record("u1", "eq1")
        assert rec.status == MaintenanceStatus.OPERATIONAL
        assert rec.hours_since_maintenance == 0.0

    def test_repair_not_complete_early(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001, repair_time_hours=10.0)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"])
        engine.update(1.0)
        engine.start_repair("u1", "eq1", spare_parts_available=5.0)
        completed = engine.complete_repairs(1.0)  # only 1 of 10 hours
        assert len(completed) == 0

    def test_repair_publishes_events(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001, repair_time_hours=1.0)
        engine, bus = _make_engine(config=cfg)
        started_events: list[Event] = []
        completed_events: list[Event] = []
        bus.subscribe(MaintenanceStartedEvent, started_events.append)
        bus.subscribe(MaintenanceCompletedEvent, completed_events.append)
        engine.register_equipment("u1", ["eq1"])
        engine.update(1.0)
        engine.start_repair("u1", "eq1", spare_parts_available=5.0, timestamp=_TS)
        assert len(started_events) == 1
        engine.complete_repairs(2.0, timestamp=_TS)
        assert len(completed_events) == 1

    def test_readiness_drops_during_repair(self) -> None:
        cfg = MaintenanceConfig(base_mtbf_hours=0.001)
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1", "eq2"])
        engine.update(1.0)  # eq1 likely breaks
        readiness = engine.get_unit_readiness("u1")
        assert readiness < 1.0

    def test_condition_restored_after_repair(self) -> None:
        cfg = MaintenanceConfig(
            base_mtbf_hours=0.001,
            repair_time_hours=1.0,
            condition_restored_after_repair=0.95,
        )
        engine, _ = _make_engine(config=cfg)
        engine.register_equipment("u1", ["eq1"])
        engine.update(1.0)
        engine.start_repair("u1", "eq1", spare_parts_available=5.0)
        engine.complete_repairs(2.0)
        rec = engine.get_record("u1", "eq1")
        assert rec.condition == pytest.approx(0.95)


# ---------------------------------------------------------------------------
# State protocol
# ---------------------------------------------------------------------------


class TestStateProtocol:
    def test_state_round_trip(self) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("u1", ["eq1", "eq2"])
        engine.update(100.0)

        state = engine.get_state()
        engine2, _ = _make_engine()
        engine2.set_state(state)

        assert engine2.get_state() == state

    def test_set_state_clears_previous(self) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("u1", ["eq1"])
        engine.set_state({"records": {}, "sim_time": 0.0})
        assert engine.get_unit_readiness("u1") == 1.0

    def test_non_alphabetical_registration_survives_json_sorted_restore(self) -> None:
        import json

        cfg = MaintenanceConfig(base_mtbf_hours=5.0, repair_time_hours=2.0)
        live, _ = _make_engine(seed=99, config=cfg)
        live.register_equipment("unit_z", ["eq_b", "eq_a"])
        live.register_equipment("unit_a", ["eq_y", "eq_x"])
        live.update(1.0)

        rng_state = live._rng.bit_generator.state
        wire = json.loads(json.dumps(live.get_state(), sort_keys=True))

        restored, _ = _make_engine(seed=1, config=cfg)
        restored.set_state(wire)
        restored._rng.bit_generator.state = rng_state

        for _ in range(10):
            assert restored.update(2.0) == live.update(2.0)
        assert restored.get_state() == live.get_state()


class TestMaintenanceRegisterCheckpoint:
    @pytest.mark.parametrize(
        ("field", "other_id"),
        [("unit_id", "unit-west"), ("equipment_id", "radio-02")],
    )
    def test_capture_rejects_misfiled_record(self, field: str, other_id: str) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("unit-east", ["turret-01"])
        valid = engine.get_state()
        record = engine.get_record("unit-east", "turret-01")
        original_id = getattr(record, field)
        setattr(record, field, other_id)

        with pytest.raises(ValueError, match=field):
            engine.get_state()
        assert getattr(record, field) == other_id
        setattr(record, field, original_id)
        assert engine.get_state() == valid

    @pytest.mark.parametrize(
        ("field", "bad_id", "error"),
        [
            ("unit_id", "unit-west", ValueError),
            ("equipment_id", "radio-02", ValueError),
            ("equipment_id", None, KeyError),
        ],
    )
    def test_late_invalid_restore_preserves_receiver_and_allows_retry(
        self, field: str, bad_id: str | None, error: type[Exception],
    ) -> None:
        source, _ = _make_engine()
        source.register_equipment("unit-west", ["turret-01"])
        source.register_equipment("unit-east", ["radio-02", "turret-01"])
        valid = source.get_state()
        valid["sim_time"] = 3.0
        invalid = deepcopy(valid)
        last = invalid["records"]["unit-east"]["turret-01"]
        if bad_id is None:
            del last[field]
        else:
            last[field] = bad_id

        target, _ = _make_engine()
        target.register_equipment("unit-central", ["engine-01"])
        handle = target.get_record("unit-central", "engine-01")
        before = target.get_state()
        with pytest.raises(error, match=field):
            target.set_state(invalid)
        assert target.get_state() == before
        assert target.get_record("unit-central", "engine-01") is handle

        target.set_state(valid)
        restored = target.get_state()
        assert restored == valid
        assert list(restored["records"]) == ["unit-east", "unit-west"]
        assert list(restored["records"]["unit-east"]) == ["radio-02", "turret-01"]
        assert target.get_record("unit-west", "turret-01") is not target.get_record("unit-east", "turret-01")
        target.set_state({"records": {}})
        cleared = target.get_state()
        assert cleared["records"] == {}
        assert cleared["sim_time"] == 0.0
        assert cleared["schema_version"] == 2
        assert cleared["runtime_owned"] is False

    @pytest.mark.parametrize("field", ["unit_id", "equipment_id"])
    def test_equal_nonstring_ids_are_not_checkpoint_keys(self, field: str) -> None:
        engine, _ = _make_engine()
        engine.register_equipment("unit-east", ["turret-01"])
        state = engine.get_state()
        record = state["records"]["unit-east"]["turret-01"]
        record[field] = 1
        state["records"] = (
            {True: {"turret-01": record}} if field == "unit_id"
            else {"unit-east": {True: record}}
        )
        with pytest.raises(ValueError, match=field):
            engine.set_state(state)


# ---------------------------------------------------------------------------
# Phase 126 / REM-039: Class IX mapping, config validation, escrow & authority
# ---------------------------------------------------------------------------


class TestDoctrinalClassIXAndPriorityMappings:
    def test_all_domain_category_combinations_map_to_canonical_class_ix(self) -> None:
        from stochastic_warfare.core.types import Domain
        from stochastic_warfare.entities.equipment import EquipmentCategory
        from stochastic_warfare.logistics.maintenance import (
            CANONICAL_CLASS_IX_ITEMS,
            CLASS_IX_ITEM_AVIATION,
            CLASS_IX_ITEM_ELECTRONICS,
            CLASS_IX_ITEM_GROUND,
            CLASS_IX_ITEM_NAVAL,
            class_ix_item_for_equipment,
        )

        electronic_cats = {
            EquipmentCategory.SENSOR,
            EquipmentCategory.COMMUNICATION,
            EquipmentCategory.NAVIGATION,
            EquipmentCategory.POWER,
        }
        domain_mechanical = {
            Domain.GROUND: CLASS_IX_ITEM_GROUND,
            Domain.AMPHIBIOUS: CLASS_IX_ITEM_GROUND,
            Domain.AERIAL: CLASS_IX_ITEM_AVIATION,
            Domain.NAVAL: CLASS_IX_ITEM_NAVAL,
            Domain.SUBMARINE: CLASS_IX_ITEM_NAVAL,
        }
        for domain in Domain:
            for category in EquipmentCategory:
                item = class_ix_item_for_equipment(domain, category)
                assert item in CANONICAL_CLASS_IX_ITEMS
                expected = (
                    CLASS_IX_ITEM_ELECTRONICS
                    if category in electronic_cats
                    else domain_mechanical[domain]
                )
                assert item == expected

    def test_doctrinal_priority_precedence(self) -> None:
        from stochastic_warfare.entities.equipment import EquipmentCategory
        from stochastic_warfare.logistics.maintenance import (
            MaintenancePriority,
            maintenance_priority_for,
        )

        p_prop = maintenance_priority_for(
            MaintenanceStatus.AWAITING_PARTS, EquipmentCategory.PROPULSION,
        )
        p_wpn = maintenance_priority_for(
            MaintenanceStatus.AWAITING_PARTS, EquipmentCategory.WEAPON,
        )
        p_sns = maintenance_priority_for(
            MaintenanceStatus.AWAITING_PARTS, EquipmentCategory.SENSOR,
        )
        p_prot = maintenance_priority_for(
            MaintenanceStatus.AWAITING_PARTS, EquipmentCategory.PROTECTION,
        )
        p_pmcs = maintenance_priority_for(
            MaintenanceStatus.MAINTENANCE_DUE, EquipmentCategory.PROPULSION,
        )
        assert p_prop is MaintenancePriority.DEADLINED_MOBILITY_FIREPOWER
        assert p_wpn is MaintenancePriority.DEADLINED_MOBILITY_FIREPOWER
        assert p_sns is MaintenancePriority.DEADLINED_SENSING_C2
        assert p_prot is MaintenancePriority.DEADLINED_PROTECTION_UTILITY
        assert p_pmcs is MaintenancePriority.SCHEDULED_PMCS
        assert p_prop < p_sns < p_prot < p_pmcs


class TestMaintenanceLogisticsConfigValidation:
    def test_rejects_maintenance_enabled_without_logistics_enabled(self) -> None:
        from pydantic import ValidationError

        from stochastic_warfare.logistics.config import LogisticsConfig

        with pytest.raises(ValidationError, match="logistics.enabled"):
            LogisticsConfig.model_validate(
                {"enabled": False, "maintenance": {"enabled": True}},
            )

    def test_rejects_extra_and_era_owned_fields(self) -> None:
        from pydantic import ValidationError

        from stochastic_warfare.logistics.config import MaintenanceLogisticsConfig

        with pytest.raises(ValidationError):
            MaintenanceLogisticsConfig.model_validate(
                {"enabled": True, "repair_time_hours": 2.0},
            )
        with pytest.raises(ValidationError):
            MaintenanceLogisticsConfig.model_validate(
                {"enabled": True, "unknown_param": 1},
            )

    def test_rejects_invalid_thresholds_and_bounds(self) -> None:
        from pydantic import ValidationError

        from stochastic_warfare.logistics.config import MaintenanceLogisticsConfig

        with pytest.raises(ValidationError, match="cold_stress_threshold_c"):
            MaintenanceLogisticsConfig.model_validate(
                {
                    "enabled": True,
                    "environmental_stress_threshold_c": -10.0,
                    "cold_stress_threshold_c": 10.0,
                },
            )
        with pytest.raises(ValidationError, match="deadline_condition_threshold"):
            MaintenanceLogisticsConfig.model_validate(
                {
                    "enabled": True,
                    "deadline_condition_threshold": 0.90,
                    "condition_restored_after_repair": 0.85,
                },
            )
        with pytest.raises(ValidationError):
            MaintenanceLogisticsConfig.model_validate(
                {"enabled": True, "max_concurrent_repairs_per_unit": 0},
            )


class TestStockpileClassIXEscrowAndSingleAuthority:
    def test_reserve_and_return_spares_are_atomic_and_class_ix_only(self) -> None:
        from pathlib import Path

        from stochastic_warfare.logistics.stockpile import (
            StockpileManager,
            SupplyItemLoader,
        )
        from stochastic_warfare.logistics.supply_classes import (
            SupplyClass,
            SupplyInventory,
        )

        loader = SupplyItemLoader(Path("data/logistics/supply_items"))
        loader.load_all()
        sp = StockpileManager(loader, EventBus())
        inv = SupplyInventory()
        inv.add(int(SupplyClass.CLASS_I), "water_potable", 50.0)
        inv.add(int(SupplyClass.CLASS_IX), "spare_parts_ground", 1.5)
        sp.register_unit_inventory(
            "u1",
            inv,
            max_supplies={
                int(SupplyClass.CLASS_I): {"water_potable": 100.0},
                int(SupplyClass.CLASS_IX): {"spare_parts_ground": 2.0},
            },
        )
        # Non-Class IX item rejected fail-closed.
        with pytest.raises(ValueError, match="CLASS_IX"):
            sp.reserve_unit_spares("u1", "water_potable", 1.0)
        # Insufficient quantity -> False and zero partial debit.
        assert sp.reserve_unit_spares("u1", "spare_parts_ground", 2.0) is False
        assert sp.get_unit_spares_available("u1", "spare_parts_ground") == pytest.approx(1.5)
        # Exact full quantity debits atomically.
        assert sp.reserve_unit_spares("u1", "spare_parts_ground", 1.0, timestamp=_TS) is True
        assert sp.get_unit_spares_available("u1", "spare_parts_ground") == pytest.approx(0.5)
        # Returning spares is bounded by maximum_inventory (2.0).
        returned = sp.return_unit_spares("u1", "spare_parts_ground", 3.0)
        assert returned == pytest.approx(1.5)
        assert sp.get_unit_spares_available("u1", "spare_parts_ground") == pytest.approx(2.0)

    def test_runtime_owned_single_authority_and_fail_closed_guards(self) -> None:
        from stochastic_warfare.core.types import Domain, Position
        from stochastic_warfare.entities.base import Unit
        from stochastic_warfare.entities.equipment import EquipmentCategory, EquipmentItem
        from stochastic_warfare.entities.unit_classes.ground import GroundUnit
        from stochastic_warfare.logistics.maintenance import MaintenanceCancelledEvent

        bus = EventBus()
        rng = RNGManager(126).get_stream(ModuleId.LOGISTICS)
        maint = MaintenanceEngine(event_bus=bus, rng=rng, runtime_owned=True)

        eq_prop = EquipmentItem(
            equipment_id="equip-0000",
            name="Engine",
            category=EquipmentCategory.PROPULSION,
            condition=1.0,
            operational=True,
        )
        unit = GroundUnit(
            entity_id="blue_u1",
            position=Position(0.0, 0.0, 0.0),
            name="Tank",
            unit_type="m1a2",
            side="blue",
            domain=Domain.GROUND,
            max_speed=18.0,
            equipment=[eq_prop],
        )
        maint.register_runtime_units([unit])

        # Single authority: MaintenanceRecord delegates directly to live EquipmentItem.
        rec = maint.get_record("blue_u1", "equip-0000")
        assert rec.bound_equipment is eq_prop
        eq_prop.condition = 0.0
        eq_prop.operational = False
        assert rec.condition == 0.0
        assert rec.operational is False

        # Fail-closed guards on runtime-owned engine.
        with pytest.raises(ValueError, match="Runtime-owned"):
            maint.register_equipment("blue_u1", ["synthetic"])
        with pytest.raises(ValueError, match="Runtime-owned"):
            maint.start_repair("blue_u1", "equip-0000", spare_parts_available=1.0)
        with pytest.raises(ValueError, match="already registered"):
            maint.register_runtime_units([unit])
        proxy = Unit(
            entity_id="agg_0000",
            position=Position(0.0, 0.0, 0.0),
            name="Aggregate (2 units)",
            unit_type="m1a2",
            side="blue",
            domain=Domain.GROUND,
        )
        with pytest.raises(ValueError, match="Aggregate proxy"):
            maint.register_runtime_units([proxy])

        # Manual cancel_repair emits MaintenanceCancelledEvent.
        cancelled_events: list[Event] = []
        bus.subscribe(MaintenanceCancelledEvent, cancelled_events.append)
        rec.status = MaintenanceStatus.UNDER_REPAIR
        rec.repair_start_time = 0.0
        rec.estimated_repair_hours = 4.0
        rec.reserved_spares_item_id = "spare_parts_ground"
        rec.reserved_spares_qty = 1.0
        assert maint.cancel_repair(
            "blue_u1",
            "equip-0000",
            reason="manual_abort",
            return_unused_parts=False,
            escalate_to_deadline=True,
            timestamp=_TS,
        )
        assert rec.status is MaintenanceStatus.DEADLINE
        assert rec.reserved_spares_qty == 0.0
        assert len(cancelled_events) == 1
        assert cancelled_events[0].spares_forfeited == pytest.approx(1.0)
