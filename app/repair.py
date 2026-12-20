"""Puts right the orders that are already wrong.

Run it with:

    uv run python -m app.repair

It works on the database named by ORDERS_DB, the provider state named by
PROVIDER_STATE and the log named by SERVICE_LOG (by default the files in data/).

Every step looks at how things are NOW (our database next to the provider's
orders) and fixes only what is still wrong. It never depends on order numbers
or on the log. So it is safe to run twice, and safe to run again after it
stopped half way: the second run just finishes the job.

The steps:
  1. Duplicate purchases: one customer + request_id with more than one
     confirmed order. Keep the oldest; cancel and refund the others.
  2. Provider orders that back no confirmed order of ours (made by a call that
     timed out, or ours was cancelled but theirs was not): cancel and refund.
  3. Our confirmed orders whose provider order is cancelled or missing: they
     cannot be shipped, so cancel ours too and make sure nothing is billed.
  4. Held stock that belongs to no live order: release it.
  5. Prices: work out every order again with the price list. If the provider
     billed more than the order costs, bill the correct amount (the difference
     goes back). If it billed less, leave it: we do not take more money after
     the fact. `charged` is always what the provider billed.
  6. Shop credit above 25.00: a negative adjustment brings it down to 25.00.
  7. Check that everything is now right, and print what was done.
"""

import math

import provider
from app import clock, db, log, pricing, provider_client
from app.db import CREDIT_LIMIT_CENTS
from app.pricing import to_cents, to_money

WAIT_AS_LONG_AS_NEEDED = math.inf  # nobody is waiting for the repair, so we sit out any 429 wait


# --- Reading the two sides -------------------------------------------------------------

def our_orders():
    """All our orders, oldest first."""
    connection = db.connect()
    ids = [row["id"] for row in connection.execute("SELECT id FROM orders ORDER BY id")]
    connection.close()
    return [db.get_order(order_id) for order_id in ids]


def provider_orders():
    """The provider's orders, by id."""
    reply = provider_client.safe_call(provider.list_orders, longest_wait=WAIT_AS_LONG_AS_NEEDED)
    return {order["id"]: order for order in reply.body["orders"]}


# --- Changing things, one place each ----------------------------------------------------

def cancel_at_provider(provider_order_id):
    provider_client.cancel_and_refund(provider_order_id, longest_wait=WAIT_AS_LONG_AS_NEEDED)


def cancel_ours(order_id):
    db.mark_cancelled(order_id)  # status 'cancelled', charged 0


def set_billed(provider_order_id, amount_cents):
    provider_client.set_amount(provider_order_id, amount_cents, longest_wait=WAIT_AS_LONG_AS_NEEDED)


def give_reference_a_rest(reference):
    """If a purchase of ours still uses this reference, give it a new one: its
    order is cancelled now, and a retry by the customer must start afresh."""
    connection = db.connect()
    rows = connection.execute("SELECT customer_id, request_id FROM purchases WHERE reference = ?",
                              (reference,)).fetchall()
    connection.close()
    for row in rows:
        db.new_reference(row["customer_id"], row["request_id"])


# --- The steps ----------------------------------------------------------------------------

def cancel_duplicate_purchases(done):
    """Step 1: one purchase, one order. The oldest confirmed order stays."""
    kept = {}
    for order in our_orders():
        if order["status"] != "confirmed":
            continue
        purchase = (order["customer_id"], order["request_id"])
        if purchase not in kept:
            kept[purchase] = order["order_id"]
            continue
        cancel_at_provider(order["provider_order_id"])
        cancel_ours(order["order_id"])
        log.info("repair", "duplicate_cancelled", order=order["order_id"], kept=kept[purchase])
        done.append("order %d was a second order for the purchase of order %d: cancelled and refunded"
                    % (order["order_id"], kept[purchase]))


