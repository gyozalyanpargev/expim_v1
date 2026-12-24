from __future__ import annotations

import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.database import connect
from app.money import calc_percent, kopecks_to_decimal, money_to_kopecks, round_money
from app.service import get_dashboard

RESET_HEADERS = {"X-Requested-With": "SellerFIFO"}


def test_decimal_round_half_up_precision() -> None:
    assert round_money(Decimal("10.005")) == Decimal("10.01")
    assert round_money(Decimal("10.015")) == Decimal("10.02")
    assert round_money(Decimal("2.505")) == Decimal("2.51")
    assert money_to_kopecks("0.1") + money_to_kopecks("0.2") == money_to_kopecks("0.3")
    assert kopecks_to_decimal(money_to_kopecks("19.995")) == Decimal("20.00")
    # 2110 / 7200 = 29.30555... -> 29.31
    assert calc_percent(211000, 720000) == Decimal("29.31")
    # 1610 / 6900 = 23.33333... -> 23.33 (эталон ТЗ)
    assert calc_percent(161000, 690000) == Decimal("23.33")
    assert calc_percent(100, 0) == Decimal("0.00")


def test_seed_data_loaded_and_fifo_kpis_accurate(client: TestClient) -> None:
    resp = client.get("/api/dashboard")
    assert resp.status_code == 200
    data = resp.json()

    kpi = data["kpi"]
    assert kpi["revenue"] == "6900.00"
    assert kpi["cogs"] == "4000.00"
    assert kpi["expenses"] == "1290.00"
    assert kpi["commission"] == "690.00"
    assert kpi["logistics"] == "270.00"
    assert kpi["ads"] == "330.00"
    assert kpi["profit"] == "1610.00"
    assert kpi["margin_percent"] == "23.33"
    assert kpi["stock_value"] == "2800.00"
    assert kpi["stock_units"] == 4
    assert kpi["sales_count"] == 4
    assert kpi["units_sold"] == 5

    stock_by_sku = {item["sku"]: item for item in data["stock_summary"]}
    assert stock_by_sku["SKU-A"]["qty_remaining"] == 1
    assert stock_by_sku["SKU-A"]["stock_value"] == "1000.00"
    assert stock_by_sku["SKU-B"]["qty_remaining"] == 3
    assert stock_by_sku["SKU-B"]["stock_value"] == "1800.00"

    recon = data["reconciliation"]
    assert recon["total_purchased_value"] == "6800.00"
    assert recon["all_time_cogs"] == "4000.00"
    assert recon["current_stock_value"] == "2800.00"
    assert recon["value_balanced"] is True
    assert recon["units_balanced"] is True


def test_seed_fifo_allocations_per_sale(client: TestClient) -> None:
    sales = client.get("/api/sales").json()
    by_note = {s["note"]: s for s in sales}

    # (дата, площадка, кол-во, выручка, FIFO, комиссия, логистика, реклама)
    fields = ("sale_date", "marketplace", "qty", "revenue", "cogs", "commission", "logistics", "ads")
    expected = {
        "Продажа из ТЗ #1": ("2026-12-05", "Ozon", 2, "3000.00", "1800.00", "300.00", "120.00", "150.00"),
        "Продажа из ТЗ #2": ("2026-12-06", "Wildberries", 1, "1200.00", "600.00", "150.00", "50.00", "100.00"),
        "Продажа из ТЗ #3": ("2026-12-07", "Ozon", 1, "1500.00", "1000.00", "150.00", "60.00", "80.00"),
        "Продажа из ТЗ #4": ("2026-12-07", "Ozon", 1, "1200.00", "600.00", "90.00", "40.00", "0.00"),
    }
    assert {note: tuple(s[f] for f in fields) for note, s in by_note.items()} == expected

    # Продажа #1 списывается из двух партий: 1×800 + 1×1000 = 1800
    s1 = by_note["Продажа из ТЗ #1"]
    assert [(a["received_date"], a["qty_allocated"], a["unit_cost"]) for a in s1["allocations"]] == [
        ("2026-12-01", 1, "800.00"),
        ("2026-12-04", 1, "1000.00"),
    ]

    s3 = by_note["Продажа из ТЗ #3"]
    assert s3["cogs"] == "1000.00"
    assert len(s3["allocations"]) == 1
    assert s3["allocations"][0]["received_date"] == "2026-12-04"
    assert s3["allocations"][0]["qty_allocated"] == 1
    assert s3["allocations"][0]["unit_cost"] == "1000.00"


