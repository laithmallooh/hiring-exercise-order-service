def price(client, items):
    cart = [{"sku": sku, "quantity": quantity} for sku, quantity in items.items()]
    response = client.post("/price", json={"items": cart})
    assert response.status_code == 200
    return response.json()


def test_a_single_item_costs_its_price(client):
    assert price(client, {"KETTLE": 1})["total"] == 19.99


def test_items_without_a_deal_add_up(client):
    assert price(client, {"KETTLE": 1, "TEA-BLACK": 2, "GRINDER": 1})["total"] == 62.49


def test_percent_off(client):
    assert price(client, {"TEAPOT": 1})["total"] == 21.60


def test_three_teaspoons_for_three(client):
    assert price(client, {"SPOON": 3})["total"] == 3.00


def test_a_fourth_teaspoon_costs_the_normal_price(client):
    assert price(client, {"SPOON": 4})["total"] == 4.20


def test_buy_two_mugs_get_the_cheapest_free(client):
    priced = price(client, {"MUG-LARGE": 2, "MUG-SMALL": 1})
    assert priced["total"] == 17.00


def test_two_mugs_are_not_enough_for_the_deal(client):
    assert price(client, {"MUG-LARGE": 1, "MUG-MEDIUM": 1})["total"] == 14.50


def test_the_total_is_the_sum_of_the_lines(client):
    priced = price(client, {"KETTLE": 1, "TEAPOT": 2, "SPOON": 5})
    assert priced["total"] == round(sum(line["line_total"] for line in priced["lines"]), 2)


def test_a_product_listed_twice_becomes_one_line(client):
    response = client.post("/price", json={"items": [{"sku": "TEA-BLACK", "quantity": 1},
                                                    {"sku": "TEA-BLACK", "quantity": 2}]})
    assert response.json()["lines"] == [
        {"sku": "TEA-BLACK", "quantity": 3, "unit_price": 3.80, "line_total": 11.40}
    ]


def test_an_unknown_product_is_refused(client):
    response = client.post("/price", json={"items": [{"sku": "SAMOVAR", "quantity": 1}]})
    assert response.status_code == 422


# --- Percent off: round ONE unit to the cent (half up), then multiply -------------

def test_percent_off_rounds_one_unit_half_up(client):
    # README: green tea 4.45 less 10% is 4.005, so one costs 4.01 and three cost 12.03.
    assert price(client, {"TEA-GREEN": 1})["total"] == 4.01
    assert price(client, {"TEA-GREEN": 3})["total"] == 12.03


def test_four_bags_of_coffee(client):
    # Complaint 3, order 1017: 7.30 less 15% is 6.205 -> 6.21, times 4 is 24.84 (we had 24.82).
    assert price(client, {"COFFEE": 4})["lines"][0]["line_total"] == 24.84


def test_filters(client):
    # 2.25 less 30% is 1.575 -> 1.58 each.
    assert price(client, {"FILTERS": 3})["total"] == 4.74


# --- Buy 2, get 1 free: one free unit per three, the cheapest ones -----------------

def test_six_mugs_of_one_size_two_are_free(client):
    # Complaint 4, order 1111: six medium mugs, pay for four.
    assert price(client, {"MUG-MEDIUM": 6})["total"] == 24.00


def test_six_mixed_mugs_the_two_cheapest_are_free(client):
    # 2 large + 2 medium + 2 small = 38.00; the two small ones (4.50 each) are free.
    priced = price(client, {"MUG-LARGE": 2, "MUG-MEDIUM": 2, "MUG-SMALL": 2})
    assert priced["total"] == 29.00
    assert {line["sku"]: line["line_total"] for line in priced["lines"]} == {
        "MUG-LARGE": 17.00, "MUG-MEDIUM": 12.00, "MUG-SMALL": 0.00,
    }


def test_free_mugs_spill_over_to_the_next_cheapest_size(client):
    # 1 small + 5 large: two are free, the small one and one large one.
    priced = price(client, {"MUG-SMALL": 1, "MUG-LARGE": 5})
    assert priced["total"] == 34.00


def test_five_mugs_one_is_free(client):
    assert price(client, {"MUG-SMALL": 5})["total"] == 18.00


# --- What the provider bills ---------------------------------------------------------

def test_the_provider_bills_the_exact_total_in_cents(client):
    # Complaint 3, order 1267: one kettle at 19.99 was billed 1998 cents.
    import provider
    from tests.conftest import place

    assert place(client, {"KETTLE": 1}).status_code == 201
    [provider_order] = provider.list_orders("cust-1").body["orders"]
    assert provider_order["amount_cents"] == 1999
