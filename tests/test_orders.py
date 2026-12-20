import provider
from tests.conftest import place


def test_an_order_is_created(client):
    response = place(client, {"TEAPOT": 1, "TEA-BLACK": 2})
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "confirmed"
    assert order["total"] == 29.20
    assert order["charged"] == 29.20
    assert [line["sku"] for line in order["lines"]] == ["TEAPOT", "TEA-BLACK"]


def test_the_provider_gets_the_order(client):
    order = place(client, {"TEAPOT": 1}).json()
    at_provider = provider.get_order(order["provider_order_id"]).body["order"]
    assert at_provider["items"] == [{"sku": "TEAPOT", "quantity": 1}]
    assert at_provider["amount_cents"] == 2160
    assert at_provider["status"] == "live"


def test_the_same_request_again_returns_the_same_order(client):
    first = place(client, {"GRINDER": 1})
    second = place(client, {"GRINDER": 1})
    assert second.status_code == 200
    assert second.json()["order_id"] == first.json()["order_id"]
    assert len(provider.list_orders().body["orders"]) == 1


def test_two_customers_can_use_the_same_request_id(client):
    first = place(client, {"GRINDER": 1}, customer_id="cust-1", request_id="abc")
    second = place(client, {"GRINDER": 1}, customer_id="cust-2", request_id="abc")
    assert second.status_code == 201
    assert second.json()["order_id"] != first.json()["order_id"]


def test_an_order_can_be_read_back(client):
    order = place(client, {"MUG-SMALL": 2}).json()
    assert client.get("/orders/%d" % order["order_id"]).json() == order


def test_an_order_that_does_not_exist(client):
    assert client.get("/orders/99999").status_code == 404


def test_out_of_stock(client):
    provider.reset(stock={"GRINDER": 1})
    response = place(client, {"GRINDER": 2})
    assert response.status_code == 409


def test_one_timeout_and_the_order_still_goes_through(client):
    provider.set_plan(["timeout", "ok"])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 201
    assert response.json()["status"] == "confirmed"


def test_the_provider_keeps_timing_out(client):
    provider.set_plan(["timeout", "timeout", "timeout"])
    assert place(client, {"KETTLE": 1}).status_code == 503


def test_a_short_wait_when_the_provider_is_busy(client):
    provider.set_plan([("busy", 0.01), "ok"])
    assert place(client, {"KETTLE": 1}).status_code == 201


def test_cancelling_an_order(client):
    order = place(client, {"GRINDER": 1}).json()
    assert provider.stock("GRINDER") == 999

    cancelled = client.post("/orders/%d/cancel" % order["order_id"]).json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["charged"] == 0
    at_provider = provider.get_order(order["provider_order_id"]).body["order"]
    assert at_provider["status"] == "cancelled"
    assert at_provider["amount_cents"] == 0
    assert provider.stock("GRINDER") == 1000


def test_cancelling_twice_is_fine(client):
    order = place(client, {"GRINDER": 1}).json()
    client.post("/orders/%d/cancel" % order["order_id"])
    assert client.post("/orders/%d/cancel" % order["order_id"]).status_code == 200


# --- One purchase is one order, whatever happens on the way (S1, S6) ------------------

def live_orders(customer_id="cust-1"):
    return [o for o in provider.list_orders(customer_id).body["orders"] if o["status"] == "live"]


def test_a_timeout_that_created_the_order_is_not_billed_twice(client):
    # Complaint 1: the sandbox's timeout still creates the order. The retry sends
    # the same reference, gets 409 duplicate_reference and keeps that one order.
    provider.set_plan(["timeout", "ok"])
    response = place(client, {"KETTLE": 1, "TEA-BLACK": 2})
    assert response.status_code == 201
    [at_provider] = live_orders()
    assert at_provider["id"] == response.json()["provider_order_id"]
    assert response.json()["charged"] == at_provider["amount_cents"] / 100 == 27.59
    references = {reference for reference, _ in provider.calls()}
    assert len(references) == 1


def test_three_timeouts_answer_503_and_leave_nothing_billed(client):
    # Complaint 2: we said "failed" but the customer was billed. Now the order the
    # timed-out call made is cancelled and refunded, and its stock goes back.
    provider.set_plan(["timeout", "timeout", "timeout"])
    assert place(client, {"GRINDER": 1}).status_code == 503
    assert live_orders() == []
    assert all(o["amount_cents"] == 0 for o in provider.list_orders("cust-1").body["orders"])
    assert provider.stock("GRINDER") == 1000


def test_after_a_503_the_customer_can_press_buy_again(client):
    provider.set_plan(["timeout", "timeout", "timeout"])
    assert place(client, {"KETTLE": 2}).status_code == 503
    response = place(client, {"KETTLE": 2})
    assert response.status_code == 201
    assert [o["id"] for o in live_orders()] == [response.json()["provider_order_id"]]


