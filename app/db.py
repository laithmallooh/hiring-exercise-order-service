"""Stores orders and customer credit in a SQLite file (see config.orders_db)."""

import sqlite3
import uuid

from app import clock, config
from app.pricing import to_cents


def connect():
    connection = sqlite3.connect(config.orders_db())
    connection.row_factory = sqlite3.Row
    return connection


def init():
    """Create the tables if they are not there yet."""
    connection = connect()
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id       TEXT NOT NULL,
            request_id        TEXT NOT NULL,
            status            TEXT NOT NULL,      -- 'confirmed' or 'cancelled'
            provider_order_id TEXT NOT NULL,
            total             REAL NOT NULL,      -- what the order costs
            charged           REAL NOT NULL,      -- what the customer has paid for it
            created_at        TEXT NOT NULL       -- 2026-11-03T14:02:11Z
        );
        CREATE TABLE IF NOT EXISTS order_lines (
            order_id   INTEGER NOT NULL REFERENCES orders (id),
            sku        TEXT NOT NULL,
            quantity   INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            line_total REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS credits (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL,
            amount      REAL NOT NULL,
            note        TEXT NOT NULL,
            created_at  TEXT NOT NULL
        );
        -- One row per purchase (customer + request_id), written BEFORE we call the
        -- provider. It keeps the one reference we use at the provider for every
        -- attempt, so a retry can never create a second order.
        CREATE TABLE IF NOT EXISTS purchases (
            customer_id TEXT NOT NULL,
            request_id  TEXT NOT NULL,
            cart        TEXT NOT NULL,      -- e.g. KETTLE:1,TEA-BLACK:2
            reference   TEXT NOT NULL,      -- our reference at the provider
            created_at  TEXT NOT NULL,
            PRIMARY KEY (customer_id, request_id)
        );
        -- A provider order belongs to at most one order of ours.
        CREATE UNIQUE INDEX IF NOT EXISTS orders_provider_order ON orders (provider_order_id);
        """
    )
    # Order numbers start at 1001.
    if connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0:
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'orders'")
        connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('orders', 1000)")
    connection.commit()
    connection.close()


# --- Orders ----------------------------------------------------------------------

def start_purchase(customer_id, request_id, cart):
    """The purchase row for this customer and request_id, made now if it is new.

    INSERT OR IGNORE + the primary key make this safe when two requests race.
    """
    connection = connect()
    connection.execute(
        "INSERT OR IGNORE INTO purchases (customer_id, request_id, cart, reference, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (customer_id, request_id, cart, uuid.uuid4().hex, clock.timestamp()),
    )
    connection.commit()
    row = connection.execute(
        "SELECT * FROM purchases WHERE customer_id = ? AND request_id = ?", (customer_id, request_id)
    ).fetchone()
    connection.close()
    return dict(row)


def new_reference(customer_id, request_id):
    """Give a purchase a fresh reference, after the old one ended without an order."""
    connection = connect()
    connection.execute(
        "UPDATE purchases SET reference = ? WHERE customer_id = ? AND request_id = ?",
        (uuid.uuid4().hex, customer_id, request_id),
    )
    connection.commit()
    connection.close()


def save_order(customer_id, request_id, provider_order_id, lines, total, charged):
    """Insert a confirmed order with its lines and return its id.

    total is what the order costs; charged is what the provider really billed.
    """
    connection = connect()
    cursor = connection.execute(
        "INSERT INTO orders (customer_id, request_id, status, provider_order_id, total, charged, created_at)"
        " VALUES (?, ?, 'confirmed', ?, ?, ?, ?)",
        (customer_id, request_id, provider_order_id, total, charged, clock.timestamp()),
    )
    order_id = cursor.lastrowid
    for line in lines:
        connection.execute(
            "INSERT INTO order_lines (order_id, sku, quantity, unit_price, line_total) VALUES (?, ?, ?, ?, ?)",
            (order_id, line["sku"], line["quantity"], line["unit_price"], line["line_total"]),
        )
    connection.commit()
    connection.close()
    return order_id


def get_order(order_id):
    """The order with this id, or None."""
    connection = connect()
    row = connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    order = to_order(connection, row)
    connection.close()
    return order


def find_order(customer_id, request_id):
    """The order this customer already made with this request_id, or None."""
    connection = connect()
    row = connection.execute(
        "SELECT * FROM orders WHERE customer_id = ? AND request_id = ?",
        (customer_id, request_id),
    ).fetchone()
    order = to_order(connection, row)
    connection.close()
    return order


def orders_of_customer(customer_id):
    """All of a customer's orders, oldest first."""
    connection = connect()
    rows = connection.execute(
        "SELECT * FROM orders WHERE customer_id = ? ORDER BY id", (customer_id,)
    ).fetchall()
    orders = [to_order(connection, row) for row in rows]
    connection.close()
    return orders


def orders_on(date):
    """The orders placed on a date (text like 2026-11-03), oldest first."""
    connection = connect()
    rows = connection.execute(
        "SELECT * FROM orders WHERE substr(created_at, 1, 10) = ? ORDER BY id", (date,)
    ).fetchall()
    orders = [to_order(connection, row) for row in rows]
    connection.close()
    return orders


def mark_cancelled(order_id):
    """The order is cancelled and the customer has their money back."""
    connection = connect()
    connection.execute("UPDATE orders SET status = 'cancelled', charged = 0 WHERE id = ?", (order_id,))
    connection.commit()
    connection.close()


def to_order(connection, row):
    if row is None:
        return None
    lines = connection.execute(
        "SELECT sku, quantity, unit_price, line_total FROM order_lines WHERE order_id = ? ORDER BY rowid",
        (row["id"],),
    ).fetchall()
    return {
        "order_id": row["id"],
        "customer_id": row["customer_id"],
        "request_id": row["request_id"],
        "status": row["status"],
        "provider_order_id": row["provider_order_id"],
        "created_at": row["created_at"],
        "lines": [dict(line) for line in lines],
        "total": row["total"],
        "charged": row["charged"],
    }


# --- Customer credit ---------------------------------------------------------------

CREDIT_LIMIT_CENTS = 2500  # a customer never holds more than 25.00 of shop credit


class CreditLimit(Exception):
    """The credit would take the customer above the limit."""


def add_credit(customer_id, amount, note):
    """Give a customer credit to spend in the shop. Returns the new balance.

    Refused with CreditLimit if it would take them above 25.00. The check and
    the insert are one transaction, so two grants at the same moment cannot
    both slip under the limit.
    """
    connection = connect()
    connection.isolation_level = None  # we run the transaction ourselves
    try:
        connection.execute("BEGIN IMMEDIATE")  # nobody else writes until we are done
        balance = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM credits WHERE customer_id = ?", (customer_id,)
        ).fetchone()[0]
        if to_cents(balance) + to_cents(amount) > CREDIT_LIMIT_CENTS:
            connection.execute("ROLLBACK")
            raise CreditLimit()
        connection.execute(
            "INSERT INTO credits (customer_id, amount, note, created_at) VALUES (?, ?, ?, ?)",
            (customer_id, amount, note, clock.timestamp()),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()
    return credit_balance(customer_id)


def credit_balance(customer_id):
    connection = connect()
    row = connection.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM credits WHERE customer_id = ?", (customer_id,)
    ).fetchone()
    connection.close()
    return round(row[0], 2)
