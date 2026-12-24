from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.money import validate_non_negative_money

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_QTY = 1_000_000


def _parse_strict_date(value: Any, *, field_name: str = "дата") -> dt.date:
    if isinstance(value, dt.datetime):
        raise ValueError(f"Поле «{field_name}» должно быть датой в формате ГГГГ-ММ-ДД.")
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Поле «{field_name}» должно быть строкой в формате ГГГГ-ММ-ДД.")
    raw = value.strip()
    if not ISO_DATE_RE.match(raw):
        raise ValueError(f"Поле «{field_name}» должно быть в формате ГГГГ-ММ-ДД.")
    try:
        parsed = dt.date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Некорректная календарная дата: {raw}.") from exc
    if parsed.year < 2000 or parsed.year > 2100:
        raise ValueError(f"Дата должна быть в диапазоне 2000–2100 гг.")
    return parsed


def _parse_strict_qty(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("Количество должно быть целым числом, а не логическим значением.")
    if isinstance(value, float):
        raise ValueError("Количество должно быть целым числом без дробной части.")
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or not re.match(r"^-?\d+$", cleaned):
            raise ValueError("Количество должно быть целым положительным числом.")
        parsed = int(cleaned)
    elif isinstance(value, int):
        parsed = value
    else:
        raise ValueError("Количество должно быть целым числом.")

    if parsed <= 0:
        raise ValueError("Количество должно быть больше нуля.")
    if parsed > MAX_QTY:
        raise ValueError(f"Количество не может превышать {MAX_QTY}.")
    return parsed


class StrictBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class BatchCreateRequest(StrictBaseModel):
    product_id: int | None = Field(default=None, ge=1)
    product_name: str | None = Field(default=None, max_length=120)
    sku: str | None = Field(default=None, max_length=40)
    received_date: dt.date
    qty: int
    unit_cost: Decimal
    supplier_note: str = Field(default="", max_length=240)

    @field_validator("received_date", mode="before")
    @classmethod
    def _val_date(cls, value: Any) -> dt.date:
        return _parse_strict_date(value, field_name="дата поступления")

    @field_validator("qty", mode="before")
    @classmethod
    def _val_qty(cls, value: Any) -> int:
        return _parse_strict_qty(value)

    @field_validator("unit_cost", mode="before")
    @classmethod
    def _val_unit_cost(cls, value: Any) -> Decimal:
        return validate_non_negative_money(value, field_name="себестоимость за шт.")

    @field_validator("product_name")
    @classmethod
    def _val_product_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Название товара не может быть пустым.")
        return cleaned

    @field_validator("sku")
    @classmethod
    def _val_sku(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _require_product_ref(self) -> "BatchCreateRequest":
        if self.product_id is None and not self.product_name:
            raise ValueError("Укажите существующий товар (product_id) или название нового товара.")
        return self


class SaleCreateRequest(StrictBaseModel):
    product_id: int = Field(ge=1)
    sale_date: dt.date
    marketplace: Literal["Ozon", "Wildberries"]
    qty: int
    unit_price: Decimal
    commission: Decimal = Decimal("0.00")
    logistics: Decimal = Decimal("0.00")
    ads: Decimal = Decimal("0.00")
    note: str = Field(default="", max_length=240)

    @field_validator("sale_date", mode="before")
    @classmethod
    def _val_date(cls, value: Any) -> dt.date:
        return _parse_strict_date(value, field_name="дата продажи")

    @field_validator("qty", mode="before")
    @classmethod
    def _val_qty(cls, value: Any) -> int:
        return _parse_strict_qty(value)

    @field_validator("unit_price", mode="before")
    @classmethod
    def _val_unit_price(cls, value: Any) -> Decimal:
        return validate_non_negative_money(value, field_name="цена продажи")

    @field_validator("commission", mode="before")
    @classmethod
    def _val_commission(cls, value: Any) -> Decimal:
        return validate_non_negative_money(value, field_name="комиссия")

    @field_validator("logistics", mode="before")
    @classmethod
    def _val_logistics(cls, value: Any) -> Decimal:
        return validate_non_negative_money(value, field_name="логистика")

    @field_validator("ads", mode="before")
    @classmethod
    def _val_ads(cls, value: Any) -> Decimal:
        return validate_non_negative_money(value, field_name="реклама")


class AllocationDTO(BaseModel):
    batch_id: int
    received_date: str
    supplier_note: str
    qty_allocated: int
    unit_cost: str
    cost_total: str


class SaleDTO(BaseModel):
    id: int
    product_id: int
    sku: str
    product_name: str
    sale_date: str
    marketplace: str
    qty: int
    unit_price: str
    revenue: str
    commission: str
    logistics: str
    ads: str
    total_expenses: str
    cogs: str
    profit: str
    margin_percent: str
    note: str
    allocations: list[AllocationDTO]


class BatchDTO(BaseModel):
    id: int
    product_id: int
    sku: str
    product_name: str
    received_date: str
    unit_cost: str
    qty_received: int
    qty_remaining: int
    qty_sold: int
    batch_value_total: str
    remaining_value: str
    status: Literal["in_stock", "partial", "depleted"]
    supplier_note: str
    allocations_count: int


class StockSummaryDTO(BaseModel):
    product_id: int
    sku: str
    product_name: str
    qty_received_total: int
    qty_sold_total: int
    qty_remaining: int
    avg_unit_cost: str
    stock_value: str


class ProductAnalyticsDTO(BaseModel):
    product_id: int
    sku: str
    product_name: str
    sales_count: int
    qty_sold: int
    revenue: str
    cogs: str
    expenses: str
    profit: str
    margin_percent: str
    current_stock_qty: int
    current_stock_value: str


class MarketplaceSummaryDTO(BaseModel):
    marketplace: str
    sales_count: int
    qty_sold: int
    revenue: str
    cogs: str
    commission: str
    logistics: str
    ads: str
    expenses: str
    profit: str
    margin_percent: str
    revenue_share_percent: str


class DailySeriesDTO(BaseModel):
    date: str
    revenue: str
    cogs: str
    expenses: str
    profit: str
    sales_count: int


class KpiDTO(BaseModel):
    revenue: str
    cogs: str
    expenses: str
    commission: str
    logistics: str
    ads: str
    profit: str
    margin_percent: str
    cogs_share_percent: str
    expenses_share_percent: str
    sales_count: int
    units_sold: int
    stock_value: str
    stock_units: int


class ReconciliationDTO(BaseModel):
    total_purchased_value: str
    total_purchased_units: int
    all_time_cogs: str
    all_time_sold_units: int
    current_stock_value: str
    current_stock_units: int
    value_balanced: bool
    units_balanced: bool


class DashboardResponse(BaseModel):
    date_from: str | None
    date_to: str | None
    marketplace: str | None
    min_date: str | None
    max_date: str | None
    kpi: KpiDTO
    stock_summary: list[StockSummaryDTO]
    products: list[ProductAnalyticsDTO]
    marketplaces: list[MarketplaceSummaryDTO]
    daily_series: list[DailySeriesDTO]
    sales: list[SaleDTO]
    batches: list[BatchDTO]
    reconciliation: ReconciliationDTO
