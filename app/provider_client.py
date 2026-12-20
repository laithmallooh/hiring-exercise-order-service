"""Everything we ask of the fulfilment provider goes through here.

The provider reserves the stock, ships the order and bills the customer the
amount we send. docs/provider-api.md describes its API.
"""

import time

import provider
from app import config, log, pricing


class OutOfStock(Exception):
    pass


class ProviderUnavailable(Exception):
    pass


class ProviderRefused(Exception):
    """The provider said our request makes no sense (422 other than out of stock): a bug on our side."""


def place_order(customer_id, reference, priced):
    """Ask the provider to create the order, trying again if it fails. Returns the provider's order.

    Every attempt uses the SAME reference. A call that timed out may still have
    created the order (the docs are wrong about this); sending the reference
    again then answers 409 duplicate_reference with that order, so we can never
    create a second order or bill the customer twice.
    """
    items = [{"sku": line["sku"], "quantity": line["quantity"]} for line in priced["lines"]]
    amount_cents = pricing.to_cents(priced["total"])  # not int(total * 100): 19.99 * 100 is 1998.99...
    # The provider accepts unknown products and an amount of 0, so we check before we send.
    if not items or any(item["quantity"] < 1 for item in items) or amount_cents <= 0:
        raise ProviderRefused("invalid order: %r for %r cents" % (items, amount_cents))

    for attempt in range(1, config.MAX_ATTEMPTS + 1):
        log.info("provider", "create_order", attempt=attempt, reference=reference,
                 customer=customer_id, amount_cents=amount_cents)
        try:
            reply = provider.create_order(reference, customer_id, items, amount_cents,
                                          timeout=config.PROVIDER_TIMEOUT)
        except provider.ProviderTimeout:
            log.warn("provider", "timeout", reference=reference)
            time.sleep(config.RETRY_PAUSE)
            continue

        if reply.status == 200:
            log.info("provider", "reply", status=200, provider_order=reply.body["order"]["id"])
            return reply.body["order"]
        if reply.status == 409 and reply.body.get("error") == "duplicate_reference":
            order = reply.body["order"]
            log.info("provider", "reply", status=409, error="duplicate_reference",
                     provider_order=order["id"], provider_status=order["status"])
            if order["status"] == "live":
                return order  # an earlier attempt (one that timed out) created it
            break  # this reference's order was cancelled: give up, the next try gets a new reference
        if reply.status == 422 and reply.body.get("error") == "insufficient_stock":
            log.info("provider", "reply", status=422, error="insufficient_stock", sku=reply.body.get("sku"))
            # The provider keeps holding the lines it reserved before the missing one
            # (the docs say it reserves nothing). Give that stock back.
            released = provider.release(reference)
            log.info("provider", "release", reference=reference, status=released.status,
                     released=released.body.get("released"))
            raise OutOfStock(reply.body.get("sku"))
        if reply.status == 422:
            log.error("provider", "reply", status=422, error=reply.body.get("error"))
            raise ProviderRefused(reply.body.get("error"))
        if reply.status == 429:
            log.warn("provider", "reply", status=429, retry_after=reply.retry_after)
        else:
            log.warn("provider", "reply", status=reply.status)
        time.sleep(config.RETRY_PAUSE)

    undo_if_created(reference)
    raise ProviderUnavailable()


def undo_if_created(reference):
    """We are about to tell the customer the order failed. A call that timed out may
    still have created it, so look it up and, if it is there, cancel and refund it:
    nobody pays for an order they were told failed."""
    reply = provider.find_order(reference)
    if reply.status == 200 and reply.body["order"]["status"] == "live":
        log.warn("provider", "undo_timed_out_order", reference=reference, provider_order=reply.body["order"]["id"])
        cancel_and_refund(reply.body["order"]["id"])


def cancel_and_refund(provider_order_id):
    """Cancel an order at the provider (the stock goes back) and give the customer their money back."""
    reply = provider.cancel_order(provider_order_id)
    log.info("provider", "cancel_order", provider_order=provider_order_id, status=reply.status)
    reply = provider.set_amount(provider_order_id, 0)
    log.info("provider", "set_amount", provider_order=provider_order_id, amount_cents=0, status=reply.status)


def stock_levels(skus):
    """Units of each product the provider can still sell."""
    return {sku: provider.stock(sku) for sku in skus}
