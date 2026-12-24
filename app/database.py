from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE CHECK (length(trim(sku)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    received_date TEXT NOT NULL CHECK (
        length(received_date) = 10
        AND received_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
    ),
    unit_cost_kopecks INTEGER NOT NULL CHECK (unit_cost_kopecks >= 0),
    qty_received INTEGER NOT NULL CHECK (qty_received > 0),
    qty_remaining INTEGER NOT NULL CHECK (qty_remaining >= 0 AND qty_remaining <= qty_received),
    supplier_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    sale_date TEXT NOT NULL CHECK (
        length(sale_date) = 10
        AND sale_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
    ),
    marketplace TEXT NOT NULL CHECK (marketplace IN ('Ozon', 'Wildberries')),
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price_kopecks INTEGER NOT NULL CHECK (unit_price_kopecks >= 0),
    revenue_kopecks INTEGER NOT NULL CHECK (
        revenue_kopecks >= 0 AND revenue_kopecks = unit_price_kopecks * qty
    ),
    commission_kopecks INTEGER NOT NULL CHECK (commission_kopecks >= 0),
    logistics_kopecks INTEGER NOT NULL CHECK (logistics_kopecks >= 0),
    ads_kopecks INTEGER NOT NULL CHECK (ads_kopecks >= 0),
    cogs_kopecks INTEGER NOT NULL CHECK (cogs_kopecks >= 0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS sale_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL,
    batch_id INTEGER NOT NULL,
    qty_allocated INTEGER NOT NULL CHECK (qty_allocated > 0),
    unit_cost_kopecks INTEGER NOT NULL CHECK (unit_cost_kopecks >= 0),
    cost_total_kopecks INTEGER NOT NULL CHECK (
        cost_total_kopecks >= 0 AND cost_total_kopecks = qty_allocated * unit_cost_kopecks
    ),
    UNIQUE (sale_id, batch_id),
    FOREIGN KEY (sale_id) REFERENCES sales(id) ON DELETE RESTRICT,
    FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY CHECK (length(key) BETWEEN 8 AND 128),
    operation TEXT NOT NULL CHECK (operation IN ('batch', 'sale')),
    request_hash TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_batches_product_date
    ON batches (product_id, received_date, id);
CREATE INDEX IF NOT EXISTS idx_batches_received_date
    ON batches (received_date);

CREATE INDEX IF NOT EXISTS idx_sales_product_date
    ON sales (product_id, sale_date, id);
CREATE INDEX IF NOT EXISTS idx_sales_sale_date
    ON sales (sale_date);
CREATE INDEX IF NOT EXISTS idx_sales_marketplace_date
    ON sales (marketplace, sale_date);

CREATE INDEX IF NOT EXISTS idx_sale_allocations_sale_id
    ON sale_allocations (sale_id);
CREATE INDEX IF NOT EXISTS idx_sale_allocations_batch_id
    ON sale_allocations (batch_id);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open SQLite connection with foreign keys and strict manual transactions."""
    path_str = str(db_path)
    if path_str != ":memory:":
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)
    # FastAPI may open, use and close a request's connection in different worker threads.
    # Each request has its own connection and uses it sequentially, so this is safe.
    conn = sqlite3.connect(path_str, timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    if path_str != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run statements inside an atomic BEGIN IMMEDIATE transaction."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def init_schema(conn: sqlite3.Connection) -> None:
    """Create all tables, CHECK constraints, foreign keys, and indexes."""
    conn.executescript(SCHEMA_SQL)
    conn.execute("PRAGMA foreign_keys = ON;")