def cancel_provider_orders_without_ours(done):
    """Step 2: every live (or still billed) provider order must back a confirmed order of ours."""
    backed = {order["provider_order_id"] for order in our_orders() if order["status"] == "confirmed"}
    for provider_order in provider_orders().values():
        if provider_order["id"] in backed:
            continue
        if provider_order["status"] == "cancelled" and provider_order["amount_cents"] == 0:
            continue  # already as it should be
        cancel_at_provider(provider_order["id"])
        give_reference_a_rest(provider_order["reference"])
        log.info("repair", "provider_order_cancelled", provider_order=provider_order["id"],
                 customer=provider_order["customer_id"], refunded_cents=provider_order["amount_cents"])
        done.append("provider order %s (%s) backed no order of ours: cancelled, %.2f refunded"
                    % (provider_order["id"], provider_order["customer_id"], provider_order["amount_cents"] / 100))


def cancel_ours_without_provider_order(done):
    """Step 3: a confirmed order of ours whose provider order is cancelled or gone cannot ship."""
    at_provider = provider_orders()
    for order in our_orders():
        if order["status"] != "confirmed":
            continue
        provider_order = at_provider.get(order["provider_order_id"])
        if provider_order is not None and provider_order["status"] == "live":
            continue
        if provider_order is not None:
            cancel_at_provider(provider_order["id"])  # makes sure nothing is still billed
        cancel_ours(order["order_id"])
        log.warn("repair", "order_cancelled_no_live_provider_order", order=order["order_id"],
                 customer=order["customer_id"])
        done.append("order %d had no live provider order: cancelled (support should tell %s)"
                    % (order["order_id"], order["customer_id"]))


def release_dead_holds(done):
    """Step 4: stock held under a reference that is not a live order (left by an out-of-stock refusal)."""
    live_references = {o["reference"] for o in provider_orders().values() if o["status"] == "live"}
    holds = provider_client.safe_call(provider.list_holds, longest_wait=WAIT_AS_LONG_AS_NEEDED).body["holds"]
    for hold in holds:
        if hold["reference"] in live_references:
            continue
        provider_client.safe_call(provider.release, hold["reference"], longest_wait=WAIT_AS_LONG_AS_NEEDED)
        items = ",".join("%s:%d" % (item["sku"], item["quantity"]) for item in hold["items"])
        log.info("repair", "hold_released", reference=hold["reference"], items=items)
        done.append("released stock held under %s: %s" % (hold["reference"], items))


def reprice(done):
    """Step 5: every order costs what the price list says; nobody is billed more than that."""
    at_provider = provider_orders()
    for order in our_orders():
        priced = pricing.price_cart([{"sku": line["sku"], "quantity": line["quantity"]} for line in order["lines"]])
        if to_cents(priced["total"]) != to_cents(order["total"]) or prices_differ(order["lines"], priced["lines"]):
            save_prices(order["order_id"], priced)
            log.info("repair", "repriced", order=order["order_id"], old_total=order["total"], total=priced["total"])
            done.append("order %d repriced: %.2f -> %.2f" % (order["order_id"], order["total"], priced["total"]))
        if order["status"] != "confirmed":
            continue

        provider_order = at_provider[order["provider_order_id"]]
        billed = provider_order["amount_cents"]
        correct = to_cents(priced["total"])
        if billed > correct:
            set_billed(provider_order["id"], correct)  # the provider pays the difference back
            log.info("repair", "refunded_overcharge", order=order["order_id"], cents=billed - correct)
            done.append("order %d was billed %.2f, costs %.2f: %.2f paid back"
                        % (order["order_id"], billed / 100, correct / 100, (billed - correct) / 100))
            billed = correct
        if to_cents(order["charged"]) != billed:
            set_charged(order["order_id"], to_money(billed))


def prices_differ(old_lines, new_lines):
    old = {(line["sku"], to_cents(line["unit_price"]), to_cents(line["line_total"])) for line in old_lines}
    new = {(line["sku"], to_cents(line["unit_price"]), to_cents(line["line_total"])) for line in new_lines}
    return old != new


def save_prices(order_id, priced):
    connection = db.connect()
    for line in priced["lines"]:
        connection.execute("UPDATE order_lines SET unit_price = ?, line_total = ? WHERE order_id = ? AND sku = ?",
                           (line["unit_price"], line["line_total"], order_id, line["sku"]))
    connection.execute("UPDATE orders SET total = ? WHERE id = ?", (priced["total"], order_id))
    connection.commit()
    connection.close()


def set_charged(order_id, charged):
    connection = db.connect()
    connection.execute("UPDATE orders SET charged = ? WHERE id = ?", (charged, order_id))
    connection.commit()
    connection.close()


