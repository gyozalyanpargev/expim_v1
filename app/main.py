from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import STATIC_DIR, get_db_path
from app.database import connect, init_schema
from app.fifo import ConflictError, InsufficientStockError, NotFoundError, ensure_seeded
from app.schemas import BatchCreateRequest, BatchDTO, DashboardResponse, SaleCreateRequest, SaleDTO, StockSummaryDTO
from app.service import (
    create_batch,
    create_sale,
    delete_batch,
    delete_sale,
    fetch_batches,
    fetch_stock_summary,
    get_dashboard,
    list_sales,
    reset_database_to_tz,
)


def init_app_db() -> None:
    conn = connect(get_db_path())
    try:
        init_schema(conn)
        ensure_seeded(conn)
    finally:
        conn.close()


def get_db() -> Iterator[sqlite3.Connection]:
    conn = connect(get_db_path())
    try:
        yield conn
    finally:
        conn.close()


IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        description="Уникальный ключ формы: повторная отправка с тем же ключом не создаёт дубль",
    ),
]


def require_same_origin(
    request: Request,
    x_requested_with: Annotated[str | None, Header(description="Должен быть равен SellerFIFO")] = None,
) -> None:
    """Block cross-site calls to destructive endpoints.

    A foreign page cannot send a custom header without a CORS preflight, which this app never
    approves. Origin (or Referer when Origin is absent) must also match the requested host.
    """
    source = request.headers.get("origin") or request.headers.get("referer")
    host = request.headers.get("host", "").lower()
    try:
        same_site = source is None or urlsplit(source).netloc.lower() == host
    except ValueError:
        same_site = False
    if x_requested_with != "SellerFIFO" or not same_site:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Запрос отклонён: сброс доступен только из интерфейса приложения.",
        )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_app_db()
    yield


app = FastAPI(
    title="СеллерУчёт FIFO — Аналитика Ozon / Wildberries",
    version="1.0.0",
    description="Веб-приложение управленческой аналитики и партионного учёта FIFO на Decimal.",
    lifespan=lifespan,
)


def _sanitize_json_value(value):
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        return value
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    """Return clean 422 JSON even when the client sends raw NaN/Infinity literals."""
    sanitized_errors = _sanitize_json_value(exc.errors())
    return JSONResponse(
        status_code=422,
        content={"detail": sanitized_errors},
    )


@app.middleware("http")
async def add_security_headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data:; "
        "style-src 'self'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Интерфейс не найден.")
    return FileResponse(index_path)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/dashboard", response_model=DashboardResponse)
def api_dashboard(
    date_from: str | None = Query(default=None, description="Начало периода (ГГГГ-ММ-ДД)"),
    date_to: str | None = Query(default=None, description="Конец периода (ГГГГ-ММ-ДД)"),
    marketplace: str | None = Query(default=None, description="Ozon или Wildberries"),
    conn: sqlite3.Connection = Depends(get_db),
) -> DashboardResponse:
    try:
        return get_dashboard(conn, date_from=date_from, date_to=date_to, marketplace=marketplace)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/products", response_model=list[StockSummaryDTO])
def api_products(conn: sqlite3.Connection = Depends(get_db)) -> list[StockSummaryDTO]:
    return fetch_stock_summary(conn)


@app.get("/api/batches", response_model=list[BatchDTO])
def api_batches(conn: sqlite3.Connection = Depends(get_db)) -> list[BatchDTO]:
    return fetch_batches(conn)


@app.post("/api/batches", response_model=BatchDTO, status_code=status.HTTP_201_CREATED)
def api_create_batch(
    payload: BatchCreateRequest,
    idempotency_key: IdempotencyKey = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> BatchDTO:
    try:
        return create_batch(conn, payload, idempotency_key=idempotency_key)
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.delete("/api/batches/{batch_id}", status_code=status.HTTP_200_OK)
def api_delete_batch(
    batch_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, str]:
    try:
        delete_batch(conn, batch_id)
        return {"status": "deleted"}
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.get("/api/sales", response_model=list[SaleDTO])
def api_sales(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> list[SaleDTO]:
    try:
        return list_sales(conn, date_from=date_from, date_to=date_to, marketplace=marketplace)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.post("/api/sales", response_model=SaleDTO, status_code=status.HTTP_201_CREATED)
def api_create_sale(
    payload: SaleCreateRequest,
    idempotency_key: IdempotencyKey = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> SaleDTO:
    try:
        return create_sale(conn, payload, idempotency_key=idempotency_key)
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InsufficientStockError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.message) from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.delete("/api/sales/{sale_id}", status_code=status.HTTP_200_OK)
def api_delete_sale(
    sale_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, str]:
    try:
        delete_sale(conn, sale_id)
        return {"status": "deleted"}
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@app.post("/api/reset", response_model=DashboardResponse, dependencies=[Depends(require_same_origin)])
def api_reset(conn: sqlite3.Connection = Depends(get_db)) -> DashboardResponse:
    return reset_database_to_tz(conn)
