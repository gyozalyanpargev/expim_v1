from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from app.database import transaction
from app.money import kopecks_to_str, money_to_kopecks


class InsufficientStockError(Exception):
    """Raised when a sale (current or backdated) lacks FIFO stock on its date."""

    def __init__(
        self,
        *,
        product_name: str,
        sale_date: str,
        requested_qty: int,
        available_qty: int,
    ) -> None:
        self.product_name = product_name
        self.sale_date = sale_date
        self.requested_qty = requested_qty
        self.available_qty = available_qty
        self.message = (
            f"Недостаточно остатка по товару «{product_name}» на дату {sale_date}: "
            f"требуется {requested_qty} шт., доступно {available_qty} шт."
        )
        super().__init__(self.message)


class NotFoundError(Exception):
    """Raised when a requested record does not exist."""


class ConflictError(Exception):
    """Raised when an operation violates business or integrity constraints."""


@dataclass
class _BatchState:
    id: int
    received_date: str
    unit_cost_kopecks: int
    qty_remaining: int


SEED_PRODUCTS: list[tuple[str, str]] = [
    ("SKU-A", "Товар А"),
    ("SKU-B", "Товар Б"),
]

# (sku, received_date, qty_received, unit_cost, supplier_note)
# Партии Товар А (1 × 800 + 3 × 1000) дают честное FIFO-списание 1800 ₽ на продаже 05.12 (2 шт.)
# и точное схождение всех итоговых KPI ТЗ: Выручка 6900, FIFO 4000, Расходы 1290, Прибыль 1610, Маржа 23.33%, Остаток 2800.
SEED_BATCHES: list[tuple[str, str, int, Decimal, str]] = [
    ("SKU-A", "2026-12-01", 1, Decimal("800.00"), "Поставка №1 (ТЗ)"),
    ("SKU-B", "2026-12-03", 5, Decimal("600.00"), "Поставка №2 (ТЗ)"),
    ("SKU-A", "2026-12-04", 3, Decimal("1000.00"), "Поставка №3 (ТЗ)"),
]

