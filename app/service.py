from __future__ import annotations

import datetime as dt
import hashlib
import re
import sqlite3
from collections import defaultdict
from typing import Any

from pydantic import BaseModel

from app.database import transaction
from app.fifo import (
    ConflictError,
    NotFoundError,
    recalculate_product_fifo,
    reset_to_seed,
    utc_now_iso,
)
from app.money import (
    calc_avg_cost_kopecks,
    calc_percent,
    decimal_to_str,
    kopecks_to_str,
    money_to_kopecks,
)
from app.schemas import (
    AllocationDTO,
    BatchCreateRequest,
    BatchDTO,
    DailySeriesDTO,
    DashboardResponse,
    KpiDTO,
    MarketplaceSummaryDTO,
    ProductAnalyticsDTO,
    ReconciliationDTO,
    SaleCreateRequest,
    SaleDTO,
    StockSummaryDTO,
)


def normalize_product_name(name: str) -> str:
    """Case-insensitive comparison key. SQLite lower() folds ASCII only, so Cyrillic needs Python."""
    return name.strip().casefold()


def _find_product_id_by_name(conn: sqlite3.Connection, name: str) -> int | None:
    key = normalize_product_name(name)
    matches = [
        row
        for row in conn.execute("SELECT id, name FROM products ORDER BY id ASC")
        if normalize_product_name(str(row["name"])) == key
    ]
    # Databases created before this fix may hold case-only duplicates: prefer the exact spelling.
    for row in matches:
        if row["name"] == name:
            return int(row["id"])
    return int(matches[0]["id"]) if matches else None


def _request_hash(payload: BaseModel) -> str:
    return hashlib.sha256(payload.model_dump_json().encode("utf-8")).hexdigest()


def _find_replayed_id(
    conn: sqlite3.Connection, *, key: str | None, operation: str, payload: BaseModel
) -> int | None:
    """Return the id already created with this idempotency key, or None for a new request.

    Must run inside the same BEGIN IMMEDIATE transaction as the insert.
    """
    if key is None:
        return None
    row = conn.execute(
        "SELECT operation, request_hash, entity_id FROM idempotency_keys WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    if row["operation"] != operation or row["request_hash"] != _request_hash(payload):
        raise ConflictError(
            "Эта форма уже была сохранена с другими данными. Закройте её и проверьте список операций."
        )
    entity_id = int(row["entity_id"])
    table = {"batch": "batches", "sale": "sales"}[operation]
    if conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (entity_id,)).fetchone() is None:
        raise ConflictError("Операция из этой формы уже была сохранена, а затем удалена.")
    return entity_id


