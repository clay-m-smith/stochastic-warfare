"""Conservation at ordinary stockpile delivery boundaries."""

import pytest
from numpy.random import Generator

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.logistics.events import SupplyDeliveredEvent
from stochastic_warfare.logistics.stockpile import DepotType, StockpileManager
from stochastic_warfare.logistics.supply_classes import SupplyClass, SupplyInventory
from tests.conftest import POS_ORIGIN, TS

WATER = int(SupplyClass.CLASS_I)
CLOTHING = int(SupplyClass.CLASS_II)
Stock = tuple[StockpileManager, list[Event]]


@pytest.fixture
def stock(event_bus: EventBus, rng: Generator) -> Stock:
    events: list[Event] = []
    event_bus.subscribe(Event, events.append)
    manager = StockpileManager(event_bus, rng)
    depot = manager.create_depot("depot_main", POS_ORIGIN, DepotType.DEPOT, "blue")
    depot.inventory.add(WATER, "water_potable", 8.0)
    unit = SupplyInventory()
    unit.add(WATER, "water_potable", 2.0)
    unit.add(CLOTHING, "clothing", 1.0)
    manager.register_unit_inventory(
        "unit_alpha", unit, {WATER: {"water_potable": 10.0}, CLOTHING: {"clothing": 1.0}},
    )
    return manager, events


def test_delivery_debits_and_credits_the_published_quantity(stock: Stock) -> None:
    manager, events = stock
    result = manager.deliver_to_unit("depot_main", "unit_alpha", WATER, "water_potable", 3.0, 1.0, TS, 0)
    assert manager.get_depot("depot_main").inventory.available(WATER, "water_potable") == 5.0
    assert manager.get_unit_inventory("unit_alpha").available(WATER, "water_potable") == 5.0
    (event,) = events
    assert isinstance(event, SupplyDeliveredEvent)
    assert (event.depot_id, event.recipient_id, event.item_id) == ("depot_main", "unit_alpha", "water_potable")
    assert event.quantity == result.quantity == 3.0


@pytest.mark.parametrize("fault", ["duplicate_credit", "missing_credit", "wrong_debit"])
def test_delivery_rolls_back_inconsistent_writes(
    stock: Stock, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    manager, events = stock
    donor = manager.get_depot("depot_main").inventory
    recipient = manager.get_unit_inventory("unit_alpha")
    before = manager.get_state()
    if fault == "wrong_debit":
        consume = donor.consume

        def undercharge(supply_class: int, item_id: str, quantity: float) -> float:
            actual = consume(supply_class, item_id, quantity)
            donor.add(supply_class, item_id, 1.0)
            return actual

        monkeypatch.setattr(donor, "consume", undercharge)
    else:
        add = recipient.add

        def miscredit(supply_class: int, item_id: str, quantity: float) -> None:
            add(supply_class, item_id, quantity)
            if fault == "duplicate_credit":
                add(supply_class, item_id, quantity)
            else:
                recipient.consume(supply_class, item_id, quantity)

        monkeypatch.setattr(recipient, "add", miscredit)

    with pytest.raises(RuntimeError):
        manager.deliver_to_unit("depot_main", "unit_alpha", WATER, "water_potable", 3.0, 1.0, TS, 0)
    assert manager.get_state() == before
    assert events == []


def test_delivery_cannot_credit_less_than_one_donor_step(stock: Stock) -> None:
    manager, events = stock
    donor = manager.get_depot("depot_main").inventory
    donor.add(WATER, "water_potable", 2.0**60)
    available = donor.available(WATER, "water_potable")
    assert available - 1.0 == available
    before = manager.get_state()
    try:
        result = manager.deliver_to_unit("depot_main", "unit_alpha", WATER, "water_potable", 1.0, 1.0, TS, 0)
    except RuntimeError:
        pass
    else:
        assert result.quantity == result.quantity_tons == 0.0
    assert manager.get_state() == before
    assert events == []


def test_delivery_cannot_charge_four_when_only_three_requested(stock: Stock) -> None:
    manager, events = stock
    donor = manager.get_depot("depot_main").inventory
    donor.add(WATER, "water_potable", 2.0**55 - 8.0)
    before = donor.available(WATER, "water_potable")
    assert before - (before - 3.0) == 4.0
    result = manager.deliver_to_unit("depot_main", "unit_alpha", WATER, "water_potable", 3.0, 1.0, TS, 0)
    assert before - donor.available(WATER, "water_potable") == result.quantity == 0.0
    assert manager.get_unit_inventory("unit_alpha").available(WATER, "water_potable") == 2.0
    assert not events


@pytest.mark.parametrize(
    ("source", "recipient", "maximum", "requested"),
    [(1.0, 0.3, 0.9, 1.0), (2.0**55, 2.0**54 + 4, 2.0**55, 2.0**31 - 2)],
)
def test_rounded_delivery_is_conserved_and_restorable(
    event_bus: EventBus, rng: Generator, source: float, recipient: float, maximum: float, requested: float,
) -> None:
    manager = StockpileManager(event_bus, rng)
    donor = manager.create_depot("depot_main", POS_ORIGIN, DepotType.DEPOT, "blue").inventory
    item = "water_potable"
    donor.add(WATER, item, source)
    account = SupplyInventory()
    account.add(WATER, item, recipient)
    manager.register_unit_inventory("unit_alpha", account, {WATER: {item: maximum}})
    delivery = manager.deliver_to_unit("depot_main", "unit_alpha", WATER, item, requested, requested, TS, 0)
    balance = account.available(WATER, item)
    assert balance <= maximum
    assert delivery.quantity == pytest.approx(min(requested, maximum - recipient), rel=1e-8)
    assert source - donor.available(WATER, item) == pytest.approx(balance - recipient, rel=1e-9)
    checkpoint = manager.get_state()
    manager.set_state(checkpoint)
    assert manager.get_state() == checkpoint
