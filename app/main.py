"""The HTTP API. Start it with: uv run uvicorn app.main:app"""

import re

from fastapi import FastAPI, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field

from app import clock, db, log, orders, pricing, provider_client, reports
from app.catalog import PRODUCTS

app = FastAPI(title="Order service")
db.init()


class Item(BaseModel):
    sku: str
    quantity: int = Field(gt=0, le=1000)


class Cart(BaseModel):
    items: list[Item] = Field(min_length=1)


class OrderRequest(BaseModel):
    customer_id: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=64)
    items: list[Item] = Field(min_length=1)


class CreditRequest(BaseModel):
    amount: float = Field(gt=0, le=1000)
    note: str = Field(min_length=1, max_length=200)


def check_items(items):
    """Turn the request's items into plain dicts, refusing unknown products.

    A product listed twice counts as one line, so its added-up quantity must
    also be 1,000 or less.
    """
    for item in items:
        if item.sku not in PRODUCTS:
            raise HTTPException(status_code=422, detail="Unknown product: " + item.sku)
    items = [{"sku": item.sku, "quantity": item.quantity} for item in items]
    for sku, quantity in pricing.merge_quantities(items).items():
        if quantity > 1000:
            raise HTTPException(status_code=422, detail="More than 1000 of " + sku)
    return items


# --- Prices and stock ----------------------------------------------------------------

@app.post("/price")
def price(cart: Cart):
    """What would this cart cost? Nothing is ordered."""
    return pricing.price_cart(check_items(cart.items))


@app.get("/stock")
def stock():
    """Units of each product that can still be ordered."""
    return provider_client.stock_levels(list(PRODUCTS))


# --- Orders ------------------------------------------------------------------------

@app.post("/orders", status_code=201)
def create_order(request: OrderRequest, response: Response):
    """Create an order. 201 if it is new, 200 if this request was seen before."""
    items = check_items(request.items)
    try:
        order, created = orders.create_order(request.customer_id, request.request_id, items)
    except orders.OutOfStock as refused:
        log.info("api", "response", status=409, customer=request.customer_id, request_id=request.request_id)
        raise HTTPException(status_code=409, detail="Out of stock: " + str(refused))
    except orders.DifferentCart:
        log.info("api", "response", status=409, customer=request.customer_id, request_id=request.request_id)
        raise HTTPException(status_code=409, detail="This request_id was already used with a different cart")
    except orders.ProviderRefused as refused:
        log.error("api", "response", status=502, customer=request.customer_id, request_id=request.request_id)
        raise HTTPException(status_code=502, detail="The fulfilment provider refused the order: " + str(refused))
    except orders.ProviderBusy as busy:
        log.info("api", "response", status=503, retry_after=busy.retry_after,
                 customer=request.customer_id, request_id=request.request_id)
        raise HTTPException(status_code=503, detail="The fulfilment provider is busy",
                            headers={"Retry-After": str(busy.retry_after)})
    except orders.ProviderUnavailable:
        log.info("api", "response", status=503, customer=request.customer_id, request_id=request.request_id)
        raise HTTPException(status_code=503, detail="Could not reach the fulfilment provider")
    if not created:
        response.status_code = 200
    log.info("api", "response", status=response.status_code or 201, order=order["order_id"])
    return order


@app.get("/orders/{order_id}")
def get_order(order_id: int = Path(gt=0, le=2**31)):
    order = db.get_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="No such order")
    return order


@app.post("/orders/{order_id}/cancel")
def cancel_order(order_id: int = Path(gt=0, le=2**31)):
    """The customer cancels an order: the stock goes back and they are refunded."""
    try:
        return orders.cancel_order(order_id)
    except orders.NoSuchOrder:
        raise HTTPException(status_code=404, detail="No such order")
    except orders.ProviderBusy as busy:
        raise HTTPException(status_code=503, detail="The fulfilment provider is busy",
                            headers={"Retry-After": str(busy.retry_after)})
    except orders.ProviderUnavailable:
        raise HTTPException(status_code=503, detail="Could not cancel at the fulfilment provider; try again")


# --- Customers ----------------------------------------------------------------------

@app.get("/customers/{customer_id}")
def get_customer(customer_id: str):
    """A customer's orders and their shop credit."""
    return {
        "customer_id": customer_id,
        "credit": db.credit_balance(customer_id),
        "orders": db.orders_of_customer(customer_id),
    }


@app.post("/customers/{customer_id}/credit")
def add_credit(customer_id: str, credit: CreditRequest):
    """Support staff give a customer shop credit, for example to say sorry."""
    try:
        balance = db.add_credit(customer_id, credit.amount, credit.note)
    except db.CreditLimit:
        log.info("credit", "refused", customer=customer_id, amount=credit.amount, reason="above_limit")
        raise HTTPException(status_code=409, detail="A customer may not hold more than 25.00 of shop credit")
    log.info("credit", "added", customer=customer_id, amount=credit.amount)
    return {"customer_id": customer_id, "credit": balance}


# --- Reports ------------------------------------------------------------------------

@app.get("/reports/daily")
def daily_report(date: str = Query(default=None)):
    """Orders and revenue for one day (default: today). date looks like 2026-11-03."""
    date = date or clock.today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(status_code=422, detail="date must look like 2026-11-03")
    return reports.daily(date)