def test_backdated_receipt_recalculates_fifo(client: TestClient) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    # Add an earlier batch of Товар А on 2026-11-30: 1 шт. × 500 ₽
    res = client.post(
        "/api/batches",
        json={
            "product_id": products["SKU-A"],
            "received_date": "2026-11-30",
            "qty": 1,
            "unit_cost": "500.00",
            "supplier_note": "Ранний приход",
        },
    )
    assert res.status_code == 201

    sales = {s["note"]: s for s in client.get("/api/sales").json()}
    # Sale #1 (2026-12-05, 2 шт.) should now take 1×500 + 1×800 = 1300.00
    s1 = sales["Продажа из ТЗ #1"]
    assert s1["cogs"] == "1300.00"
    assert len(s1["allocations"]) == 2
    assert [(a["received_date"], a["qty_allocated"], a["unit_cost"]) for a in s1["allocations"]] == [
        ("2026-11-30", 1, "500.00"),
        ("2026-12-01", 1, "800.00"),
    ]

    # Sale #3 (2026-12-07, 1 шт.) still takes 1×1000 from the 2026-12-04 batch
    s3 = sales["Продажа из ТЗ #3"]
    assert s3["cogs"] == "1000.00"
    assert s3["allocations"][0]["received_date"] == "2026-12-04"

    # Both remaining units of Товар А are from 2026-12-04 (2×1000 = 2000.00)
    stock = {p["sku"]: p for p in client.get("/api/products").json()}
    assert stock["SKU-A"]["qty_remaining"] == 2
    assert stock["SKU-A"]["stock_value"] == "2000.00"

    recon = client.get("/api/dashboard").json()["reconciliation"]
    assert recon["value_balanced"] is True
    assert recon["units_balanced"] is True


def test_backdated_sale_recalculates_later_sales(client: TestClient) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    # Backdated sale on 2026-12-02: Товар А, 1 шт. (takes 1×800 from 2026-12-01)
    # Remaining after that: 3×1000 (Dec 4) = 3 шт.
    # Sale #1 (Dec 5, 2 шт.) shifts from 1×800 + 1×1000 to 2×1000 = 2000
    # Sale #3 (Dec 7, 1 шт.) stays 1×1000 = 1000
    # Final stock for Товар А: 0 шт.
    res = client.post(
        "/api/sales",
        json={
            "product_id": products["SKU-A"],
            "sale_date": "2026-12-02",
            "marketplace": "Wildberries",
            "qty": 1,
            "unit_price": "1400.00",
            "commission": "100.00",
            "logistics": "50.00",
            "ads": "0.00",
            "note": "Продажа задним числом",
        },
    )
    assert res.status_code == 201
    created = res.json()
    assert created["cogs"] == "800.00"

    sales = {s["note"]: s for s in client.get("/api/sales").json()}
    assert sales["Продажа из ТЗ #1"]["cogs"] == "2000.00"
    assert len(sales["Продажа из ТЗ #1"]["allocations"]) == 1
    assert sales["Продажа из ТЗ #3"]["cogs"] == "1000.00"

    stock = {p["sku"]: p for p in client.get("/api/products").json()}
    assert stock["SKU-A"]["qty_remaining"] == 0
    assert stock["SKU-A"]["stock_value"] == "0.00"


