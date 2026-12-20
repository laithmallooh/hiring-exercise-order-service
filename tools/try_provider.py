"""A scratch file for asking the provider's sandbox questions.

    uv run python tools/try_provider.py

Change it however you like. It starts from an empty sandbox kept in memory, so
nothing in data/ is touched. docs/provider-api.md lists what you can call.

Each experiment below checks one thing the docs claim, because the docs are
known to be out of date.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402,F401  (checks the Python version)
import provider  # noqa: E402

KETTLE = [{"sku": "KETTLE", "quantity": 1}]


def title(text):
    print("\n=== " + text)


def show(label, value):
    print("  %-42s %s" % (label, value))


def orders_of(customer):
    return [(o["id"], o["reference"], o["status"], o["amount_cents"])
            for o in provider.list_orders(customer).body["orders"]]


def try_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as error:  # noqa: BLE001  (we want to see what is raised)
        return "%s: %s" % (type(error).__name__, error)


# --- 1. Timeouts: is a timed-out request really not processed? ----------------------
title("1. Timeouts")
provider.reset()
provider.set_plan(["timeout"])
show("create_order with plan timeout", try_call(provider.create_order, "t-1", "c-t", KETTLE, 1999))
show("find_order('t-1') afterwards", try_call(provider.find_order, "t-1"))
show("orders of c-t", orders_of("c-t"))
show("kettles left (started at 1000)", provider.stock("KETTLE"))
show("calls()", provider.calls())

# Several timeouts in a row: always created, or only sometimes?
provider.reset()
provider.set_plan(["timeout"] * 10)
for n in range(10):
    try_call(provider.create_order, "tt-%d" % n, "c-tt", KETTLE, 1999)
show("10 timeouts -> orders created", len(orders_of("c-tt")))

# With a short timeout and a "slow" reply (0.3 s): does our timeout argument matter?
provider.reset()
provider.set_plan(["slow"])
show("slow reply, timeout=0.1", try_call(provider.create_order, "s-1", "c-s", KETTLE, 1999, timeout=0.1))
time.sleep(0.5)
show("find_order('s-1') after 0.5 s", try_call(provider.find_order, "s-1"))

# --- 2. Re-using a reference -------------------------------------------------------
title("2. Duplicate references")
provider.reset()
show("first create r-1", provider.create_order("r-1", "c-r", KETTLE, 1999))
show("same reference, same request", provider.create_order("r-1", "c-r", KETTLE, 1999))
show("same reference, other amount", provider.create_order("r-1", "c-r", KETTLE, 500))
show("same reference, other customer", provider.create_order("r-1", "c-other", KETTLE, 1999))
show("orders of c-r", orders_of("c-r"))

# After a timeout that did create the order: does a resend with the same reference
# get the existing order back, or 409?
provider.reset()
provider.set_plan(["timeout"])
try_call(provider.create_order, "r-2", "c-r2", KETTLE, 1999)
show("resend r-2 after a timeout", provider.create_order("r-2", "c-r2", KETTLE, 1999))
show("orders of c-r2", orders_of("c-r2"))

# After a 429 (nothing created?): can the same reference be used again?
provider.reset()
provider.set_plan([("busy", 0.2)])
show("r-3 answered busy", provider.create_order("r-3", "c-r3", KETTLE, 1999))
time.sleep(0.3)
show("resend r-3 after the wait", provider.create_order("r-3", "c-r3", KETTLE, 1999))

# After a 422: can the same reference be used again?
provider.reset(stock={"GRINDER": 0})
show("r-4 refused (no grinders)", provider.create_order("r-4", "c-r4", [{"sku": "GRINDER", "quantity": 1}], 3490))
show("resend r-4 with a kettle instead", provider.create_order("r-4", "c-r4", KETTLE, 1999))

# --- 3. 422 insufficient stock and holds --------------------------------------------
title("3. Insufficient stock and holds")
provider.reset(stock={"GRINDER": 0, "KETTLE": 5})
reply = provider.create_order("h-1", "c-h", [{"sku": "KETTLE", "quantity": 2}, {"sku": "GRINDER", "quantity": 1}], 7480)
show("KETTLE:2 then GRINDER:1 (no grinders)", reply)
show("holds", provider.list_holds().body)
show("kettles left (started at 5)", provider.stock("KETTLE"))
show("release('h-1')", provider.release("h-1"))
show("holds after release", provider.list_holds().body)
show("kettles left after release", provider.stock("KETTLE"))
show("release('h-1') again", try_call(provider.release, "h-1"))
show("release unknown reference", try_call(provider.release, "nope"))

provider.reset(stock={"GRINDER": 0, "KETTLE": 5})
provider.create_order("h-2", "c-h", [{"sku": "GRINDER", "quantity": 1}, {"sku": "KETTLE", "quantity": 2}], 7480)
show("failing SKU first: holds", provider.list_holds().body)

provider.reset(stock={"GRINDER": 1})
provider.create_order("h-3", "c-h", [{"sku": "GRINDER", "quantity": 2}], 6980)
show("asks 2 of 1 grinder: holds", provider.list_holds().body)
show("grinders left", provider.stock("GRINDER"))

provider.reset(stock={"GRINDER": 0, "KETTLE": 5})
provider.create_order("h-4", "c-h", [{"sku": "KETTLE", "quantity": 2}, {"sku": "GRINDER", "quantity": 1}], 7480)
time.sleep(2)
show("hold still there after 2 s?", provider.list_holds().body)

# Bad requests: what does the provider say?
provider.reset()
show("amount as float 19.99", try_call(provider.create_order, "b-1", "c-b", KETTLE, 19.99))
show("amount 0", try_call(provider.create_order, "b-2", "c-b", KETTLE, 0))
show("unknown sku", try_call(provider.create_order, "b-3", "c-b", [{"sku": "NOPE", "quantity": 1}], 100))

# --- 4. 429 rate limit --------------------------------------------------------------
title("4. Rate limit")
provider.reset()
provider.set_plan([("busy", 1)])
r = provider.create_order("q-1", "c-q", KETTLE, 1999)
show("first call (plan busy 1)", (r.status, r.body, r.retry_after))
r = provider.create_order("q-2", "c-q", KETTLE, 1999)
show("immediately after, other reference", (r.status, r.body, r.retry_after))
r = provider.create_order("q-3", "c-q", KETTLE, 1999)
show("again immediately", (r.status, r.body, r.retry_after))
show("find_order during the wait", provider.find_order("q-1").status)
time.sleep(1.1)
r = provider.create_order("q-4", "c-q", KETTLE, 1999)
show("1.1 s later", (r.status, r.body, r.retry_after))
time.sleep(5)
r = provider.create_order("q-5", "c-q", KETTLE, 1999)
show("5 s later", (r.status, r.body, r.retry_after))
show("calls()", provider.calls())

provider.reset()
provider.set_plan([("busy", 1)])
provider.create_order("w-1", "c-w", KETTLE, 1999)
time.sleep(1.05)
r = provider.create_order("w-2", "c-w", KETTLE, 1999)
show("waited the full 1 s, then called", (r.status, r.body, r.retry_after))

# --- 5. Cancel and set_amount -------------------------------------------------------
title("5. Cancel and set_amount")
provider.reset()
oid = provider.create_order("x-1", "c-x", KETTLE, 1999).body["order"]["id"]
show("set_amount up to 2500", provider.set_amount(oid, 2500))
show("set_amount down to 1999", provider.set_amount(oid, 1999))
show("set_amount negative", try_call(provider.set_amount, oid, -1))
show("set_amount float", try_call(provider.set_amount, oid, 19.99))
show("cancel", provider.cancel_order(oid))
show("cancel again", provider.cancel_order(oid))
show("set_amount 0 on cancelled", provider.set_amount(oid, 0))
show("kettles left (stock back?)", provider.stock("KETTLE"))
show("cancel unknown", provider.cancel_order("P-999999"))

# --- 6. Does calling too early make the wait longer? --------------------------------
title("6. Calling during the wait")
provider.reset()
provider.set_plan([("busy", 1)])
start = time.monotonic()
provider.create_order("e-1", "c-e", KETTLE, 1999)
time.sleep(0.6)
r = provider.create_order("e-2", "c-e", KETTLE, 1999)
show("at 0.6 s (too early)", (r.status, r.retry_after))
time.sleep(1.1 - (time.monotonic() - start))
r = provider.create_order("e-3", "c-e", KETTLE, 1999)
show("at 1.1 s (after the first wait)", (r.status, r.retry_after))
time.sleep(1.7 - (time.monotonic() - start))
r = provider.create_order("e-4", "c-e", KETTLE, 1999)
show("at 1.7 s", (r.status, r.retry_after))
show("calls()", provider.calls())

# --- 7. Random mode (like the real week): do all timeouts create orders? ------------
title("7. Seeded random mode")
import tempfile  # noqa: E402

for seed in (1, 2, 3):
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    provider.use_state_file(path, seed=seed)
    outcomes = {}
    for n in range(300):
        ref = "z-%d-%d" % (seed, n)
        try:
            r = provider.create_order(ref, "c-z", KETTLE, 1999, timeout=1.0)
            outcome = str(r.status)
        except PermissionError:  # Windows: the state file is briefly locked
            outcome = "save failed (Windows file lock)"
        except provider.ProviderTimeout:
            outcome = "timeout+order" if provider.find_order(ref).status == 200 else "timeout, no order"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    show("seed %d, 300 calls" % seed, outcomes)
    show("  calls() kinds", sorted({what for _, what in provider.calls()}))