def _remember_key(
    conn: sqlite3.Connection, *, key: str | None, operation: str, payload: BaseModel, entity_id: int, now: str
) -> None:
    if key is not None:
        conn.execute(
            """
            INSERT INTO idempotency_keys (key, operation, request_hash, entity_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, operation, _request_hash(payload), entity_id, now),
        )


def _slug_sku(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]+", "-", name.strip().upper()).strip("-")
    base = cleaned[:18] if cleaned else "ITEM"
    return f"SKU-{base}"


def _build_unique_sku(conn: sqlite3.Connection, name: str, requested_sku: str | None) -> str:
    candidate = (requested_sku or _slug_sku(name)).strip().upper()
    if not candidate:
        candidate = "SKU-ITEM"
    existing = conn.execute("SELECT 1 FROM products WHERE sku = ?", (candidate,)).fetchone()
    if not existing:
        return candidate
    idx = 2
    while True:
        alt = f"{candidate[:32]}-{idx}"
        if not conn.execute("SELECT 1 FROM products WHERE sku = ?", (alt,)).fetchone():
            return alt
        idx += 1


def _validate_period_bounds(date_from: str | None, date_to: str | None) -> tuple[str | None, str | None]:
    parsed_from: dt.date | None = None
    parsed_to: dt.date | None = None
    if date_from:
        try:
            parsed_from = dt.date.fromisoformat(date_from)
        except ValueError as exc:
            raise ValueError("Параметр date_from должен быть корректной датой ГГГГ-ММ-ДД.") from exc
    if date_to:
        try:
            parsed_to = dt.date.fromisoformat(date_to)
        except ValueError as exc:
            raise ValueError("Параметр date_to должен быть корректной датой ГГГГ-ММ-ДД.") from exc
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise ValueError("Начальная дата периода не может быть позже конечной.")
    return (
        parsed_from.isoformat() if parsed_from else None,
        parsed_to.isoformat() if parsed_to else None,
    )


def _fetch_sales_with_allocations(
    conn: sqlite3.Connection,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = None,
    sale_id: int | None = None,
) -> list[SaleDTO]:
    clauses: list[str] = []
    params: list[Any] = []
    if sale_id is not None:
        clauses.append("s.id = ?")
        params.append(sale_id)
    if date_from:
        clauses.append("s.sale_date >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("s.sale_date <= ?")
        params.append(date_to)
    if marketplace:
        clauses.append("s.marketplace = ?")
        params.append(marketplace)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT
            s.id, s.product_id, p.sku, p.name AS product_name,
            s.sale_date, s.marketplace, s.qty,
            s.unit_price_kopecks, s.revenue_kopecks,
            s.commission_kopecks, s.logistics_kopecks, s.ads_kopecks,
            s.cogs_kopecks, s.note
        FROM sales s
        JOIN products p ON p.id = s.product_id
        {where_sql}
        ORDER BY s.sale_date DESC, s.id DESC
        """,
        params,
    ).fetchall()

    if not rows:
        return []

    # Same filter through a JOIN: the number of SQL parameters does not depend on the number of sales.
    alloc_rows = conn.execute(
        f"""
        SELECT
            a.sale_id, a.batch_id, b.received_date, b.supplier_note,
            a.qty_allocated, a.unit_cost_kopecks, a.cost_total_kopecks
        FROM sale_allocations a
        JOIN sales s ON s.id = a.sale_id
        JOIN batches b ON b.id = a.batch_id
        {where_sql}
        ORDER BY b.received_date ASC, b.id ASC
        """,
        params,
    ).fetchall()

    alloc_map: dict[int, list[AllocationDTO]] = defaultdict(list)
    for ar in alloc_rows:
        alloc_map[int(ar["sale_id"])].append(
            AllocationDTO(
                batch_id=int(ar["batch_id"]),
                received_date=str(ar["received_date"]),
                supplier_note=str(ar["supplier_note"]),
                qty_allocated=int(ar["qty_allocated"]),
                unit_cost=kopecks_to_str(int(ar["unit_cost_kopecks"])),
                cost_total=kopecks_to_str(int(ar["cost_total_kopecks"])),
            )
        )

    result: list[SaleDTO] = []
    for r in rows:
        sid = int(r["id"])
        rev = int(r["revenue_kopecks"])
        comm = int(r["commission_kopecks"])
        log = int(r["logistics_kopecks"])
        ads = int(r["ads_kopecks"])
        expenses = comm + log + ads
        cogs = int(r["cogs_kopecks"])
        profit = rev - cogs - expenses
        result.append(
            SaleDTO(
                id=sid,
                product_id=int(r["product_id"]),
                sku=str(r["sku"]),
                product_name=str(r["product_name"]),
                sale_date=str(r["sale_date"]),
                marketplace=str(r["marketplace"]),
                qty=int(r["qty"]),
                unit_price=kopecks_to_str(int(r["unit_price_kopecks"])),
                revenue=kopecks_to_str(rev),
                commission=kopecks_to_str(comm),
                logistics=kopecks_to_str(log),
                ads=kopecks_to_str(ads),
                total_expenses=kopecks_to_str(expenses),
                cogs=kopecks_to_str(cogs),
                profit=kopecks_to_str(profit),
                margin_percent=decimal_to_str(calc_percent(profit, rev)),
                note=str(r["note"]),
                allocations=alloc_map.get(sid, []),
            )
        )
    return result


