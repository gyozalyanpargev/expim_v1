-- Управленческий SQL-отчёт для базы SQLite (СеллерУчёт FIFO)
-- Денежные значения хранятся в целых копейках (*_kopecks),
-- что гарантирует точную целочисленную агрегацию без float-погрешности.

-- 1. Детальный отчёт по продажам с разбивкой расходов и списаний FIFO
--    (параметры периода можно подставить в WHERE s.sale_date BETWEEN '2026-12-01' AND '2026-12-31')
SELECT
    s.id AS sale_id,
    s.sale_date,
    s.marketplace,
    p.sku,
    p.name AS product_name,
    s.qty,
    printf('%.2f', s.unit_price_kopecks / 100.0) AS unit_price_rub,
    printf('%.2f', s.revenue_kopecks / 100.0) AS revenue_rub,
    printf('%.2f', s.cogs_kopecks / 100.0) AS fifo_cogs_rub,
    printf('%.2f', (s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks) / 100.0) AS expenses_rub,
    printf(
        '%.2f',
        (s.revenue_kopecks - s.cogs_kopecks - (s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks)) / 100.0
    ) AS profit_rub,
    CASE
        WHEN s.revenue_kopecks > 0 THEN
            printf(
                '%.2f',
                (
                    (s.revenue_kopecks - s.cogs_kopecks - (s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks)) * 100.0
                ) / s.revenue_kopecks
            )
        ELSE '0.00'
    END AS margin_percent,
    GROUP_CONCAT(
        'Партия #' || sa.batch_id || ' (' || b.received_date || '): ' ||
        sa.qty_allocated || ' шт. × ' || printf('%.2f', sa.unit_cost_kopecks / 100.0) || ' ₽',
        '; '
    ) AS fifo_allocations
FROM sales s
JOIN products p ON p.id = s.product_id
LEFT JOIN sale_allocations sa ON sa.sale_id = s.id
LEFT JOIN batches b ON b.id = sa.batch_id
GROUP BY s.id
ORDER BY s.sale_date ASC, s.id ASC;

-- 2. Итоговые KPI за период по площадкам (Ozon / Wildberries) и строка ИТОГО
SELECT
    s.marketplace,
    COUNT(*) AS sales_count,
    SUM(s.qty) AS units_sold,
    printf('%.2f', SUM(s.revenue_kopecks) / 100.0) AS revenue_rub,
    printf('%.2f', SUM(s.cogs_kopecks) / 100.0) AS fifo_cogs_rub,
    printf('%.2f', SUM(s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks) / 100.0) AS expenses_rub,
    printf(
        '%.2f',
        SUM(s.revenue_kopecks - s.cogs_kopecks - (s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks)) / 100.0
    ) AS profit_rub
FROM sales s
GROUP BY s.marketplace
UNION ALL
SELECT
    'ИТОГО',
    COUNT(*),
    COALESCE(SUM(s.qty), 0),
    printf('%.2f', COALESCE(SUM(s.revenue_kopecks), 0) / 100.0),
    printf('%.2f', COALESCE(SUM(s.cogs_kopecks), 0) / 100.0),
    printf('%.2f', COALESCE(SUM(s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks), 0) / 100.0),
    printf(
        '%.2f',
        COALESCE(SUM(s.revenue_kopecks - s.cogs_kopecks - (s.commission_kopecks + s.logistics_kopecks + s.ads_kopecks)), 0) / 100.0
    )
FROM sales s;

-- 3. Актуальные остатки склада на текущий момент (не зависят от фильтра периода продаж)
SELECT
    p.sku,
    p.name AS product_name,
    COALESCE(SUM(b.qty_received), 0) AS qty_received,
    COALESCE(SUM(b.qty_remaining), 0) AS qty_remaining,
    printf('%.2f', COALESCE(SUM(b.qty_remaining * b.unit_cost_kopecks), 0) / 100.0) AS stock_value_rub
FROM products p
LEFT JOIN batches b ON b.product_id = p.id
GROUP BY p.id, p.sku, p.name
ORDER BY p.id ASC;
