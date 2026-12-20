"""Puts right the orders that are already wrong.

Run it with:

    uv run python -m app.repair

It works on the database named by ORDERS_DB and the provider state named by
PROVIDER_STATE (by default the files in data/). It must be safe to run twice.

Nothing is repaired yet: this is part of the task.
"""


def main():
    print("Nothing is repaired yet.")


if __name__ == "__main__":
    main()
