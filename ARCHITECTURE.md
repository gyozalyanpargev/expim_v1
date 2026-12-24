# Архитектура «СеллерУчёт FIFO»

## 1. Обзор системы

Приложение построено по модульной слоистой архитектуре на **FastAPI + SQLite + vanilla JS/SVG**:

- **`app/money.py`** — единая точка денежной и процентной арифметики строго на `Decimal` с округлением `ROUND_HALF_UP`. Хранение сумм в SQLite ведётся в **целых копейках (`INTEGER`)**, что исключает погрешности IEEE-754 как в Python, так и в SQL-агрегациях.
- **`app/database.py`** — подключение к SQLite с обязательным включением `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, `WAL`-режимом, `BEGIN IMMEDIATE`-транзакциями, `CHECK`-ограничениями, `ON DELETE RESTRICT` и индексами по датам и внешним ключам.
- **`app/fifo.py`** — детерминированный хронологический движок FIFO и загрузка эталонных данных (автоматический seed при пустой БД и явный сброс к ТЗ).
- **`app/schemas.py`** — строгие Pydantic v2 модели с защитой от `NaN`, `Infinity`, `-Infinity`, отрицательных значений, логических типов вместо чисел, дробных количеств и невалидных календарных дат.
- **`app/service.py`** — прикладной слой: расчёт KPI за выбранный период, актуальные остатки склада (не зависят от фильтра периода), детализация списаний по партиям, сверка баланса закупок, аналитика по площадкам и товарам.
- **`app/main.py`** — REST API, заголовки безопасности (`CSP`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) и раздача статического интерфейса.
- **`static/`** — чистый адаптивный интерфейс со светлой/тёмной темой, SVG-графиками и защитой от XSS (все элементы создаются через `document.createElement` / `textContent`, без подстановки пользовательских строк в `innerHTML`).

## 2. Схема базы данных (ER-диаграмма)

```mermaid
erDiagram
    PRODUCTS ||--o{ BATCHES : "has receipts"
    PRODUCTS ||--o{ SALES : "has sales"
    SALES ||--|{ SALE_ALLOCATIONS : "writes off"
    BATCHES ||--o{ SALE_ALLOCATIONS : "allocates from"

    PRODUCTS {
        INTEGER id PK
        TEXT sku UK "UNIQUE, NOT EMPTY"
        TEXT name UK "UNIQUE, NOT EMPTY"
        TEXT created_at
    }

    BATCHES {
        INTEGER id PK
        INTEGER product_id FK "ON DELETE RESTRICT"
        TEXT received_date "INDEX, YYYY-MM-DD"
        INTEGER unit_cost_kopecks "CHECK >= 0"
        INTEGER qty_received "CHECK > 0"
        INTEGER qty_remaining "CHECK 0..qty_received"
        TEXT supplier_note
        TEXT created_at
    }

    SALES {
        INTEGER id PK
        INTEGER product_id FK "ON DELETE RESTRICT"
        TEXT sale_date "INDEX, YYYY-MM-DD"
        TEXT marketplace "CHECK Ozon|Wildberries"
        INTEGER qty "CHECK > 0"
        INTEGER unit_price_kopecks "CHECK >= 0"
        INTEGER revenue_kopecks "CHECK = unit_price * qty"
        INTEGER commission_kopecks "CHECK >= 0"
        INTEGER logistics_kopecks "CHECK >= 0"
        INTEGER ads_kopecks "CHECK >= 0"
        INTEGER cogs_kopecks "CHECK >= 0"
        TEXT note
        TEXT created_at
    }

    SALE_ALLOCATIONS {
        INTEGER id PK
        INTEGER sale_id FK "ON DELETE RESTRICT"
        INTEGER batch_id FK "ON DELETE RESTRICT"
        INTEGER qty_allocated "CHECK > 0"
        INTEGER unit_cost_kopecks "CHECK >= 0"
        INTEGER cost_total_kopecks "CHECK = qty * unit_cost"
    }
```

## 3. Хронологический пересчёт FIFO

При добавлении поступления или продажи (включая операции **задним числом**), а также при удалении продажи:

1. Открывается атомарная транзакция `BEGIN IMMEDIATE`.
2. Новая запись вставляется (или удаляется) в рамках транзакции.
3. Движок `recalculate_product_fifo(conn, product_id)` загружает все партии товара в порядке `(received_date ASC, id ASC)` и все продажи в порядке `(sale_date ASC, id ASC)`.
4. Поступления с датой `received_date <= sale_date` доступны для списания на дату продажи (внутри одного дня приход обрабатывается раньше расхода).
5. Если на любой исторической дате доступного остатка меньше, чем требует продажа, выбрасывается `InsufficientStockError` — транзакция полностью откатывается (`ROLLBACK`), клиент получает **HTTP 409 Conflict**.
6. При успешном проходе:
   - удаляются дочерние строки `sale_allocations` товара (родительские `batches` и `sales` не удаляются, поэтому `ON DELETE RESTRICT` полностью соблюдается);
   - обновляются `batches.qty_remaining` и `sales.cogs_kopecks`;
   - записываются новые детализированные строки `sale_allocations`.
7. Транзакция фиксируется (`COMMIT`).

```mermaid
flowchart TD
    A["HTTP POST /api/batches или /api/sales"] --> B["Pydantic-валидация (даты, >=0, без NaN/Inf)"]
    B -->|Ошибка| C["HTTP 422 Unprocessable Entity"]
    B -->|OK| D["BEGIN IMMEDIATE транзакция SQLite"]
    D --> E["Вставка партии / продажи"]
    E --> F["Загрузка всех партий и продаж товара по хронологии"]
    F --> G{"Достаточно остатка на каждую дату продажи?"}
    G -->|Нет| H["ROLLBACK + InsufficientStockError"]
    H --> I["HTTP 409 Conflict"]
    G -->|Да| J["Перезапись sale_allocations, batches.qty_remaining, sales.cogs_kopecks"]
    J --> K["COMMIT"]
    K --> L["HTTP 201 Created + актуальный DTO"]
```

## 4. Защита целостности и безопасности

- **SQLite целостность**: `PRAGMA foreign_keys = ON`, `ON DELETE RESTRICT`, строгие `CHECK`-ограничения на формат даты (`GLOB`), маркетплейс, неотрицательные суммы, `qty_remaining <= qty_received`, равенство `revenue_kopecks = unit_price_kopecks * qty` и `cost_total_kopecks = qty_allocated * unit_cost_kopecks`.
- **Индексы**: составные индексы `(product_id, received_date, id)`, `(product_id, sale_date, id)`, `(marketplace, sale_date)`, а также индексы по `received_date`, `sale_date`, `sale_id`, `batch_id`.
- **XSS и CSP**:
  - `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'` — без inline-скриптов, без `onclick`-атрибутов, без внешних CDN.
  - Интерфейс формирует DOM безопасно через `document.createElement` и `textContent`.
- **Защита от дублей**: форма отправляет `Idempotency-Key`; ключ и запись сохраняются в одной транзакции (`idempotency_keys`), повтор возвращает уже созданную запись, тот же ключ с другими данными — `409`.
- **Защита сброса**: `/api/reset` требует заголовок `X-Requested-With: SellerFIFO` и совпадение `Origin` / `Referer` с адресом приложения, иначе `403`.
- **Названия товаров** сравниваются в Python через `.strip().casefold()`, так как `lower()` в SQLite не меняет регистр кириллицы.
- **Инвариант баланса учёта**: за всё время выполняется точное равенство:
  - `SUM(qty_received * unit_cost_kopecks) == SUM(sales.cogs_kopecks) + SUM(qty_remaining * unit_cost_kopecks)`
  - `SUM(qty_received) == SUM(sales.qty) + SUM(qty_remaining)`.
