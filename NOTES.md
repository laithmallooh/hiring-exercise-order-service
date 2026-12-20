# Notes

What was wrong, what I changed, the decisions I made and why, and what I would
still worry about. Each step is one commit, in the order I worked.

## How I worked

1. I read the brief, the code, the log, the database and the provider's state
   before changing anything, and found a root cause for every complaint in the
   data (counts below).
2. The provider docs are out of date, so I tested the provider instead of trusting
   them. `tools/try_provider.py` holds the experiments; run it with
   `uv run python tools/try_provider.py`.
3. Then I fixed it one step at a time, each with tests that fail on the old code.
   At the end, `uv run pytest` gives **61 passed** (27 at the start).

## What the provider really does (tools/try_provider.py)

| The docs say | What the sandbox does |
|---|---|
| A request that timed out was not processed | It often **was**: the order exists, is live and is billed. That week 54 of 84 timeouts created an order. |
| Never send a reference twice | Sending one again is safe: **409 `duplicate_reference` with the existing order in the body**. A reference that got 429 or 422 can be used again. |
| 422 out of stock: no stock is reserved | The lines **before** the missing product stay held until `release(reference)`. |
| The 429 limit is per request | It is **global**: during the wait every `create_order` gets 429, and **each call made too early starts the whole wait again**. |
| 422 `invalid_items` for bad requests | Unknown products and an amount of 0 are **accepted**. |

## The complaints and their causes

| # | Complaint | Cause | Fix |
|---|---|---|---|
| 1 | Charged twice | A timed-out call created an order; the retry used a new reference and made a second one | One reference per purchase |
| 2 | "Failed", then charged 4 times | Three timeouts each made an order, we answered 503, the customer's retry made a fourth | Same, plus undoing orders made by timeouts when we answer 503 |
| 3 | Totals off by a cent | Percent off was taken from the whole line with float rounding; `int(19.99 * 100)` is 1998 | Pricing in whole cents |
| 4 | Six mugs, paid for five | Only one mug was ever free | One free per three, cheapest first |
| 5 | Grinder "out of stock" | 5 grinders held by refused orders, 3 more in orders made by timeouts | `release()` after a 422; the repair frees the rest |
| 6 | 31 orders failed at lunchtime | We ignored `retry_after=30` and called every 50 ms, which restarted the wait for 7 minutes | One wait for the whole service; 503 with `Retry-After` |
| 7 | Report counted cancelled orders | No status filter | Count confirmed orders only |

Three more problems were not in the complaints:
- **Two identical requests at the same moment** made two orders (1022/1023, 1277/1278, 1357/1358).
- **Credit above 25.00:** 30.00 and 40.00 had been given.
- **`charged` was our total,** not what the provider billed.

## What I changed

- **Pricing** (`app/pricing.py`): everything is computed in integer cents.
  - Percent off rounds the price of one unit half up (`Decimal`), then multiplies.
  - The mug deal gives `floor(mugs / 3)` free units, the cheapest across sizes.
  - The provider is sent the exact cents.
  - Money only turns back into `19.99` at the end, so the API is unchanged.
- **One purchase, one provider order** (`app/orders.py`, `app/db.py`, `app/provider_client.py`):
  - A `purchases` table, keyed on customer + request_id, is written **before** the provider is called. It holds the one reference used for every attempt and every retry by the customer.
  - A `duplicate_reference` reply with a live order means an earlier attempt made it: we keep it.
  - The same request_id with a different cart gets 409.
  - A lock per purchase makes two identical requests at the same moment give one 201 and one 200. A unique index on `orders.provider_order_id` is the backstop across processes.
  - `charged` is what the provider billed.
- **Out of stock** releases what the provider still holds under that reference, then answers 409.
  - Any other 422 is our bug: logged, and answered 502.
  - We check items and the amount ourselves, because the provider does not.
- **Waiting** (`provider_client`): one "do not call before" time for the whole service.
  - A wait of 2 s or less is sat out.
  - A longer one gets 503 at once, with `Retry-After` rounded up, and no call to the provider.
  - Every call counts toward the 3 attempts.
- **Cancelling** only counts if the provider cancelled (200 or 409 `already_cancelled`) **and** refunded (200). Otherwise the order stays confirmed and the API answers 503; cancelling again finishes the job.
- **Shop credit** is refused (409) if it would pass 25.00, compared in cents. The check and the insert are in one transaction.
- **The report** counts confirmed orders only.
- **The repair** (`app/repair.py`): see below.