def fetch_batches(conn: sqlite3.Connection) -> list[BatchDTO]:
    rows = conn.execute(
        """
        SELECT
            b.id, b.product_id, p.sku, p.name AS product_name,
            b.received_date, b.unit_cost_kopecks,
            b.qty_received, b.qty_remaining, b.supplier_note,
            (SELECT COUNT(*) FROM sale_allocations sa WHERE sa.batch_id = b.id) AS alloc_cnt
        FROM batches b
        JOIN products p ON p.id = b.product_id
        ORDER BY b.received_date ASC, b.id ASC
        """
    ).fetchall()

    batches: list[BatchDTO] = []
    for r in rows:
        qty_rec = int(r["qty_received"])
        qty_rem = int(r["qty_remaining"])
        unit_cost = int(r["unit_cost_kopecks"])
        if qty_rem == 0:
            status = "depleted"
        elif qty_rem < qty_rec:
            status = "partial"
        else:
            status = "in_stock"

        batches.append(
            BatchDTO(
                id=int(r["id"]),
                product_id=int(r["product_id"]),
                sku=str(r["sku"]),
                product_name=str(r["product_name"]),
                received_date=str(r["received_date"]),
                unit_cost=kopecks_to_str(unit_cost),
                qty_received=qty_rec,
                qty_remaining=qty_rem,
                qty_sold=qty_rec - qty_rem,
                batch_value_total=kopecks_to_str(qty_rec * unit_cost),
                remaining_value=kopecks_to_str(qty_rem * unit_cost),
                status=status,
                supplier_note=str(r["supplier_note"]),
                allocations_count=int(r["alloc_cnt"]),
            )
        )
    return batches


def fetch_stock_summary(conn: sqlite3.Connection) -> list[StockSummaryDTO]:
    rows = conn.execute(
        """
        SELECT
            p.id AS product_id,
            p.sku,
            p.name AS product_name,
            COALESCE(SUM(b.qty_received), 0) AS qty_received_total,
            COALESCE(SUM(b.qty_remaining), 0) AS qty_remaining,
            COALESCE(SUM(b.qty_remaining * b.unit_cost_kopecks), 0) AS stock_value_kopecks
        FROM products p
        LEFT JOIN batches b ON b.product_id = p.id
        GROUP BY p.id, p.sku, p.name
        ORDER BY p.id ASC
        """
    ).fetchall()

    summary: list[StockSummaryDTO] = []
    for r in rows:
        qty_rec = int(r["qty_received_total"])
        qty_rem = int(r["qty_remaining"])
        val_kop = int(r["stock_value_kopecks"])
        summary.append(
            StockSummaryDTO(
                product_id=int(r["product_id"]),
                sku=str(r["sku"]),
                product_name=str(r["product_name"]),
                qty_received_total=qty_rec,
                qty_sold_total=qty_rec - qty_rem,
                qty_remaining=qty_rem,
                avg_unit_cost=kopecks_to_str(calc_avg_cost_kopecks(val_kop, qty_rem)),
                stock_value=kopecks_to_str(val_kop),
            )
        )
    return summary


def list_sales(
    conn: sqlite3.Connection,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = None,
) -> list[SaleDTO]:
    d_from, d_to = _validate_period_bounds(date_from, date_to)
    if marketplace and marketplace not in ("Ozon", "Wildberries"):
        raise ValueError("Некорректный маркетплейс. Допустимы: Ozon, Wildberries.")
    return _fetch_sales_with_allocations(conn, date_from=d_from, date_to=d_to, marketplace=marketplace)


