"""Everything we ask of the fulfilment provider goes through here.

The provider reserves the stock, ships the order and bills the customer the
amount we send. docs/provider-api.md describes its API.
"""

import math
import threading
import time

import provider
from app import config, log, pricing


# The call may or may not have happened at the provider. A timeout is one; the
# other is the sandbox failing to save its state file because Windows briefly
# locked it (seen while testing). Both are handled the same: ask again, with the
# same reference, which can never create a second order.
OUTCOME_UNKNOWN = (provider.ProviderTimeout, PermissionError)


class OutOfStock(Exception):
    pass


class ProviderUnavailable(Exception):
    pass


class ProviderBusy(ProviderUnavailable):
    """The provider asked us to wait longer than we are willing to keep the customer waiting."""

    def __init__(self, seconds):
        super().__init__("provider busy for %.1f s" % seconds)
        self.retry_after = math.ceil(seconds)  # whole seconds, rounded up, for the Retry-After header


class ProviderRefused(Exception):
    """The provider said our request makes no sense (422 other than out of stock): a bug on our side."""


# --- The provider's "please wait" (429) ----------------------------------------------
#
# The wait is for the whole service, not one request: during it the provider
# refuses every create_order, and each call made too early starts the whole
# wait again (that turned one 30-second wait into 7 minutes on 4 November).
# So we remember until when it asked us to wait, and never call before then.

_wait_until = 0.0  # time.monotonic() before which we must not call create_order
_wait_lock = threading.Lock()
SAFETY_MARGIN = 0.05  # seconds


def provider_asked_us_to_wait(seconds):
    global _wait_until
    with _wait_lock:
        _wait_until = max(_wait_until, time.monotonic() + seconds)


def seconds_to_wait():
    with _wait_lock:
        return _wait_until - time.monotonic()


def wait_for_provider(longest_wait=config.LONGEST_WAIT):
    """Call before every provider call. A short wait we sit out; a longer one we refuse.

    The repair, which nobody is waiting for, passes longest_wait=math.inf.
    """
    remaining = seconds_to_wait()
    if remaining > longest_wait:
        raise ProviderBusy(remaining)
    if remaining > 0:
        log.info("provider", "waiting", seconds=round(remaining, 2))
    while remaining > 0:
        # time.sleep can wake up a few ms early (on Windows), and one call made too
        # early restarts the provider's whole wait, so sleep a little longer.
        time.sleep(remaining + SAFETY_MARGIN)
        remaining = seconds_to_wait()


def forget_wait():
    """For tests: the sandbox was reset, so there is nothing to wait for any more."""
    global _wait_until
    with _wait_lock:
        _wait_until = 0.0


# --- Orders --------------------------------------------------------------------------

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

    try:
        return create_with_retries(customer_id, reference, items, amount_cents)
    except ProviderUnavailable:
        undo_if_created(reference)
        raise


def create_with_retries(customer_id, reference, items, amount_cents):
    """Up to MAX_ATTEMPTS calls to create_order. Every call counts, whatever it answered."""
    for attempt in range(1, config.MAX_ATTEMPTS + 1):
        wait_for_provider()
        log.info("provider", "create_order", attempt=attempt, reference=reference,
                 customer=customer_id, amount_cents=amount_cents)
        try:
            reply = provider.create_order(reference, customer_id, items, amount_cents,
                                          timeout=config.PROVIDER_TIMEOUT)
        except OUTCOME_UNKNOWN:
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
            released = safe_call(provider.release, reference)
            log.info("provider", "release", reference=reference, status=released.status,
                     released=released.body.get("released"))
            raise OutOfStock(reply.body.get("sku"))
        if reply.status == 422:
            log.error("provider", "reply", status=422, error=reply.body.get("error"))
            raise ProviderRefused(reply.body.get("error"))
        if reply.status == 429:
            log.warn("provider", "reply", status=429, retry_after=reply.retry_after)
            provider_asked_us_to_wait(reply.retry_after or config.RETRY_PAUSE)
            continue  # the next attempt starts with wait_for_provider()
        log.warn("provider", "reply", status=reply.status)
        time.sleep(config.RETRY_PAUSE)

    if seconds_to_wait() > 0:  # still asked to wait after the last attempt: say how long
        raise ProviderBusy(seconds_to_wait())
    raise ProviderUnavailable()


def undo_if_created(reference):
    """We are about to tell the customer the order failed. A call that timed out may
    still have created it, so look it up and, if it is there, cancel and refund it:
    nobody pays for an order they were told failed."""
    reply = safe_call(provider.find_order, reference)
    if reply.status == 200 and reply.body["order"]["status"] == "live":
        log.warn("provider", "undo_timed_out_order", reference=reference, provider_order=reply.body["order"]["id"])
        cancel_and_refund(reply.body["order"]["id"])


def cancel_and_refund(provider_order_id, longest_wait=config.LONGEST_WAIT):
    """Cancel an order at the provider (the stock goes back) and give the customer their money back.

    Done only when the order is cancelled (200, or 409 already_cancelled) AND its
    amount is 0. Otherwise raises ProviderUnavailable. Safe to call again.
    """
    reply = safe_call(provider.cancel_order, provider_order_id, longest_wait=longest_wait)
    log.info("provider", "cancel_order", provider_order=provider_order_id, status=reply.status)
    if reply.status not in (200, 409):
        raise ProviderUnavailable("cancel_order %s answered %s" % (provider_order_id, reply.status))
    set_amount(provider_order_id, 0, longest_wait=longest_wait)


def set_amount(provider_order_id, amount_cents, longest_wait=config.LONGEST_WAIT):
    """Change what the customer is billed for an order: lower pays back the difference."""
    reply = safe_call(provider.set_amount, provider_order_id, amount_cents, longest_wait=longest_wait)
    log.info("provider", "set_amount", provider_order=provider_order_id, amount_cents=amount_cents, status=reply.status)
    if reply.status != 200:
        raise ProviderUnavailable("set_amount %s answered %s" % (provider_order_id, reply.status))
    return reply.body["order"]


def safe_call(call, *args, longest_wait=config.LONGEST_WAIT):
    """Call the provider for something that is safe to repeat (find_order, cancel_order,
    set_amount, release, list_orders...): respect its wait, and try again after a
    timeout or a 429. Returns the reply."""
    for _ in range(config.MAX_ATTEMPTS):
        wait_for_provider(longest_wait)
        try:
            reply = call(*args)
        except OUTCOME_UNKNOWN:
            log.warn("provider", "timeout", call=call.__name__)
            time.sleep(config.RETRY_PAUSE)
            continue
        if reply.status == 429:
            log.warn("provider", "reply", call=call.__name__, status=429, retry_after=reply.retry_after)
            provider_asked_us_to_wait(reply.retry_after or config.RETRY_PAUSE)
            continue
        return reply
    raise ProviderUnavailable("%s did not answer" % call.__name__)


def stock_levels(skus):
    """Units of each product the provider can still sell."""
    return {sku: provider.stock(sku) for sku in skus}
