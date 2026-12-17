"""Focused unit tests for REM-021 Class III/V catalog registration, conservation, and unit validation."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from stochastic_warfare.combat.ammunition import (
    AmmoDefinition,
    AmmoLoader,
    AmmoState,
    WeaponDefinition,
    WeaponInstance,
)
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.types import Position
from stochastic_warfare.entities.unit_classes.aerial import AerialUnit
from stochastic_warfare.entities.unit_classes.ground import GroundUnit
from stochastic_warfare.entities.unit_classes.naval import NavalUnit
from stochastic_warfare.logistics.config import SupplyQuantityConfig
from stochastic_warfare.logistics.stockpile import (
    DepotType,
    StockpileManager,
    register_ammunition_catalog_items,
)
from stochastic_warfare.logistics.supply_classes import (
    SupplyClass,
    SupplyInventory,
    SupplyItemLoader,
)

DATA_DIR = Path("data")
CLASS_III = int(SupplyClass.CLASS_III)
CLASS_IIIA = int(SupplyClass.CLASS_IIIA)
CLASS_V = int(SupplyClass.CLASS_V)
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


def _loaded_supply_catalog() -> tuple[SupplyItemLoader, AmmoLoader]:
    supply_loader = SupplyItemLoader(DATA_DIR / "logistics" / "supply_items")
    supply_loader.load_all()
    ammo_loader = AmmoLoader(DATA_DIR / "ammunition")
    ammo_loader.load_all()
    register_ammunition_catalog_items(supply_loader, ammo_loader)
    return supply_loader, ammo_loader


def test_register_ammunition_catalog_items_maps_exact_mass_and_skips_dew() -> None:
    supply_loader, ammo_loader = _loaded_supply_catalog()

    m829_ammo = ammo_loader.get_definition("m829a3_apfsds")
    m829_item = supply_loader.get_definition("m829a3_apfsds")
    assert m829_item.supply_class == "CLASS_V"
    assert m829_item.weight_per_unit_kg == pytest.approx(m829_ammo.mass_kg)
    assert m829_item.volume_per_unit_m3 == 0.0

    excalibur_ammo = ammo_loader.get_definition("m982_excalibur")
    excalibur_item = supply_loader.get_definition("m982_excalibur")
    assert excalibur_item.supply_class == "CLASS_V"
    assert excalibur_item.weight_per_unit_kg == pytest.approx(excalibur_ammo.mass_kg)

    # Directed-energy charges have mass_kg == 0.0 and must NOT be registered as Class V.
    assert "dew_100kw_charge" in ammo_loader.available_ammo()
    with pytest.raises(KeyError):
        supply_loader.get_definition("dew_100kw_charge")
    with pytest.raises(KeyError):
        supply_loader.get_definition("hpm_pulse")


def test_register_ammunition_catalog_items_fails_closed_on_id_collision() -> None:
    supply_loader = SupplyItemLoader(DATA_DIR / "logistics" / "supply_items")
    supply_loader.load_all()
    ammo_loader = AmmoLoader(DATA_DIR / "ammunition")
    ammo_loader.load_all()
    m829_type = ammo_loader.get_definition("m829a3_apfsds").ammo_type
    # Inject a colliding ammo definition with an existing Class III supply item ID.
    colliding = AmmoDefinition(
        ammo_id="fuel_diesel",
        display_name="Colliding Shell",
        ammo_type=m829_type,
        mass_kg=10.0,
    )
    ammo_loader._definitions["fuel_diesel"] = colliding

    with pytest.raises(ValueError, match="collides with"):
        register_ammunition_catalog_items(supply_loader, ammo_loader)


def test_supply_quantity_config_rejects_fractional_class_v() -> None:
    valid = SupplyQuantityConfig(
        supply_class="CLASS_V",
        item_id="m829a3_apfsds",
        quantity=4.0,
    )
    assert valid.quantity == 4.0

    with pytest.raises(ValueError, match="whole integer"):
        SupplyQuantityConfig(
            supply_class="CLASS_V",
            item_id="m829a3_apfsds",
            quantity=2.5,
        )


def test_weapon_instance_reload_bounded_enforces_capacity_and_compatibility() -> None:
    weapon = WeaponInstance(
        definition=WeaponDefinition(
            weapon_id="m256_120mm",
            display_name="120mm M256",
            category="TANK_GUN",
            caliber_mm=120.0,
            compatible_ammo=["m829a3_apfsds"],
            magazine_capacity=10,
        ),
        ammo_state=AmmoState(rounds_by_type={"m829a3_apfsds": 7}),
    )

    assert weapon.magazine_free_capacity("m829a3_apfsds") == 3
    assert weapon.magazine_free_capacity("m982_excalibur") == 0

    loaded = weapon.reload_bounded("m829a3_apfsds", 5)
    assert loaded == 3
    assert weapon.ammo_state.available("m829a3_apfsds") == 10
    assert weapon.magazine_free_capacity("m829a3_apfsds") == 0

    with pytest.raises(ValueError, match="not compatible"):
        weapon.reload_bounded("m982_excalibur", 1)

    with pytest.raises(ValueError, match="non-negative integer"):
        weapon.reload_bounded("m829a3_apfsds", -1)

    with pytest.raises(ValueError, match="non-negative integer"):
        weapon.reload_bounded("m829a3_apfsds", True)  # type: ignore[arg-type]


def _inv(items: dict[int, dict[str, float]]) -> SupplyInventory:
    inv = SupplyInventory()
    for supply_class, bucket in items.items():
        for item_id, qty in bucket.items():
            inv.add(supply_class, item_id, qty)
    return inv


def test_stockpile_class_v_delivery_floors_to_whole_rounds_and_conserves_exact_mass() -> None:
    supply_loader, _ = _loaded_supply_catalog()
    stockpile = StockpileManager(
        event_bus=EventBus(),
        rng=np.random.default_rng(1),
        loader=supply_loader,
    )
    stockpile.create_depot(
        depot_id="d1",
        position=Position(0.0, 0.0),
        depot_type=DepotType.DEPOT,
        side="blue",
        initial_inventory=_inv({CLASS_V: {"m829a3_apfsds": 10.0}}),
        capacity_tons=50.0,
    )
    stockpile.register_unit_inventory(
        "u1",
        _inv({CLASS_V: {"m829a3_apfsds": 1.0}}),
        max_supplies={CLASS_V: {"m829a3_apfsds": 10.0}},
    )

    # m829a3_apfsds is 8.9 kg/round -> 0.022 t (22 kg) allows floor(22 / 8.9) = 2 whole rounds.
    result = stockpile.deliver_to_unit(
        "d1",
        "u1",
        CLASS_V,
        "m829a3_apfsds",
        requested_quantity=9.0,
        max_quantity_tons=0.022,
        timestamp=NOW,
        transport_mode=0,
    )
    assert result.quantity == 2.0
    assert result.quantity_tons == pytest.approx(2.0 * 8.9 / 1000.0)
    assert stockpile.get_depot("d1").inventory.available(CLASS_V, "m829a3_apfsds") == 8.0
    assert stockpile.get_unit_inventory("u1").available(CLASS_V, "m829a3_apfsds") == 3.0

    # Less than one shell of mass capacity -> 0 rounds transferred, zero depot loss.
    tiny = stockpile.deliver_to_unit(
        "d1",
        "u1",
        CLASS_V,
        "m829a3_apfsds",
        requested_quantity=7.0,
        max_quantity_tons=0.005,
        timestamp=NOW,
        transport_mode=0,
    )
    assert tiny.quantity == 0.0
    assert stockpile.get_depot("d1").inventory.available(CLASS_V, "m829a3_apfsds") == 8.0
    assert stockpile.get_unit_inventory("u1").available(CLASS_V, "m829a3_apfsds") == 3.0

    # Capture depot floors Class V cleanly (0.5 * 5 = 2.5 -> 2 whole rounds).
    stockpile.create_depot(
        depot_id="d2",
        position=Position(100.0, 0.0),
        depot_type=DepotType.DEPOT,
        side="red",
        initial_inventory=_inv({CLASS_V: {"m829a3_apfsds": 5.0}}),
        capacity_tons=50.0,
    )
    stockpile.capture_depot("d2", "blue", timestamp=NOW)
    captured_qty = stockpile.get_depot("d2").inventory.available(CLASS_V, "m829a3_apfsds")
    assert captured_qty.is_integer()
    assert captured_qty == float(int(5.0 * stockpile._config.capture_efficiency))


def test_stockpile_consume_unit_fuel_fraction_conserves_single_and_multi_fuel() -> None:
    supply_loader, _ = _loaded_supply_catalog()
    stockpile = StockpileManager(
        event_bus=EventBus(),
        rng=np.random.default_rng(2),
        loader=supply_loader,
    )
    stockpile.register_unit_inventory(
        "hybrid_1",
        _inv(
            {
                CLASS_III: {"fuel_diesel": 400.0},
                CLASS_IIIA: {"fuel_jp8": 600.0},
            },
        ),
        max_supplies={
            CLASS_III: {"fuel_diesel": 500.0},
            CLASS_IIIA: {"fuel_jp8": 1500.0},
        },
    )
    # Initial: 1000 / 2000 = 0.50
    assert stockpile.get_unit_fuel_fraction("hybrid_1") == pytest.approx(0.5)

    # Burn 0.10 of max capacity (200 L) -> 800 / 2000 = 0.40
    after = stockpile.consume_unit_fuel_fraction("hybrid_1", 0.10, timestamp=NOW)
    assert after == pytest.approx(0.40)
    cur_total, max_total = stockpile.get_unit_fuel_totals("hybrid_1")
    assert cur_total == pytest.approx(800.0)
    assert max_total == pytest.approx(2000.0)

    # Burning more than remaining clamps cleanly at 0.0 without negative inventory.
    exhausted = stockpile.consume_unit_fuel_fraction("hybrid_1", 0.90, timestamp=NOW)
    assert exhausted == pytest.approx(0.0)
    assert stockpile.get_unit_fuel_totals("hybrid_1")[0] == pytest.approx(0.0)


def test_unit_classes_reject_out_of_range_fuel_state_atomically() -> None:
    ground = GroundUnit(
        entity_id="g1",
        name="Tank",
        position=Position(0.0, 0.0),
        side="blue",
        fuel_remaining=0.6,
    )
    aerial = AerialUnit(
        entity_id="a1",
        name="Jet",
        position=Position(0.0, 0.0, 1000.0),
        side="blue",
        fuel_remaining=0.7,
    )
    naval = NavalUnit(
        entity_id="n1",
        name="DDG",
        position=Position(0.0, 0.0),
        side="blue",
        fuel_remaining=0.8,
        fuel_capacity=600.0,
    )

    for unit, expected_fuel in ((ground, 0.6), (aerial, 0.7), (naval, 0.8)):
        for bad_fuel in (-0.01, 1.01, float("nan"), float("inf"), True, "0.5"):
            bad_state = unit.get_state()
            bad_state["fuel_remaining"] = bad_fuel
            with pytest.raises(ValueError, match="fuel_remaining"):
                unit.set_state(bad_state)
            assert unit.fuel_remaining == pytest.approx(expected_fuel)

    bad_cap_state = naval.get_state()
    bad_cap_state["fuel_capacity"] = -10.0
    with pytest.raises(ValueError, match="fuel_capacity"):
        naval.set_state(bad_cap_state)
    assert naval.fuel_capacity == pytest.approx(600.0)
    assert naval.fuel_remaining == pytest.approx(0.8)