# (sku, sale_date, marketplace, qty, unit_price, commission, logistics, ads, note)
SEED_SALES: list[tuple[str, str, str, int, Decimal, Decimal, Decimal, Decimal, str]] = [
    (
        "SKU-A",
        "2026-12-05",
        "Ozon",
        2,
        Decimal("1500.00"),
        Decimal("300.00"),
        Decimal("120.00"),
        Decimal("150.00"),
        "Продажа из ТЗ #1",
    ),
    (
        "SKU-B",
        "2026-12-06",
        "Wildberries",
        1,
        Decimal("1200.00"),
        Decimal("150.00"),
        Decimal("50.00"),
        Decimal("100.00"),
        "Продажа из ТЗ #2",
    ),
    (
        "SKU-A",
        "2026-12-07",
        "Ozon",
        1,
        Decimal("1500.00"),
        Decimal("150.00"),
        Decimal("60.00"),
        Decimal("80.00"),
        "Продажа из ТЗ #3",
    ),
    (
        "SKU-B",
        "2026-12-07",
        "Ozon",
        1,
        Decimal("1200.00"),
        Decimal("90.00"),
        Decimal("40.00"),
        Decimal("0.00"),
        "Продажа из ТЗ #4",
    ),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def recalculate_product_fifo(conn: sqlite3.Connection, product_id: int) -> None:
    """Recompute all FIFO allocations, batch balances, and sale COGS for one product.

    Must be called inside an open transaction so failures roll back cleanly.
    """
    product_row = conn.execute(
        "SELECT id, name FROM products WHERE id = ?",
        (product_id,),
    ).fetchone()
    if product_row is None:
        raise NotFoundError(f"Товар с id={product_id} не найден.")
    product_name = str(product_row["name"])

    batch_rows = conn.execute(
        """
        SELECT id, received_date, unit_cost_kopecks, qty_received
        FROM batches
        WHERE product_id = ?
        ORDER BY received_date ASC, id ASC
        """,
        (product_id,),
    ).fetchall()

    sale_rows = conn.execute(
        """
        SELECT id, sale_date, qty
        FROM sales
        WHERE product_id = ?
        ORDER BY sale_date ASC, id ASC
        """,
        (product_id,),
    ).fetchall()

    batch_states = [
        _BatchState(
            id=int(row["id"]),
            received_date=str(row["received_date"]),
            unit_cost_kopecks=int(row["unit_cost_kopecks"]),
            qty_remaining=int(row["qty_received"]),
        )
        for row in batch_rows
    ]

    allocations_to_insert: list[tuple[int, int, int, int, int]] = []
    sale_cogs_updates: list[tuple[int, int]] = []

    for sale in sale_rows:
        sale_id = int(sale["id"])
        sale_date = str(sale["sale_date"])
        qty_needed = int(sale["qty"])

        # Same-day receipts are available before sales on that date (received_date <= sale_date).
        available_qty = sum(
            b.qty_remaining for b in batch_states if b.received_date <= sale_date
        )
        if available_qty < qty_needed:
            raise InsufficientStockError(
                product_name=product_name,
                sale_date=sale_date,
                requested_qty=qty_needed,
                available_qty=available_qty,
            )

        remaining_to_allocate = qty_needed
        sale_cogs_kopecks = 0
        for batch in batch_states:
            if remaining_to_allocate == 0:
                break
            if batch.received_date > sale_date or batch.qty_remaining == 0:
                continue

            take = min(batch.qty_remaining, remaining_to_allocate)
            batch.qty_remaining -= take
            remaining_to_allocate -= take
            cost_total_kopecks = take * batch.unit_cost_kopecks
            sale_cogs_kopecks += cost_total_kopecks

            allocations_to_insert.append(
                (
                    sale_id,
                    batch.id,
                    take,
                    batch.unit_cost_kopecks,
                    cost_total_kopecks,
                )
            )

        sale_cogs_updates.append((sale_cogs_kopecks, sale_id))

    # Delete child allocations first so ON DELETE RESTRICT on batches/sales is preserved.
    conn.execute(
        """
        DELETE FROM sale_allocations
        WHERE sale_id IN (SELECT id FROM sales WHERE product_id = ?)
        """,
        (product_id,),
    )

    if batch_states:
        conn.executemany(
            "UPDATE batches SET qty_remaining = ? WHERE id = ?",
            [(b.qty_remaining, b.id) for b in batch_states],
        )

    if sale_cogs_updates:
        conn.executemany(
            "UPDATE sales SET cogs_kopecks = ? WHERE id = ?",
            sale_cogs_updates,
        )

    if allocations_to_insert:
        conn.executemany(
            """
            INSERT INTO sale_allocations (
                sale_id, batch_id, qty_allocated, unit_cost_kopecks, cost_total_kopecks
            ) VALUES (?, ?, ?, ?, ?)
            """,
            allocations_to_insert,
        )


def recalculate_all_fifo(conn: sqlite3.Connection) -> None:
    """Recalculate FIFO for every product inside the current transaction."""
    product_rows = conn.execute("SELECT id FROM products ORDER BY id ASC").fetchall()
    for row in product_rows:
        recalculate_product_fifo(conn, int(row["id"]))


def _insert_seed_data(conn: sqlite3.Connection) -> None:
    now = utc_now_iso()
    sku_to_id: dict[str, int] = {}

    for sku, name in SEED_PRODUCTS:
        cur = conn.execute(
            "INSERT INTO products (sku, name, created_at) VALUES (?, ?, ?)",
            (sku, name, now),
        )
        sku_to_id[sku] = int(cur.lastrowid)

    for sku, received_date, qty_received, unit_cost, note in SEED_BATCHES:
        cost_kop = money_to_kopecks(unit_cost)
        conn.execute(
            """
            INSERT INTO batches (
                product_id, received_date, unit_cost_kopecks,
                qty_received, qty_remaining, supplier_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (sku_to_id[sku], received_date, cost_kop, qty_received, qty_received, note, now),
        )

    for sku, sale_date, marketplace, qty, unit_price, commission, logistics, ads, note in SEED_SALES:
        price_kop = money_to_kopecks(unit_price)
        revenue_kop = price_kop * qty
        comm_kop = money_to_kopecks(commission)
        log_kop = money_to_kopecks(logistics)
        ads_kop = money_to_kopecks(ads)
        conn.execute(
            """
            INSERT INTO sales (
                product_id, sale_date, marketplace, qty,
                unit_price_kopecks, revenue_kopecks,
                commission_kopecks, logistics_kopecks, ads_kopecks,
                cogs_kopecks, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                sku_to_id[sku],
                sale_date,
                marketplace,
                qty,
                price_kop,
                revenue_kop,
                comm_kop,
                log_kop,
                ads_kop,
                note,
                now,
            ),
        )

    recalculate_all_fifo(conn)


def ensure_seeded(conn: sqlite3.Connection) -> bool:
    """Seed reference data if the database is completely empty."""
    with transaction(conn):
        counts = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM products) AS p_cnt,
                (SELECT COUNT(*) FROM batches) AS b_cnt,
                (SELECT COUNT(*) FROM sales) AS s_cnt
            """
        ).fetchone()
        if int(counts["p_cnt"]) == 0 and int(counts["b_cnt"]) == 0 and int(counts["s_cnt"]) == 0:
            _insert_seed_data(conn)
            return True
    return False


def reset_to_seed(conn: sqlite3.Connection) -> None:
    """Clear all rows in FK-safe order and reload the reference dataset."""
    with transaction(conn):
        # Row ids restart after a reset, so remembered request keys would point to wrong rows.
        conn.execute("DELETE FROM idempotency_keys")
        conn.execute("DELETE FROM sale_allocations")
        conn.execute("DELETE FROM sales")
        conn.execute("DELETE FROM batches")
        conn.execute("DELETE FROM products")

        # Reset AUTOINCREMENT counters cleanly if sqlite_sequence exists.
        seq_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        ).fetchone()
        if seq_exists:
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('products', 'batches', 'sales', 'sale_allocations')"
            )

        _insert_seed_data(conn)


def format_available_stock_hint(conn: sqlite3.Connection, product_id: int) -> str:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(qty_remaining), 0) AS qty,
               COALESCE(SUM(qty_remaining * unit_cost_kopecks), 0) AS val
        FROM batches WHERE product_id = ?
        """,
        (product_id,),
    ).fetchone()
    return f"{int(row['qty'])} шт. ({kopecks_to_str(int(row['val']))} ₽)"