def get_dashboard(
    conn: sqlite3.Connection,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = None,
) -> DashboardResponse:
    d_from, d_to = _validate_period_bounds(date_from, date_to)
    if marketplace and marketplace not in ("Ozon", "Wildberries"):
        raise ValueError("Некорректный маркетплейс. Допустимы: Ozon, Wildberries.")

    # Always actual current stock across ALL dates (never filtered by period).
    stock_summary = fetch_stock_summary(conn)
    stock_value_kop = conn.execute(
        "SELECT COALESCE(SUM(qty_remaining * unit_cost_kopecks), 0) AS v FROM batches"
    ).fetchone()["v"]
    stock_units = sum(item.qty_remaining for item in stock_summary)

    # All-time date boundaries for filter convenience.
    date_bounds = conn.execute(
        """
        SELECT MIN(d) AS min_d, MAX(d) AS max_d
        FROM (
            SELECT received_date AS d FROM batches
            UNION ALL
            SELECT sale_date AS d FROM sales
        )
        """
    ).fetchone()

    # Period-filtered aggregates computed strictly in integer kopecks.
    clauses: list[str] = []
    params: list[Any] = []
    if d_from:
        clauses.append("s.sale_date >= ?")
        params.append(d_from)
    if d_to:
        clauses.append("s.sale_date <= ?")
        params.append(d_to)
    if marketplace:
        clauses.append("s.marketplace = ?")
        params.append(marketplace)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    agg_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS sales_count,
            COALESCE(SUM(s.qty), 0) AS units_sold,
            COALESCE(SUM(s.revenue_kopecks), 0) AS rev,
            COALESCE(SUM(s.cogs_kopecks), 0) AS cogs,
            COALESCE(SUM(s.commission_kopecks), 0) AS comm,
            COALESCE(SUM(s.logistics_kopecks), 0) AS log,
            COALESCE(SUM(s.ads_kopecks), 0) AS ads
        FROM sales s
        {where_sql}
        """,
        params,
    ).fetchone()

    rev_kop = int(agg_row["rev"])
    cogs_kop = int(agg_row["cogs"])
    comm_kop = int(agg_row["comm"])
    log_kop = int(agg_row["log"])
    ads_kop = int(agg_row["ads"])
    exp_kop = comm_kop + log_kop + ads_kop
    profit_kop = rev_kop - cogs_kop - exp_kop

    kpi = KpiDTO(
        revenue=kopecks_to_str(rev_kop),
        cogs=kopecks_to_str(cogs_kop),
        expenses=kopecks_to_str(exp_kop),
        commission=kopecks_to_str(comm_kop),
        logistics=kopecks_to_str(log_kop),
        ads=kopecks_to_str(ads_kop),
        profit=kopecks_to_str(profit_kop),
        margin_percent=decimal_to_str(calc_percent(profit_kop, rev_kop)),
        cogs_share_percent=decimal_to_str(calc_percent(cogs_kop, rev_kop)),
        expenses_share_percent=decimal_to_str(calc_percent(exp_kop, rev_kop)),
        sales_count=int(agg_row["sales_count"]),
        units_sold=int(agg_row["units_sold"]),
        stock_value=kopecks_to_str(int(stock_value_kop)),
        stock_units=stock_units,
    )

    # Marketplace breakdown for the selected period (always return Ozon & Wildberries rows).
    mp_rows = conn.execute(
        f"""
        SELECT
            s.marketplace,
            COUNT(*) AS sales_count,
            COALESCE(SUM(s.qty), 0) AS qty_sold,
            COALESCE(SUM(s.revenue_kopecks), 0) AS rev,
            COALESCE(SUM(s.cogs_kopecks), 0) AS cogs,
            COALESCE(SUM(s.commission_kopecks), 0) AS comm,
            COALESCE(SUM(s.logistics_kopecks), 0) AS log,
            COALESCE(SUM(s.ads_kopecks), 0) AS ads
        FROM sales s
        {where_sql}
        GROUP BY s.marketplace
        """,
        params,
    ).fetchall()
    mp_by_name = {str(r["marketplace"]): r for r in mp_rows}
    marketplaces: list[MarketplaceSummaryDTO] = []
    for mp_name in ("Ozon", "Wildberries"):
        r = mp_by_name.get(mp_name)
        if r is None:
            marketplaces.append(
                MarketplaceSummaryDTO(
                    marketplace=mp_name,
                    sales_count=0,
                    qty_sold=0,
                    revenue="0.00",
                    cogs="0.00",
                    commission="0.00",
                    logistics="0.00",
                    ads="0.00",
                    expenses="0.00",
                    profit="0.00",
                    margin_percent="0.00",
                    revenue_share_percent="0.00",
                )
            )
            continue
        m_rev = int(r["rev"])
        m_cogs = int(r["cogs"])
        m_comm = int(r["comm"])
        m_log = int(r["log"])
        m_ads = int(r["ads"])
        m_exp = m_comm + m_log + m_ads
        m_profit = m_rev - m_cogs - m_exp
        marketplaces.append(
            MarketplaceSummaryDTO(
                marketplace=mp_name,
                sales_count=int(r["sales_count"]),
                qty_sold=int(r["qty_sold"]),
                revenue=kopecks_to_str(m_rev),
                cogs=kopecks_to_str(m_cogs),
                commission=kopecks_to_str(m_comm),
                logistics=kopecks_to_str(m_log),
                ads=kopecks_to_str(m_ads),
                expenses=kopecks_to_str(m_exp),
                profit=kopecks_to_str(m_profit),
                margin_percent=decimal_to_str(calc_percent(m_profit, m_rev)),
                revenue_share_percent=decimal_to_str(calc_percent(m_rev, rev_kop)),
            )
        )

    # Product profitability breakdown (period sales + ALWAYS current stock).
    prod_rows = conn.execute(
        f"""
        SELECT
            p.id AS product_id,
            p.sku,
            p.name AS product_name,
            COALESCE(COUNT(s.id), 0) AS sales_count,
            COALESCE(SUM(s.qty), 0) AS qty_sold,
            COALESCE(SUM(s.revenue_kopecks), 0) AS rev,
            COALESCE(SUM(s.cogs_kopecks), 0) AS cogs,
            COALESCE(SUM(s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks), 0) AS exp
        FROM products p
        LEFT JOIN sales s ON s.product_id = p.id
            {"AND " + " AND ".join(clauses) if clauses else ""}
        GROUP BY p.id, p.sku, p.name
        ORDER BY p.id ASC
        """,
        params,
    ).fetchall()
    stock_by_prod = {s.product_id: s for s in stock_summary}
    products_analytics: list[ProductAnalyticsDTO] = []
    for pr in prod_rows:
        pid = int(pr["product_id"])
        p_rev = int(pr["rev"])
        p_cogs = int(pr["cogs"])
        p_exp = int(pr["exp"])
        p_profit = p_rev - p_cogs - p_exp
        st = stock_by_prod.get(pid)
        products_analytics.append(
            ProductAnalyticsDTO(
                product_id=pid,
                sku=str(pr["sku"]),
                product_name=str(pr["product_name"]),
                sales_count=int(pr["sales_count"]),
                qty_sold=int(pr["qty_sold"]),
                revenue=kopecks_to_str(p_rev),
                cogs=kopecks_to_str(p_cogs),
                expenses=kopecks_to_str(p_exp),
                profit=kopecks_to_str(p_profit),
                margin_percent=decimal_to_str(calc_percent(p_profit, p_rev)),
                current_stock_qty=st.qty_remaining if st else 0,
                current_stock_value=st.stock_value if st else "0.00",
            )
        )

    # Daily dynamics series for the selected period.
    daily_rows = conn.execute(
        f"""
        SELECT
            s.sale_date AS dt,
            COUNT(*) AS sales_count,
            COALESCE(SUM(s.revenue_kopecks), 0) AS rev,
            COALESCE(SUM(s.cogs_kopecks), 0) AS cogs,
            COALESCE(SUM(s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks), 0) AS exp
        FROM sales s
        {where_sql}
        GROUP BY s.sale_date
        ORDER BY s.sale_date ASC
        """,
        params,
    ).fetchall()
    daily_series = [
        DailySeriesDTO(
            date=str(dr["dt"]),
            revenue=kopecks_to_str(int(dr["rev"])),
            cogs=kopecks_to_str(int(dr["cogs"])),
            expenses=kopecks_to_str(int(dr["exp"])),
            profit=kopecks_to_str(int(dr["rev"]) - int(dr["cogs"]) - int(dr["exp"])),
            sales_count=int(dr["sales_count"]),
        )
        for dr in daily_rows
    ]

    # All-time accounting reconciliation: Purchases = COGS + Stock Remaining.
    rec_batch = conn.execute(
        """
        SELECT
            COALESCE(SUM(qty_received), 0) AS u_in,
            COALESCE(SUM(qty_received * unit_cost_kopecks), 0) AS v_in,
            COALESCE(SUM(qty_remaining), 0) AS u_rem,
            COALESCE(SUM(qty_remaining * unit_cost_kopecks), 0) AS v_rem
        FROM batches
        """
    ).fetchone()
    rec_sales = conn.execute(
        """
        SELECT
            COALESCE(SUM(qty), 0) AS u_sold,
            COALESCE(SUM(cogs_kopecks), 0) AS v_cogs
        FROM sales
        """
    ).fetchone()

    u_in = int(rec_batch["u_in"])
    v_in = int(rec_batch["v_in"])
    u_rem = int(rec_batch["u_rem"])
    v_rem = int(rec_batch["v_rem"])
    u_sold = int(rec_sales["u_sold"])
    v_cogs = int(rec_sales["v_cogs"])

    reconciliation = ReconciliationDTO(
        total_purchased_value=kopecks_to_str(v_in),
        total_purchased_units=u_in,
        all_time_cogs=kopecks_to_str(v_cogs),
        all_time_sold_units=u_sold,
        current_stock_value=kopecks_to_str(v_rem),
        current_stock_units=u_rem,
        value_balanced=(v_in == v_cogs + v_rem),
        units_balanced=(u_in == u_sold + u_rem),
    )

    sales = _fetch_sales_with_allocations(conn, date_from=d_from, date_to=d_to, marketplace=marketplace)
    batches = fetch_batches(conn)

    return DashboardResponse(
        date_from=d_from,
        date_to=d_to,
        marketplace=marketplace,
        min_date=str(date_bounds["min_d"]) if date_bounds["min_d"] else None,
        max_date=str(date_bounds["max_d"]) if date_bounds["max_d"] else None,
        kpi=kpi,
        stock_summary=stock_summary,
        products=products_analytics,
        marketplaces=marketplaces,
        daily_series=daily_series,
        sales=sales,
        batches=batches,
        reconciliation=reconciliation,
    )


def _get_batch(conn: sqlite3.Connection, batch_id: int) -> BatchDTO:
    for b in fetch_batches(conn):
        if b.id == batch_id:
            return b
    raise RuntimeError("Не удалось загрузить созданную партию.")


def _get_sale(conn: sqlite3.Connection, sale_id: int) -> SaleDTO:
    sales = _fetch_sales_with_allocations(conn, sale_id=sale_id)
    if not sales:
        raise RuntimeError("Не удалось загрузить созданную продажу.")
    return sales[0]


def create_batch(
    conn: sqlite3.Connection, payload: BatchCreateRequest, *, idempotency_key: str | None = None
) -> BatchDTO:
    now = utc_now_iso()
    unit_cost_kop = money_to_kopecks(payload.unit_cost)
    received_date = payload.received_date.isoformat()

    with transaction(conn):
        replayed_id = _find_replayed_id(conn, key=idempotency_key, operation="batch", payload=payload)
        if replayed_id is not None:
            return _get_batch(conn, replayed_id)

        if payload.product_id is not None:
            product_row = conn.execute(
                "SELECT id FROM products WHERE id = ?",
                (payload.product_id,),
            ).fetchone()
            if product_row is None:
                raise NotFoundError(f"Товар с id={payload.product_id} не найден.")
            product_id = int(product_row["id"])
        else:
            existing_id = _find_product_id_by_name(conn, payload.product_name or "")
            if existing_id is not None:
                product_id = existing_id
            else:
                sku = _build_unique_sku(conn, payload.product_name or "", payload.sku)
                cur = conn.execute(
                    "INSERT INTO products (sku, name, created_at) VALUES (?, ?, ?)",
                    (sku, payload.product_name, now),
                )
                product_id = int(cur.lastrowid)

        cur = conn.execute(
            """
            INSERT INTO batches (
                product_id, received_date, unit_cost_kopecks,
                qty_received, qty_remaining, supplier_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                received_date,
                unit_cost_kop,
                payload.qty,
                payload.qty,
                payload.supplier_note,
                now,
            ),
        )
        batch_id = int(cur.lastrowid)

        # Backdated receipts automatically trigger full chronological FIFO recalculation.
        recalculate_product_fifo(conn, product_id)
        _remember_key(
            conn, key=idempotency_key, operation="batch", payload=payload, entity_id=batch_id, now=now
        )

    return _get_batch(conn, batch_id)


