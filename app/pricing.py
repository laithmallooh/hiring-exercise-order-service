"""Works out what a cart costs, applying the deals in catalog.py.

All the sums are done in whole cents (int), so nothing is lost to float
rounding. Prices only become money again (19.99) at the very end.
"""

from decimal import ROUND_HALF_UP, Decimal

from app.catalog import DEALS, PRODUCTS, find_deal


def to_cents(money):
    """19.99 -> 1999. Exact: goes through the decimal text, never through a float sum."""
    return int((Decimal(str(money)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_money(cents):
    """1999 -> 19.99"""
    return cents / 100


def price_cart(items):
    """Price a cart.

    items is a list of {"sku": ..., "quantity": ...}.
    Returns {"lines": [...], "total": ...} with one line per product:
    {"sku", "quantity", "unit_price", "line_total"}.
    """
    lines = []
    for sku, quantity in merge_quantities(items).items():
        unit_cents = to_cents(PRODUCTS[sku]["price"])
        deal = find_deal(sku)
        if deal is not None and deal["type"] == "percent_off":
            line_cents = percent_off(unit_cents, deal["percent"]) * quantity
        elif deal is not None and deal["type"] == "multi_buy":
            line_cents = multi_buy(unit_cents, quantity, deal["quantity"], to_cents(deal["price"]))
        else:
            line_cents = unit_cents * quantity
        lines.append({"sku": sku, "quantity": quantity, "unit_cents": unit_cents, "line_cents": line_cents})

    for deal in DEALS:
        if deal["type"] == "buy_get_free":
            apply_buy_get_free(lines, deal)

    total_cents = sum(line["line_cents"] for line in lines)
    return {
        "lines": [
            {
                "sku": line["sku"],
                "quantity": line["quantity"],
                "unit_price": to_money(line["unit_cents"]),
                "line_total": to_money(line["line_cents"]),
            }
            for line in lines
        ],
        "total": to_money(total_cents),
    }


def merge_quantities(items):
    """Add up the quantity per product, in case a product is listed twice."""
    quantities = {}
    for item in items:
        quantities[item["sku"]] = quantities.get(item["sku"], 0) + item["quantity"]
    return quantities


def percent_off(unit_cents, percent):
    """The price of ONE unit after the discount, rounded to the cent, half a cent up.

    Green tea: 445 less 10% is 400.5 -> 401.
    """
    discounted = Decimal(unit_cents) * (100 - percent) / 100
    return int(discounted.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def multi_buy(unit_cents, quantity, deal_quantity, deal_cents):
    """e.g. 3 for 3.00: full sets cost the deal price, the rest the normal price."""
    sets = quantity // deal_quantity
    left_over = quantity % deal_quantity
    return sets * deal_cents + left_over * unit_cents


def apply_buy_get_free(lines, deal):
    """Buy 2, get 1 free, mixing all the deal's products together.

    For every full set of (buy + free) units, `free` units are free, and the
    free ones are the cheapest units in the cart. Six mugs: the two cheapest are free.
    """
    in_deal = [line for line in lines if line["sku"] in deal["skus"]]
    units = sum(line["quantity"] for line in in_deal)
    free_units = (units // (deal["buy"] + deal["free"])) * deal["free"]

    for line in sorted(in_deal, key=lambda line: line["unit_cents"]):  # cheapest first
        free_here = min(free_units, line["quantity"])
        line["line_cents"] -= free_here * line["unit_cents"]
        free_units -= free_here
