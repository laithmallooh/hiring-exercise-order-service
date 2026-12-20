"""Everything we ask of the fulfilment provider goes through here.

The provider reserves the stock, ships the order and bills the customer the
amount we send. docs/provider-api.md describes its API.
"""

import time
import uuid

import provider
from app import config, log, pricing


class OutOfStock(Exception):
    pass


class ProviderUnavailable(Exception):
    pass


def place_order(customer_id, priced):
    """Ask the provider to create the order, trying again if it fails. Returns the provider's order."""
    items = [{"sku": line["sku"], "quantity": line["quantity"]} for line in priced["lines"]]
    amount_cents = pricing.to_cents(priced["total"])  # not int(total * 100): 19.99 * 100 is 1998.99...

    for attempt in range(1, config.MAX_ATTEMPTS + 1):
        reference = uuid.uuid4().hex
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
        if reply.status == 422:
            log.info("provider", "reply", status=422, error=reply.body["error"], sku=reply.body.get("sku"))
            raise OutOfStock(reply.body.get("sku"))
        if reply.status == 429:
            log.warn("provider", "reply", status=429, retry_after=reply.retry_after)
        else:
            log.warn("provider", "reply", status=reply.status)
        time.sleep(config.RETRY_PAUSE)

    raise ProviderUnavailable()


def cancel_and_refund(provider_order_id):
    """Cancel an order at the provider (the stock goes back) and give the customer their money back."""
    reply = provider.cancel_order(provider_order_id)
    log.info("provider", "cancel_order", provider_order=provider_order_id, status=reply.status)
    reply = provider.set_amount(provider_order_id, 0)
    log.info("provider", "set_amount", provider_order=provider_order_id, amount_cents=0, status=reply.status)


def stock_levels(skus):
    """Units of each product the provider can still sell."""
    return {sku: provider.stock(sku) for sku in skus}