def create_sale(
    conn: sqlite3.Connection, payload: SaleCreateRequest, *, idempotency_key: str | None = None
) -> SaleDTO:
    now = utc_now_iso()
    sale_date = payload.sale_date.isoformat()
    unit_price_kop = money_to_kopecks(payload.unit_price)
    revenue_kop = unit_price_kop * payload.qty
    comm_kop = money_to_kopecks(payload.commission)
    log_kop = money_to_kopecks(payload.logistics)
    ads_kop = money_to_kopecks(payload.ads)

    with transaction(conn):
        replayed_id = _find_replayed_id(conn, key=idempotency_key, operation="sale", payload=payload)
        if replayed_id is not None:
            return _get_sale(conn, replayed_id)

        product_row = conn.execute(
            "SELECT id FROM products WHERE id = ?",
            (payload.product_id,),
        ).fetchone()
        if product_row is None:
            raise NotFoundError(f"Товар с id={payload.product_id} не найден.")

        cur = conn.execute(
            """
            INSERT INTO sales (
                product_id, sale_date, marketplace, qty,
                unit_price_kopecks, revenue_kopecks,
                commission_kopecks, logistics_kopecks, ads_kopecks,
                cogs_kopecks, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                payload.product_id,
                sale_date,
                payload.marketplace,
                payload.qty,
                unit_price_kop,
                revenue_kop,
                comm_kop,
                log_kop,
                ads_kop,
                payload.note,
                now,
            ),
        )
        sale_id = int(cur.lastrowid)

        # Validates chronological stock availability and rolls back cleanly on shortage.
        recalculate_product_fifo(conn, payload.product_id)
        _remember_key(
            conn, key=idempotency_key, operation="sale", payload=payload, entity_id=sale_id, now=now
        )

    return _get_sale(conn, sale_id)


def delete_sale(conn: sqlite3.Connection, sale_id: int) -> None:
    with transaction(conn):
        row = conn.execute(
            "SELECT id, product_id FROM sales WHERE id = ?",
            (sale_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Продажа #{sale_id} не найдена.")
        product_id = int(row["product_id"])

        conn.execute("DELETE FROM sale_allocations WHERE sale_id = ?", (sale_id,))
        conn.execute("DELETE FROM sales WHERE id = ?", (sale_id,))
        recalculate_product_fifo(conn, product_id)


def delete_batch(conn: sqlite3.Connection, batch_id: int) -> None:
    with transaction(conn):
        row = conn.execute(
            "SELECT id, product_id FROM batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Партия #{batch_id} не найдена.")

        alloc = conn.execute(
            "SELECT COALESCE(SUM(qty_allocated), 0) AS qty, COUNT(*) AS cnt FROM sale_allocations WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        if int(alloc["cnt"]) > 0:
            raise ConflictError(
                f"Нельзя удалить историческую партию #{batch_id}: по ней списано "
                f"{int(alloc['qty'])} шт. в {int(alloc['cnt'])} продажах (защита целостности FIFO)."
            )

        product_id = int(row["product_id"])
        conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
        recalculate_product_fifo(conn, product_id)


def reset_database_to_tz(conn: sqlite3.Connection) -> DashboardResponse:
    reset_to_seed(conn)
    return get_dashboard(conn)