def test_backdated_sale_before_stock_existed_is_rejected_and_rolled_back(client: TestClient) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    # Even though current stock of Товар Б is 3 шт., nothing existed on 2026-12-02.
    res = client.post(
        "/api/sales",
        json={
            "product_id": products["SKU-B"],
            "sale_date": "2026-12-02",
            "marketplace": "Ozon",
            "qty": 1,
            "unit_price": "1500.00",
        },
    )
    assert res.status_code == 409
    assert "Недостаточно остатка" in res.json()["detail"]

    # Confirm DB stayed untouched (still 4 sales, 3 units of Товар Б).
    dash = client.get("/api/dashboard").json()
    assert dash["kpi"]["sales_count"] == 4
    stock = {p["sku"]: p for p in dash["stock_summary"]}
    assert stock["SKU-B"]["qty_remaining"] == 3


def test_oversell_beyond_available_stock_is_rejected(client: TestClient) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    # Товар А only has 1 шт. remaining.
    res = client.post(
        "/api/sales",
        json={
            "product_id": products["SKU-A"],
            "sale_date": "2026-12-08",
            "marketplace": "Ozon",
            "qty": 2,
            "unit_price": "1500.00",
        },
    )
    assert res.status_code == 409
    assert "требуется 2 шт." in res.json()["detail"]


def test_same_day_receipt_is_available_for_same_day_sale(client: TestClient) -> None:
    res_b = client.post(
        "/api/batches",
        json={
            "product_name": "Товар В",
            "sku": "SKU-V",
            "received_date": "2026-12-10",
            "qty": 3,
            "unit_cost": "450.50",
        },
    )
    assert res_b.status_code == 201
    prod_id = res_b.json()["product_id"]

    res_s = client.post(
        "/api/sales",
        json={
            "product_id": prod_id,
            "sale_date": "2026-12-10",
            "marketplace": "Ozon",
            "qty": 2,
            "unit_price": "999.99",
            "commission": "100.00",
            "logistics": "50.00",
            "ads": "25.00",
        },
    )
    assert res_s.status_code == 201
    sale = res_s.json()
    assert sale["revenue"] == "1999.98"
    assert sale["cogs"] == "901.00"
    assert sale["profit"] == "923.98"


def test_delete_sale_restores_stock_and_shifts_fifo(client: TestClient) -> None:
    sales = {s["note"]: s for s in client.get("/api/sales").json()}
    sale_1_id = sales["Продажа из ТЗ #1"]["id"]

    del_resp = client.delete(f"/api/sales/{sale_1_id}")
    assert del_resp.status_code == 200

    # Sale #3 (Dec 7, Товар А, 1 шт.) must now pull from Dec 1 batch (800 ₽ instead of 1000 ₽)
    sales_after = {s["note"]: s for s in client.get("/api/sales").json()}
    s3 = sales_after["Продажа из ТЗ #3"]
    assert s3["cogs"] == "800.00"
    assert s3["allocations"][0]["received_date"] == "2026-12-01"

    stock = {p["sku"]: p for p in client.get("/api/products").json()}
    assert stock["SKU-A"]["qty_remaining"] == 3
    assert stock["SKU-A"]["stock_value"] == "3000.00"


def test_delete_allocated_batch_blocked_by_restrict_policy(client: TestClient) -> None:
    batches = client.get("/api/batches").json()
    allocated = next(b for b in batches if b["allocations_count"] > 0)
    res = client.delete(f"/api/batches/{allocated['id']}")
    assert res.status_code == 409
    assert "историческую партию" in res.json()["detail"]


def test_delete_unallocated_batch_succeeds(client: TestClient) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    created = client.post(
        "/api/batches",
        json={
            "product_id": products["SKU-B"],
            "received_date": "2026-12-20",
            "qty": 2,
            "unit_cost": "700.00",
        },
    ).json()
    assert created["allocations_count"] == 0

    del_resp = client.delete(f"/api/batches/{created['id']}")
    assert del_resp.status_code == 200


