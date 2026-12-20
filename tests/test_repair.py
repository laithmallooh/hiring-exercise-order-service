"""The repair: one example of every kind of problem, then repair twice.

The data is built by hand in an empty database and an empty sandbox, so the
test does not depend on data/ or on order numbers.
"""

import pytest

import provider
from app import db, repair

KETTLE = [{"sku": "KETTLE", "quantity": 1}]


def provider_order(reference, customer_id, items, amount_cents):
    return provider.create_order(reference, customer_id, items, amount_cents).body["order"]


def our_order(customer_id, request_id, at_provider, lines, total, charged):
    """An order as the old service stored it (lines may hold the old, wrong prices)."""
    return db.save_order(customer_id, request_id, at_provider["id"], lines, total, charged)


def line(sku, quantity, unit_price, line_total):
    return {"sku": sku, "quantity": quantity, "unit_price": unit_price, "line_total": line_total}


@pytest.fixture
def messy(client):
    """One of every problem seen that week, plus the ones the invariant forbids."""
    provider.reset(stock={"GRINDER": 1})
    ids = {}

    # A good order, that must not change.
    p = provider_order("good", "cust-good", KETTLE, 1999)
    ids["good"] = our_order("cust-good", "r", p, [line("KETTLE", 1, 19.99, 19.99)], 19.99, 19.99)

    # Two confirmed orders for one purchase (two requests at the same moment).
    for n in (1, 2):
        p = provider_order("dup-%d" % n, "cust-dup", KETTLE, 1999)
        ids["dup-%d" % n] = our_order("cust-dup", "r", p, [line("KETTLE", 1, 19.99, 19.99)], 19.99, 19.99)

    # A live, billed provider order that no order of ours knows (a timeout made it).
    ids["orphan"] = provider_order("orphan", "cust-orphan", KETTLE, 1999)["id"]

    # Ours is cancelled, but the provider's is still live and billed.
    p = provider_order("half-cancelled", "cust-hc", KETTLE, 1999)
    ids["ours-cancelled"] = our_order("cust-hc", "r", p, [line("KETTLE", 1, 19.99, 19.99)], 19.99, 19.99)
    db.mark_cancelled(ids["ours-cancelled"])

    # Ours is confirmed, but the provider's is cancelled (and still billed).
    p = provider_order("gone", "cust-gone", KETTLE, 1999)
    ids["theirs-cancelled"] = our_order("cust-gone", "r", p, [line("KETTLE", 1, 19.99, 19.99)], 19.99, 19.99)
    provider.cancel_order(p["id"])

    # Stock held by an out-of-stock refusal: 2 kettles reserved before the missing grinders.
    provider.create_order("held", "cust-held", [{"sku": "KETTLE", "quantity": 2}, {"sku": "GRINDER", "quantity": 5}], 9000)

    # Overcharged: six medium mugs billed 30.00, they cost 24.00.
    p = provider_order("mugs", "cust-mugs", [{"sku": "MUG-MEDIUM", "quantity": 6}], 3000)
    ids["mugs"] = our_order("cust-mugs", "r", p, [line("MUG-MEDIUM", 6, 6.00, 30.00)], 30.00, 30.00)

    # Undercharged by 2 cents: four bags of coffee billed 24.82, they cost 24.84.
    p = provider_order("coffee", "cust-coffee", [{"sku": "COFFEE", "quantity": 4}], 2482)
    ids["coffee"] = our_order("cust-coffee", "r", p, [line("COFFEE", 4, 7.30, 24.82)], 24.82, 24.82)

    # Too much shop credit.
    connection = db.connect()
    connection.execute("INSERT INTO credits (customer_id, amount, note, created_at) VALUES ('cust-credit', 40, 'Sorry', 'x')")
    connection.commit()
    connection.close()
    return ids


def billed(provider_order_id):
    return provider.get_order(provider_order_id).body["order"]


def test_the_repair_puts_everything_right(messy, client):
    assert len(repair.problems()) >= 8

    repair.main()
    assert repair.problems() == []

    good = db.get_order(messy["good"])
    assert (good["status"], good["charged"]) == ("confirmed", 19.99)

    # One purchase, one order: the oldest stays, the other is cancelled and refunded.
    first, second = db.get_order(messy["dup-1"]), db.get_order(messy["dup-2"])
    assert (first["status"], second["status"]) == ("confirmed", "cancelled")
    assert billed(second["provider_order_id"])["amount_cents"] == 0

    assert (billed(messy["orphan"])["status"], billed(messy["orphan"])["amount_cents"]) == ("cancelled", 0)

    hc = db.get_order(messy["ours-cancelled"])
    assert (billed(hc["provider_order_id"])["status"], billed(hc["provider_order_id"])["amount_cents"]) == ("cancelled", 0)

    gone = db.get_order(messy["theirs-cancelled"])
    assert (gone["status"], gone["charged"]) == ("cancelled", 0)
    assert billed(gone["provider_order_id"])["amount_cents"] == 0

    assert provider.list_holds().body["holds"] == []
    assert provider.stock("KETTLE") == 1000 - 2  # only "good" and "dup-1" still hold a kettle

    mugs = db.get_order(messy["mugs"])
    assert (mugs["total"], mugs["charged"], mugs["lines"][0]["line_total"]) == (24.00, 24.00, 24.00)
    assert billed(mugs["provider_order_id"])["amount_cents"] == 2400

    coffee = db.get_order(messy["coffee"])
    assert (coffee["total"], coffee["charged"]) == (24.84, 24.82)  # we do not take the 2 cents
    assert billed(coffee["provider_order_id"])["amount_cents"] == 2482

    assert client.get("/customers/cust-credit").json()["credit"] == 25.00


def test_the_second_run_changes_nothing(messy, client):
    repair.main()
    orders_after_one = [db.get_order(n) for n in messy.values() if isinstance(n, int)]
    provider_after_one = provider.list_orders().body["orders"]

    assert repair.main() == []
    assert [db.get_order(n) for n in messy.values() if isinstance(n, int)] == orders_after_one
    assert provider.list_orders().body["orders"] == provider_after_one


def test_a_repair_that_stopped_half_way_can_be_run_again(messy, client, monkeypatch):
    # set_amount fails for a while: the repair stops in the middle of its work.
    real_set_amount = provider.set_amount
    broken = {"yes": True}

    def set_amount(*args, **kwargs):
        if broken["yes"]:
            raise PermissionError("state file locked")
        return real_set_amount(*args, **kwargs)

    monkeypatch.setattr(provider, "set_amount", set_amount)
    with pytest.raises(Exception):
        repair.main()
    assert repair.problems() != []

    broken["yes"] = False
    repair.main()
    assert repair.problems() == []
