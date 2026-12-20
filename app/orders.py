"""Creates and cancels orders."""

from app import db, log, pricing, provider_client
from app.provider_client import OutOfStock, ProviderUnavailable  # noqa: F401  (main.py catches these)


class NoSuchOrder(Exception):
    pass


def create_order(customer_id, request_id, items):
    """Returns (order, created). created is False if the order already existed."""
    log.info("orders", "request", customer=customer_id, request_id=request_id,
             items=",".join("%s:%d" % (item["sku"], item["quantity"]) for item in items))

    existing = db.find_order(customer_id, request_id)
    if existing is not None:
        log.info("orders", "seen_before", order=existing["order_id"])
        return existing, False

    priced = pricing.price_cart(items)
    try:
        provider_order = provider_client.place_order(customer_id, priced)
    except OutOfStock as refused:
        log.info("orders", "refused", reason="out_of_stock", sku=refused)
        raise
    except ProviderUnavailable:
        log.error("orders", "failed", reason="provider_unavailable", customer=customer_id, request_id=request_id)
        raise

    order_id = db.save_order(customer_id, request_id, provider_order["id"], priced["lines"], priced["total"])
    log.info("orders", "stored", order=order_id, total=priced["total"], provider_order=provider_order["id"])
    return db.get_order(order_id), True


def cancel_order(order_id):
    """The customer changed their mind. Cancelling twice is fine."""
    order = db.get_order(order_id)
    if order is None:
        raise NoSuchOrder()
    if order["status"] == "cancelled":
        return order
    provider_client.cancel_and_refund(order["provider_order_id"])
    db.mark_cancelled(order_id)
    log.info("orders", "cancelled", order=order_id)
    return db.get_order(order_id)