def test_period_filter_updates_kpis_but_keeps_stock_current(client: TestClient) -> None:
    # Filter to 2026-12-07 only (Sale #3: 1500/1000/290 + Sale #4: 1200/600/130)
    resp = client.get("/api/dashboard?date_from=2026-12-07&date_to=2026-12-07")
    assert resp.status_code == 200
    data = resp.json()
    kpi = data["kpi"]
    assert kpi["sales_count"] == 2
    assert kpi["revenue"] == "2700.00"
    assert kpi["cogs"] == "1600.00"
    assert kpi["expenses"] == "420.00"
    assert kpi["profit"] == "680.00"
    # Stock MUST remain full current warehouse stock!
    assert kpi["stock_value"] == "2800.00"
    assert kpi["stock_units"] == 4


def test_invalid_period_range_returns_400(client: TestClient) -> None:
    resp = client.get("/api/dashboard?date_from=2026-12-10&date_to=2026-12-01")
    assert resp.status_code == 400


def test_marketplace_filter(client: TestClient) -> None:
    resp = client.get("/api/dashboard?marketplace=Wildberries")
    assert resp.status_code == 200
    data = resp.json()
    assert data["kpi"]["sales_count"] == 1
    assert data["kpi"]["revenue"] == "1200.00"
    assert data["kpi"]["cogs"] == "600.00"
    assert data["kpi"]["expenses"] == "300.00"
    assert data["kpi"]["profit"] == "300.00"
    assert data["kpi"]["stock_value"] == "2800.00"


@pytest.mark.parametrize("bad_number", ["NaN", "Infinity", "-Infinity", "inf", "-10.00", "abc", ""])
def test_pydantic_rejects_nan_infinity_and_negative_money(client: TestClient, bad_number: str) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    res = client.post(
        "/api/batches",
        json={
            "product_id": products["SKU-A"],
            "received_date": "2026-12-10",
            "qty": 1,
            "unit_cost": bad_number,
        },
    )
    assert res.status_code == 422