def cap_credit(done):
    """Step 6: nobody holds more than 25.00 of shop credit."""
    connection = db.connect()
    balances = connection.execute("SELECT customer_id, SUM(amount) AS balance FROM credits GROUP BY customer_id").fetchall()
    for row in balances:
        above = to_cents(row["balance"]) - CREDIT_LIMIT_CENTS
        if above <= 0:
            continue
        connection.execute(
            "INSERT INTO credits (customer_id, amount, note, created_at) VALUES (?, ?, ?, ?)",
            (row["customer_id"], -to_money(above), "Repair: credit above the 25.00 limit taken back", clock.timestamp()),
        )
        log.info("repair", "credit_capped", customer=row["customer_id"], removed=to_money(above))
        done.append("%s held %.2f of credit: brought down to 25.00" % (row["customer_id"], row["balance"]))
    connection.commit()
    connection.close()


# --- Checking the result ---------------------------------------------------------------------

def problems():
    """Everything that is still wrong. Empty when the data is right."""
    found = []
    at_provider = provider_orders()
    orders = our_orders()
    confirmed = [order for order in orders if order["status"] == "confirmed"]

    purchases = [(order["customer_id"], order["request_id"]) for order in confirmed]
    if len(purchases) != len(set(purchases)):
        found.append("a purchase has more than one confirmed order")

    for order in orders:
        priced = pricing.price_cart([{"sku": line["sku"], "quantity": line["quantity"]} for line in order["lines"]])
        if to_cents(priced["total"]) != to_cents(order["total"]):
            found.append("order %d: total is not the price-list price" % order["order_id"])
        provider_order = at_provider.get(order["provider_order_id"])
        if order["status"] == "confirmed":
            if provider_order is None or provider_order["status"] != "live":
                found.append("order %d: confirmed, but no live provider order" % order["order_id"])
            elif provider_order["amount_cents"] != to_cents(order["charged"]):
                found.append("order %d: charged is not what the provider billed" % order["order_id"])
            elif to_cents(order["charged"]) > to_cents(order["total"]):
                found.append("order %d: billed more than it costs" % order["order_id"])
        elif to_cents(order["charged"]) != 0 or (provider_order and provider_order["amount_cents"] != 0):
            found.append("order %d: cancelled, but still billed" % order["order_id"])

    backed = {order["provider_order_id"] for order in confirmed}
    for provider_order in at_provider.values():
        if provider_order["id"] not in backed and (provider_order["status"] == "live" or provider_order["amount_cents"]):
            found.append("provider order %s: billed or live without a confirmed order" % provider_order["id"])

    live_references = {o["reference"] for o in at_provider.values() if o["status"] == "live"}
    holds = provider_client.safe_call(provider.list_holds, longest_wait=WAIT_AS_LONG_AS_NEEDED).body["holds"]
    for hold in holds:
        if hold["reference"] not in live_references:
            found.append("stock still held under %s" % hold["reference"])

    connection = db.connect()
    for row in connection.execute("SELECT customer_id, SUM(amount) AS balance FROM credits GROUP BY customer_id"):
        if to_cents(row["balance"]) > CREDIT_LIMIT_CENTS:
            found.append("%s holds more than 25.00 of credit" % row["customer_id"])
    connection.close()
    return found


def main():
    db.init()  # adds the purchases table and the unique index to an old database
    log.info("repair", "started")
    done = []
    for step in (cancel_duplicate_purchases, cancel_provider_orders_without_ours,
                 cancel_ours_without_provider_order, release_dead_holds, reprice, cap_credit):
        before = len(done)
        step(done)
        print("%-40s %d change(s)" % (step.__name__, len(done) - before))

    still_wrong = problems()
    log.info("repair", "finished", changes=len(done), problems=len(still_wrong))
    print("\n%d change(s) in all." % len(done))
    if still_wrong:
        print("STILL WRONG:")
        for problem in still_wrong:
            print("  " + problem)
        raise SystemExit(1)
    print("Checked: every confirmed order has one live provider order billed what it costs or less, "
          "nothing else is billed, no stock is held, no credit is above 25.00.")
    return done


if __name__ == "__main__":
    main()
