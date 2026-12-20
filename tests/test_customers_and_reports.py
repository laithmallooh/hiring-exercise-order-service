from app import clock
from tests.conftest import place


def test_a_customer_sees_their_orders(client):
    place(client, {"KETTLE": 1}, customer_id="cust-7", request_id="a")
    place(client, {"SPOON": 3}, customer_id="cust-7", request_id="b")
    place(client, {"SPOON": 3}, customer_id="cust-8", request_id="a")
    customer = client.get("/customers/cust-7").json()
    assert [order["total"] for order in customer["orders"]] == [19.99, 3.00]
    assert customer["credit"] == 0


def test_shop_credit_adds_up(client):
    client.post("/customers/cust-7/credit", json={"amount": 5, "note": "Late delivery"})
    response = client.post("/customers/cust-7/credit", json={"amount": 2.5, "note": "Broken mug"})
    assert response.json() == {"customer_id": "cust-7", "credit": 7.50}
    assert client.get("/customers/cust-7").json()["credit"] == 7.50


def test_the_stock_of_every_product(client):
    place(client, {"KETTLE": 2})
    stock = client.get("/stock").json()
    assert stock["KETTLE"] == 998
    assert stock["TEAPOT"] == 1000


def test_the_daily_report(client):
    place(client, {"KETTLE": 1}, request_id="a")
    place(client, {"TEAPOT": 1, "SPOON": 3}, request_id="b")
    report = client.get("/reports/daily").json()
    assert report == {
        "date": clock.today(),
        "orders": 2,
        "revenue": 44.59,
        "units_sold": {"KETTLE": 1, "TEAPOT": 1, "SPOON": 3},
    }


def test_the_report_for_a_day_without_orders(client):
    report = client.get("/reports/daily", params={"date": "2020-01-01"}).json()
    assert report["orders"] == 0
    assert report["revenue"] == 0


def test_the_daily_report_leaves_out_cancelled_orders(client):
    # Complaint 7: cancelled and refunded orders were counted as sold.
    place(client, {"KETTLE": 1}, request_id="a")
    cancelled = place(client, {"GRINDER": 1}, request_id="b").json()
    client.post("/orders/%d/cancel" % cancelled["order_id"])
    report = client.get("/reports/daily").json()
    assert report["orders"] == 1
    assert report["revenue"] == 19.99
    assert report["units_sold"] == {"KETTLE": 1}


# --- Shop credit never goes above 25.00 (S7) ------------------------------------------

def give(client, amount, customer_id="cust-7"):
    return client.post("/customers/%s/credit" % customer_id, json={"amount": amount, "note": "Sorry"})


def test_credit_up_to_exactly_25(client):
    assert give(client, 20).status_code == 200
    response = give(client, 5)
    assert response.status_code == 200
    assert response.json()["credit"] == 25.00


def test_credit_above_25_is_refused(client):
    give(client, 20)
    assert give(client, 5.01).status_code == 409
    assert client.get("/customers/cust-7").json()["credit"] == 20.00


def test_one_grant_above_25_is_refused(client):
    # That week cust-0114 got 30.00 and cust-0128 got 40.00.
    assert give(client, 30).status_code == 409
    assert client.get("/customers/cust-7").json()["credit"] == 0


def test_the_limit_is_compared_in_cents(client):
    # 0.1 + 0.2 is 0.30000000000000004 in floats; in cents it is exactly 30.
    give(client, 24.7)
    give(client, 0.1)
    assert give(client, 0.2).status_code == 200
    assert client.get("/customers/cust-7").json()["credit"] == 25.00