def test_pydantic_rejects_invalid_json_nan_literal(client: TestClient) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    raw_body = (
        f'{{"product_id": {products["SKU-A"]}, "received_date": "2026-12-10", '
        f'"qty": 1, "unit_cost": NaN}}'
    )
    res = client.post(
        "/api/batches",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 422


@pytest.mark.parametrize("bad_qty", [0, -5, 1.5, True, "abc"])
def test_pydantic_rejects_invalid_quantities(client: TestClient, bad_qty) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    res = client.post(
        "/api/sales",
        json={
            "product_id": products["SKU-A"],
            "sale_date": "2026-12-10",
            "marketplace": "Ozon",
            "qty": bad_qty,
            "unit_price": "1000.00",
        },
    )
    assert res.status_code == 422


@pytest.mark.parametrize("bad_date", ["2026-02-30", "01.12.2026", "not-a-date", ""])
def test_pydantic_rejects_invalid_dates(client: TestClient, bad_date: str) -> None:
    products = {p["sku"]: p["product_id"] for p in client.get("/api/products").json()}
    res = client.post(
        "/api/batches",
        json={
            "product_id": products["SKU-A"],
            "received_date": bad_date,
            "qty": 1,
            "unit_cost": "100.00",
        },
    )
    assert res.status_code == 422


def test_sqlite_constraints_foreign_keys_and_check_enforced(client: TestClient, db_path: Path) -> None:
    # Ensure DB is initialized via client fixture.
    assert client.get("/api/health").status_code == 200
    conn = connect(db_path)
    try:
        fk_state = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert fk_state == 1

        # ON DELETE RESTRICT must block raw deletion of referenced batch.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM batches WHERE id = 1")

        # CHECK must block negative unit_cost_kopecks.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO batches (
                    product_id, received_date, unit_cost_kopecks,
                    qty_received, qty_remaining, supplier_note, created_at
                ) VALUES (1, '2026-12-15', -100, 1, 1, 'bad', '2026-12-15T00:00:00+00:00')
                """
            )

        # CHECK must block qty_remaining > qty_received.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO batches (
                    product_id, received_date, unit_cost_kopecks,
                    qty_received, qty_remaining, supplier_note, created_at
                ) VALUES (1, '2026-12-15', 100, 2, 3, 'bad', '2026-12-15T00:00:00+00:00')
                """
            )

        # CHECK must block invalid marketplace value.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO sales (
                    product_id, sale_date, marketplace, qty,
                    unit_price_kopecks, revenue_kopecks,
                    commission_kopecks, logistics_kopecks, ads_kopecks,
                    cogs_kopecks, note, created_at
                ) VALUES (1, '2026-12-15', 'Avito', 1, 1000, 1000, 0, 0, 0, 0, '', '2026-12-15T00:00:00+00:00')
                """
            )
    finally:
        conn.close()


def test_connection_is_usable_from_another_worker_thread(client: TestClient, db_path: Path) -> None:
    # FastAPI выполняет зависимость get_db и обработчик в пуле потоков, потоки могут не совпасть.
    conn = connect(db_path)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            count = pool.submit(lambda: conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]).result()
        assert count == 4
    finally:
        conn.close()


def test_security_headers_and_xss_payload_roundtrip(client: TestClient) -> None:
    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert index_resp.headers["x-content-type-options"] == "nosniff"
    assert index_resp.headers["x-frame-options"] == "DENY"
    assert "script-src 'self'" in index_resp.headers["content-security-policy"]

    xss_name = '<img src=x onerror="alert(1)"> Товар'
    res = client.post(
        "/api/batches",
        json={
            "product_name": xss_name,
            "received_date": "2026-12-12",
            "qty": 1,
            "unit_cost": "100.00",
            "supplier_note": "<script>alert('xss')</script>",
        },
    )
    assert res.status_code == 201
    assert res.json()["product_name"] == xss_name
    assert res.json()["supplier_note"] == "<script>alert('xss')</script>"


def test_reset_to_tz_restores_exact_reference_state(client: TestClient) -> None:
    client.post(
        "/api/batches",
        json={
            "product_name": "Временный товар",
            "received_date": "2026-12-15",
            "qty": 10,
            "unit_cost": "250.00",
        },
    )
    assert len(client.get("/api/products").json()) == 3

    reset_resp = client.post("/api/reset", headers=RESET_HEADERS)
    assert reset_resp.status_code == 200
    data = reset_resp.json()
    assert len(data["stock_summary"]) == 2
    assert len(data["batches"]) == 3
    assert len(data["sales"]) == 4
    assert data["kpi"]["revenue"] == "6900.00"
    assert data["kpi"]["cogs"] == "4000.00"
    assert data["kpi"]["expenses"] == "1290.00"
    assert data["kpi"]["profit"] == "1610.00"
    assert data["kpi"]["margin_percent"] == "23.33"
    assert data["kpi"]["stock_value"] == "2800.00"


def test_rounding_half_up_on_fractional_input_price(client: TestClient) -> None:
    res = client.post(
        "/api/batches",
        json={
            "product_name": "Округление",
            "received_date": "2026-12-11",
            "qty": 1,
            "unit_cost": "100.125",
        },
    )
    assert res.status_code == 201
    assert res.json()["unit_cost"] == "100.13"


def test_frontend_has_no_unsafe_innerhtml_sinks() -> None:
    js_path = Path(__file__).resolve().parent.parent / "static" / "app.js"
    js_text = js_path.read_text(encoding="utf-8")
    assert "innerHTML" not in js_text
    assert "outerHTML" not in js_text
    assert "document.write" not in js_text


def test_frontend_has_exactly_three_tabs_with_expected_blocks() -> None:
    html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
    tabs = re.findall(r'data-tab="([^"]+)"[^>]*>([^<]+)</button>', html)
    assert tabs == [
        ("analytics", "Аналитика"),
        ("sales", "Продажи и баланс"),
        ("inventory", "Склад и партии"),
    ]

    # parts[0] — общая часть до вкладок, далее содержимое каждой панели по порядку.
    parts = re.split(r'<div class="tab-panel[^"]*" id="panel-[^"]+" role="tabpanel"', html.split("</main>")[0])
    panels = re.findall(r'id="panel-([^"]+)" role="tabpanel"', html)
    assert panels == [tab_id for tab_id, _ in tabs]
    blocks = dict(zip(["common", *panels], parts, strict=True))

    expected_ids = {
        "common": ["btn-open-batch", "btn-open-sale", "btn-reset-tz", "filter-date-from", "filter-date-to"],
        "analytics": [
            "kpi-revenue", "kpi-cogs", "kpi-expenses", "kpi-profit", "kpi-margin", "kpi-stock-value",
            "daily-chart-container", "marketplace-breakdown", "products-tbody",
        ],
        "sales": ["sales-search", "sales-tbody", "reconciliation-panel"],
        "inventory": ["stock-cards-grid", "batches-tbody"],
    }
    for block, ids in expected_ids.items():
        for element_id in ids:
            assert html.count(f'id="{element_id}"') == 1
            assert f'id="{element_id}"' in blocks[block], f"{element_id} должен быть в блоке {block}"
    # Сверка баланса идёт сразу под таблицей продаж.
    assert blocks["sales"].index("sales-tbody") < blocks["sales"].index("reconciliation-panel")
    assert blocks["analytics"].count('<article class="kpi-card') == 6
    assert blocks["sales"].count("data-mp-filter=") == html.count("data-mp-filter=") == 3


def test_frontend_sets_styles_in_csp_compatible_way(client: TestClient) -> None:
    static_dir = Path(__file__).resolve().parent.parent / "static"
    # style-src 'self' блокирует атрибут style, поэтому стили задаются только через node.style.
    assert 'setAttribute("style"' not in (static_dir / "app.js").read_text(encoding="utf-8")
    assert " style=" not in (static_dir / "index.html").read_text(encoding="utf-8")
    csp = client.get("/").headers["content-security-policy"]
    assert "style-src 'self';" in csp
    assert "unsafe-inline" not in csp


# ---------- Большие объёмы и повторная отправка ----------


def _sale_payload(**overrides) -> dict:
    payload = {
        "product_id": 2,
        "sale_date": "2026-12-08",
        "marketplace": "Ozon",
        "qty": 1,
        "unit_price": "1200.00",
        "note": "Повторная отправка",
    }
    return payload | overrides


def test_sales_queries_do_not_depend_on_sqlite_parameter_limit(client: TestClient, db_path: Path) -> None:
    for i in range(3):
        assert client.post("/api/sales", json=_sale_payload(note=f"Продажа {i}")).status_code == 201
    conn = connect(db_path)
    try:
        # Продаж (7) больше, чем разрешено параметров (3): IN (?, ?, ...) здесь упал бы.
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 3)
        full = get_dashboard(conn)
        assert len(full.sales) == 7
        assert all(sum(a.qty_allocated for a in s.allocations) == s.qty for s in full.sales)

        filtered = get_dashboard(conn, date_from="2026-12-05", date_to="2026-12-07", marketplace="Ozon")
        assert [s.note for s in filtered.sales] == ["Продажа из ТЗ #4", "Продажа из ТЗ #3", "Продажа из ТЗ #1"]
        assert [len(s.allocations) for s in filtered.sales] == [1, 1, 2]
    finally:
        conn.close()


def test_created_sale_is_returned_with_its_own_allocations(client: TestClient) -> None:
    created = client.post("/api/sales", json=_sale_payload(qty=2)).json()
    listed = next(s for s in client.get("/api/sales").json() if s["id"] == created["id"])
    assert created == listed
    assert [(a["qty_allocated"], a["cost_total"]) for a in created["allocations"]] == [(2, "1200.00")]


def test_repeated_sale_submit_does_not_create_duplicate(client: TestClient) -> None:
    headers = {"Idempotency-Key": "sale-form-0001"}
    first = client.post("/api/sales", json=_sale_payload(), headers=headers)
    second = client.post("/api/sales", json=_sale_payload(), headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert client.get("/api/dashboard").json()["kpi"]["sales_count"] == 5

    # Тот же ключ с другими данными — конфликт, а не тихая подмена.
    changed = client.post("/api/sales", json=_sale_payload(qty=2), headers=headers)
    assert changed.status_code == 409
    # Новая форма (новый ключ) с теми же данными — законная вторая продажа.
    other = client.post("/api/sales", json=_sale_payload(), headers={"Idempotency-Key": "sale-form-0002"})
    assert other.status_code == 201
    assert other.json()["id"] != first.json()["id"]


def test_repeated_batch_submit_does_not_create_duplicate(client: TestClient) -> None:
    headers = {"Idempotency-Key": "batch-form-0001"}
    payload = {"product_name": "Товар В", "received_date": "2026-12-10", "qty": 2, "unit_cost": "450.00"}
    ids = {client.post("/api/batches", json=payload, headers=headers).json()["id"] for _ in range(3)}
    assert len(ids) == 1
    assert len(client.get("/api/batches").json()) == 4


def test_rejected_sale_does_not_consume_idempotency_key(client: TestClient) -> None:
    headers = {"Idempotency-Key": "sale-form-0003"}
    assert client.post("/api/sales", json=_sale_payload(qty=99), headers=headers).status_code == 409
    # Пользователь исправил количество в той же форме.
    assert client.post("/api/sales", json=_sale_payload(qty=1), headers=headers).status_code == 201


def test_reset_forgets_idempotency_keys(client: TestClient) -> None:
    headers = {"Idempotency-Key": "sale-form-0004"}
    assert client.post("/api/sales", json=_sale_payload(), headers=headers).status_code == 201
    assert client.post("/api/reset", headers=RESET_HEADERS).status_code == 200
    assert client.post("/api/sales", json=_sale_payload(), headers=headers).status_code == 201
    assert client.get("/api/dashboard").json()["kpi"]["sales_count"] == 5


# ---------- Защита /api/reset ----------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "http://testserver"},
        {"X-Requested-With": "XMLHttpRequest"},
        RESET_HEADERS | {"Origin": "https://evil.example"},
        RESET_HEADERS | {"Origin": "null"},
        RESET_HEADERS | {"Origin": "http://testserver.evil.example"},
        RESET_HEADERS | {"Referer": "https://evil.example/page"},
        RESET_HEADERS | {"Origin": "https://evil.example", "Referer": "http://testserver/"},
    ],
)
def test_reset_rejects_cross_site_requests(client: TestClient, headers: dict[str, str]) -> None:
    assert client.post("/api/sales", json=_sale_payload()).status_code == 201
    assert client.post("/api/reset", headers=headers).status_code == 403
    # Данные не тронуты.
    assert client.get("/api/dashboard").json()["kpi"]["sales_count"] == 5


@pytest.mark.parametrize("source", [{}, {"Origin": "http://testserver"}, {"Referer": "http://testserver/"}])
def test_reset_allows_same_origin_requests(client: TestClient, source: dict[str, str]) -> None:
    assert client.post("/api/reset", headers=RESET_HEADERS | source).status_code == 200


def test_cors_preflight_for_reset_is_not_approved(client: TestClient) -> None:
    resp = client.options(
        "/api/reset",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-requested-with",
        },
    )
    assert "access-control-allow-origin" not in resp.headers


# ---------- Кириллица без учёта регистра ----------


@pytest.mark.parametrize("name", ["товар а", "ТОВАР А", "  тОвАр А  "])
def test_cyrillic_product_name_is_matched_case_insensitively(client: TestClient, name: str) -> None:
    resp = client.post(
        "/api/batches",
        json={"product_name": name, "received_date": "2026-12-08", "qty": 1, "unit_cost": "900.00"},
    )
    assert resp.status_code == 201
    assert resp.json()["sku"] == "SKU-A"
    assert [p["product_name"] for p in client.get("/api/products").json()] == ["Товар А", "Товар Б"]
