"""Creates and cancels orders."""

import sqlite3
import threading

from app import db, log, pricing, provider_client
from app.provider_client import OutOfStock, ProviderBusy, ProviderRefused, ProviderUnavailable  # noqa: F401  (main.py catches these)


class NoSuchOrder(Exception):
    pass


class DifferentCart(Exception):
    """The same customer and request_id came back with a different cart."""


# One lock per purchase (customer + request_id): two identical requests that
# arrive at the same moment are handled one after the other, so the second one
# finds the order the first one made.
_locks = {}
_locks_guard = threading.Lock()


def purchase_lock(customer_id, request_id):
    with _locks_guard:
        return _locks.setdefault((customer_id, request_id), threading.Lock())


def cart_key(items):
    """A cart as text, the same however it was listed: KETTLE:1,TEA-BLACK:2"""
    quantities = pricing.merge_quantities(items)
    return ",".join("%s:%d" % (sku, quantities[sku]) for sku in sorted(quantities))


def create_order(customer_id, request_id, items):
    """Returns (order, created). created is False if the order already existed."""
    log.info("orders", "request", customer=customer_id, request_id=request_id,
             items=",".join("%s:%d" % (item["sku"], item["quantity"]) for item in items))
    cart = cart_key(items)

    with purchase_lock(customer_id, request_id):
        existing = db.find_order(customer_id, request_id)
        if existing is not None:
            if cart_key(existing["lines"]) != cart:
                raise DifferentCart()
            log.info("orders", "seen_before", order=existing["order_id"])
            return existing, False

        # Written before we call the provider, so every attempt (and every retry
        # by the customer) uses the same reference.
        purchase = db.start_purchase(customer_id, request_id, cart)
        if purchase["cart"] != cart:
            raise DifferentCart()

        priced = pricing.price_cart(items)
        try:
            provider_order = provider_client.place_order(customer_id, purchase["reference"], priced)
        except OutOfStock as refused:
            log.info("orders", "refused", reason="out_of_stock", sku=refused)
            raise
        except ProviderUnavailable:
            log.error("orders", "failed", reason="provider_unavailable", customer=customer_id, request_id=request_id)
            db.new_reference(customer_id, request_id)  # the old one may be used up; a retry starts clean
            raise

        charged = pricing.to_money(provider_order["amount_cents"])  # what the provider really billed
        try:
            order_id = db.save_order(customer_id, request_id, provider_order["id"],
                                     priced["lines"], priced["total"], charged)
        except sqlite3.IntegrityError:
            # Another process stored this provider order first (the lock only covers one process).
            return db.find_order(customer_id, request_id), False
        log.info("orders", "stored", order=order_id, total=priced["total"], provider_order=provider_order["id"])
        return db.get_order(order_id), True


def cancel_order(order_id):
    """The customer changed their mind. Cancelling twice is fine."""
    order = db.get_order(order_id)
    if order is None:
        raise NoSuchOrder()
    if order["status"] == "cancelled":
        return order
    try:
        provider_client.cancel_and_refund(order["provider_order_id"])
    except ProviderUnavailable:
        # Not both cancelled and refunded at the provider: the order stays confirmed,
        # so what we show is still true. Cancelling again later finishes the job.
        log.error("orders", "cancel_failed", order=order_id)
        raise
    db.mark_cancelled(order_id)
    log.info("orders", "cancelled", order=order_id)
    return db.get_order(order_id)