## Decisions and why

- **Three failed attempts still answer 503, as the existing test and the README expect.**
  - A timed-out call may have created the order anyway, so before answering we look it up (`find_order`) and, if it is there, cancel and refund it.
  - The customer was told it failed, so they must not pay for it. The purchase then gets a new reference, so pressing Buy again works.
  - The repair applies the same rule to the orders this happened to last week (decision D3 below).
- **D1: customers who were billed 1–4 cents too little** (220 orders, 2.87 in all) are **not** billed again.
  - Taking extra money weeks later, for cents, costs more trust than it is worth.
  - So on these orders `total` is the correct price-list price and `charged` is what the provider really billed, which is a little less. "Nobody pays more than their orders cost" still holds.
  - The daily report's `revenue` is the sum of totals, the value sold at list prices. It is 2.87 more over the week than the money received. Finance should know this.
- **D2: credit above 25.00** is brought down to 25.00 by a negative adjustment with a note, because the README says a customer never holds more.
- **D3: the 7 purchases where we answered 503 but the provider billed the customer** (13 orders, 175.96) are cancelled and refunded.
  - The customer was told it failed, and at least one of them (cust-0115) bought the same cart again.
- **The purchases table is separate from `orders`.**
  - `orders.provider_order_id` cannot be empty, so a purchase that has not reached the provider yet cannot live there.
  - A unique key on `orders(customer_id, request_id)` would fail on the old database, which already has duplicate pairs.
- **Every provider call goes through the 429 wait,** not only `create_order`. I only proved the wait applies to `create_order`, so for the others this is the cautious choice. The repair sits out a wait of any length, because nobody is waiting for it.
- **The sandbox sometimes fails to save its state file on Windows** (`PermissionError`). The call's outcome is then unknown, like a timeout, so it is treated the same way: retried, with the same reference.

## The repair

`uv run python -m app.repair`. Each step compares our database with the
provider's orders **as they are now** and fixes only what is still wrong. It
never uses order numbers or the log. So a second run changes nothing, and a run
that stopped half way can simply be run again (there is a test for both).

1. **Duplicate purchases:** the oldest confirmed order stays; the others are cancelled and refunded.
2. **Provider orders that back no confirmed order of ours,** live or still billed: cancelled and refunded. This covers both "made by a timeout" and "we cancelled, they did not".
3. **Our confirmed orders whose provider order is cancelled or missing:** cancelled too, so nothing is billed. This didn't happen this week; support would need to tell those customers.
4. **Held stock under a reference that is not a live order:** released.
5. **Every order is repriced.**
   - Billed more than the price: the provider amount is lowered, and the difference goes back.
   - Billed less: left as it is (D1).
   - `charged` = what was billed.
6. **Credit above 25.00:** brought down to 25.00.
7. **A final check of all of this.** It exits with 1 and lists the problems if anything is still wrong.

On `data/`, the first run did exactly what my investigation predicted:
- 3 duplicate orders cancelled
- 54 orders made by timeouts cancelled, **1,136.03 refunded**
- 22 holds released, which puts 8 grinders back on sale
- 208 orders repriced
- 19 mug orders overbilled, **135.00 paid back**
- 2 credit balances capped

The second run changed nothing. The service then started on the repaired
database and took an order. Afterwards I put `data/` back with
`tools/reset_data.py`, so the repo holds the data exactly as we got it.

## What I would still worry about

- **The lock and the wait live inside one process.** With several workers, each has its own wait; the unique keys still prevent double orders, but the provider would see more early calls.
- **The lock table grows by one small entry per purchase** while the service runs.
- **A timeout followed by a long 429 wait:** `find_order` waits behind the gate, so an order made by that timeout is not undone at once. The repair finds it, but it should be run regularly (or as a scheduled job), not once.
- **A timed-out order that the provider creates *after* our `find_order`** would also be left for the repair. I saw no sign of late creation, but I could not rule it out.
- **I don't know whether `cancel_order`, `set_amount` and `release` are rate-limited.** I treated them as if they were.
- **The provider bills whatever amount we send,** so a pricing bug bills customers directly. A check that `amount_cents` matches the price list just before sending would be cheap insurance.
- **Money is still stored as REAL in SQLite.** It is converted through cents at every step, but INTEGER cents columns would be safer. I left them to keep the database and API unchanged.
- **The second week of data is unseen.** The repair only relies on the rules, not on this week's numbers, and its test builds every kind of problem from scratch.
