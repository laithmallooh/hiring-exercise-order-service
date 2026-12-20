"""Works out what a cart costs, applying the deals in catalog.py."""

from app.catalog import DEALS, PRODUCTS, find_deal


def price_cart(items):
    """Price a cart.

    items is a list of {"sku": ..., "quantity": ...}.
    Returns {"lines": [...], "total": ...} with one line per product:
    {"sku", "quantity", "unit_price", "line_total"}.
    """
    lines = []
    for sku, quantity in merge_quantities(items).items():
        unit_price = PRODUCTS[sku]["price"]
        deal = find_deal(sku)
        if deal is not None and deal["type"] == "percent_off":
            line_total = percent_off(unit_price, quantity, deal["percent"])
        elif deal is not None and deal["type"] == "multi_buy":
            line_total = multi_buy(unit_price, quantity, deal["quantity"], deal["price"])
        else:
            line_total = round(unit_price * quantity, 2)
        lines.append({
            "sku": sku,
            "quantity": quantity,
            "unit_price": unit_price,
            "line_total": line_total,
        })

    for deal in DEALS:
        if deal["type"] == "buy_get_free":
            apply_buy_get_free(lines, deal)

    total = round(sum(line["line_total"] for line in lines), 2)
    return {"lines": lines, "total": total}


def merge_quantities(items):
    """Add up the quantity per product, in case a product is listed twice."""
    quantities = {}
    for item in items:
        quantities[item["sku"]] = quantities.get(item["sku"], 0) + item["quantity"]
    return quantities


def percent_off(unit_price, quantity, percent):
    return round(unit_price * quantity * (1 - percent / 100), 2)


def multi_buy(unit_price, quantity, deal_quantity, deal_price):
    """e.g. 3 for 3.00: full sets cost the deal price, the rest the normal price."""
    sets = quantity // deal_quantity
    left_over = quantity % deal_quantity
    return round(sets * deal_price + left_over * unit_price, 2)


def apply_buy_get_free(lines, deal):
    """Mix and match across the deal's products, e.g. buy 2, get 1 free."""
    in_deal = [line for line in lines if line["sku"] in deal["skus"]]
    units = sum(line["quantity"] for line in in_deal)
    if units < deal["buy"] + deal["free"]:
        return

    # Enough for the deal: the cheapest one is free.
    cheapest = min(in_deal, key=unit_price_of)
    cheapest["line_total"] = round(cheapest["line_total"] - cheapest["unit_price"] * deal["free"], 2)


def unit_price_of(line):
    return line["unit_price"]
