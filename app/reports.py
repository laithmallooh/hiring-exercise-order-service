"""The daily sales report that finance reads each morning."""

from app import db
from app.pricing import to_cents, to_money


def daily(date):
    """Orders and revenue for one day (date is text like 2026-11-03).

    Only confirmed orders count: a cancelled order was refunded, so nothing was sold.
    """
    orders = [order for order in db.orders_on(date) if order["status"] == "confirmed"]
    units = {}
    for order in orders:
        for line in order["lines"]:
            units[line["sku"]] = units.get(line["sku"], 0) + line["quantity"]
    return {
        "date": date,
        "orders": len(orders),
        "revenue": to_money(sum(to_cents(order["total"]) for order in orders)),
        "units_sold": units,
    }
