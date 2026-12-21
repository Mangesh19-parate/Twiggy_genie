import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class PreviewOrderRequest(BaseModel):
    max_total: int | None = Field(default=None, gt=0)


class OrderItemOut(BaseModel):
    dish_id: str
    name: str
    unit_price: int
    quantity: int


class OrderPreviewResponse(BaseModel):
    confirmation_id: uuid.UUID
    restaurant_id: str
    restaurant_name: str
    items: list[OrderItemOut]
    total: int
    eta_minutes: int
    expires_at: datetime
    needs_high_value_ack: bool
    needs_budget_ack: bool
    address_snapshot: dict[str, Any]


class PlaceOrderRequest(BaseModel):
    confirmation_id: uuid.UUID
    confirm_high_value: bool = False
    confirm_over_budget: bool = False


class PlaceOrderResponse(BaseModel):
    order_id: uuid.UUID
    status: str
    eta_minutes: int
    total: int
    restaurant_id: str
    placed_at: datetime


class TimelineEntry(BaseModel):
    status: str
    at: datetime


class OrderDetailResponse(BaseModel):
    order_id: uuid.UUID
    restaurant_id: str
    restaurant_name: str | None = None
    status: str
    total: int
    eta_minutes: int
    address_snapshot: dict[str, Any]
    placed_at: datetime
    cancelled_at: datetime | None = None
    items: list[OrderItemOut] = Field(default_factory=list)
    timeline: list[TimelineEntry] = Field(default_factory=list)


class CancelOrderResponse(BaseModel):
    order_id: uuid.UUID
    status: str
    cancelled_at: datetime