def test_a_timeout_that_created_nothing(client, monkeypatch):
    # Some timeouts really did nothing (30 of 84 that week): the retry creates the order.
    real_create = provider.create_order
    calls = []

    def first_call_lost(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 1:
            raise provider.ProviderTimeout()
        return real_create(*args, **kwargs)

    monkeypatch.setattr(provider, "create_order", first_call_lost)
    assert place(client, {"KETTLE": 1}).status_code == 201
    assert len(live_orders()) == 1
    assert calls[0] == calls[1]  # the same reference both times


def test_the_same_request_id_with_another_cart_is_refused(client):
    place(client, {"KETTLE": 1})
    response = place(client, {"KETTLE": 2})
    assert response.status_code == 409
    assert len(live_orders()) == 1


def test_the_same_cart_listed_another_way_is_the_same_purchase(client):
    place(client, {"TEA-BLACK": 3})
    response = client.post("/orders", json={"customer_id": "cust-1", "request_id": "req-1", "items": [
        {"sku": "TEA-BLACK", "quantity": 1}, {"sku": "TEA-BLACK", "quantity": 2}]})
    assert response.status_code == 200


def test_two_identical_requests_at_the_same_moment(client):
    # 1022/1023, 1277/1278, 1357/1358 that week: two orders and two charges.
    import threading

    from app import orders

    provider.set_plan(["slow", "slow"])  # the provider takes 0.3 s, so the two overlap
    results = []

    def buy():
        order, created = orders.create_order("cust-1", "req-1", [{"sku": "KETTLE", "quantity": 1}])
        results.append((order["order_id"], created))

    threads = [threading.Thread(target=buy) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(created for _, created in results) == [False, True]  # one 201, one 200
    assert results[0][0] == results[1][0]
    assert len(live_orders()) == 1


# --- Out of stock gives the reserved stock back (S2) -----------------------------------

def test_out_of_stock_leaves_nothing_held(client):
    # Complaint 5: kettles reserved before the missing grinder stayed held for good.
    provider.reset(stock={"KETTLE": 5, "GRINDER": 0})
    response = place(client, {"KETTLE": 2, "GRINDER": 1})
    assert response.status_code == 409
    assert provider.list_holds().body["holds"] == []
    assert provider.stock("KETTLE") == 5


def test_after_out_of_stock_the_same_request_can_succeed(client):
    provider.reset(stock={"GRINDER": 0})
    assert place(client, {"GRINDER": 1}).status_code == 409
    provider.reset(stock={"GRINDER": 3})  # new stock came in
    assert place(client, {"GRINDER": 1}).status_code == 201


def test_another_refusal_is_not_out_of_stock(client, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(provider, "create_order", lambda *args, **kwargs: SimpleNamespace(
        status=422, body={"error": "invalid_items"}, retry_after=None))
    assert place(client, {"KETTLE": 1}).status_code == 502


def test_a_product_listed_twice_may_not_add_up_to_more_than_1000(client):
    response = client.post("/orders", json={"customer_id": "cust-1", "request_id": "req-1", "items": [
        {"sku": "KETTLE", "quantity": 600}, {"sku": "KETTLE", "quantity": 500}]})
    assert response.status_code == 422
    assert provider.calls() == []


# --- When the provider asks us to wait (S3) --------------------------------------------

def called_too_early():
    return [reference for reference, what in provider.calls() if what == "too early"]


def test_a_wait_of_one_second_is_sat_out(client):
    import time

    provider.set_plan([("busy", 1)])
    started = time.monotonic()
    assert place(client, {"KETTLE": 1}).status_code == 201
    assert time.monotonic() - started >= 1
    assert called_too_early() == []  # we never called during the wait


def test_a_long_wait_answers_503_with_retry_after(client):
    # Complaint 6: asked to wait 30 s, we kept calling and the wait never ended.
    provider.set_plan([("busy", 30)])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert len(provider.calls()) == 1


def test_during_a_long_wait_other_orders_do_not_call_the_provider(client):
    provider.set_plan([("busy", 30)])
    place(client, {"KETTLE": 1}, request_id="a")
    response = place(client, {"TEA-BLACK": 1}, customer_id="cust-2", request_id="b")
    assert response.status_code == 503
    assert 1 <= int(response.headers["Retry-After"]) <= 30
    assert len(provider.calls()) == 1  # the second order never reached the provider


def test_the_wait_is_rounded_up_to_whole_seconds(client):
    provider.set_plan([("busy", 2.5)])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "3"


def test_waits_count_as_attempts(client):
    provider.set_plan([("busy", 0.1), ("busy", 0.1), ("busy", 0.1)])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 503
    assert len(provider.calls()) == 3
    assert called_too_early() == []


# --- Cancelling checks what the provider answered (S8) ---------------------------------

def test_cancelling_when_the_provider_already_cancelled_it(client):
    order = place(client, {"KETTLE": 1}).json()
    provider.cancel_order(order["provider_order_id"])  # cancelled there, but still billed
    cancelled = client.post("/orders/%d/cancel" % order["order_id"])
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert provider.get_order(order["provider_order_id"]).body["order"]["amount_cents"] == 0


def test_a_refund_that_fails_leaves_the_order_confirmed(client, monkeypatch):
    from types import SimpleNamespace

    order = place(client, {"KETTLE": 1}).json()
    real_set_amount = provider.set_amount
    monkeypatch.setattr(provider, "set_amount", lambda *args: SimpleNamespace(
        status=404, body={"error": "not_found"}, retry_after=None))
    response = client.post("/orders/%d/cancel" % order["order_id"])
    assert response.status_code == 503
    assert client.get("/orders/%d" % order["order_id"]).json()["status"] == "confirmed"

    # Once the provider answers again, cancelling again finishes the job.
    monkeypatch.setattr(provider, "set_amount", real_set_amount)
    again = client.post("/orders/%d/cancel" % order["order_id"]).json()
    assert (again["status"], again["charged"]) == ("cancelled", 0)
    assert provider.get_order(order["provider_order_id"]).body["order"]["amount_cents"] == 0
