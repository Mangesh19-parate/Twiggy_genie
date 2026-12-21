import asyncio
import json
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.core.config import get_settings
from app.modules.auth.deps import get_order_service, require_session_user
from app.modules.orders.schemas import (
    CancelOrderResponse,
    OrderDetailResponse,
    OrderPreviewResponse,
    PlaceOrderRequest,
    PlaceOrderResponse,
    PreviewOrderRequest,
)
from app.modules.orders.service import OrderService

router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post("/preview", response_model=OrderPreviewResponse)
async def preview_order(
    body: PreviewOrderRequest | None = None,
    user_id: uuid.UUID = Depends(require_session_user),
    orders: OrderService = Depends(get_order_service),
) -> OrderPreviewResponse:
    max_total = body.max_total if body else None
    return await orders.preview_order(user_id=user_id, max_total=max_total)


@router.post("", response_model=PlaceOrderResponse, status_code=201)
async def place_order(
    body: PlaceOrderRequest,
    user_id: uuid.UUID = Depends(require_session_user),
    orders: OrderService = Depends(get_order_service),
) -> PlaceOrderResponse:
    return await orders.place_order(
        user_id=user_id,
        confirmation_id=body.confirmation_id,
        confirm_high_value=body.confirm_high_value,
        confirm_over_budget=body.confirm_over_budget,
    )


@router.get("", response_model=list[OrderDetailResponse])
async def list_orders(
    user_id: uuid.UUID = Depends(require_session_user),
    orders: OrderService = Depends(get_order_service),
) -> list[OrderDetailResponse]:
    return await orders.list_orders(user_id=user_id)


@router.get("/{order_id}", response_model=OrderDetailResponse)
async def track_order(
    order_id: uuid.UUID,
    user_id: uuid.UUID = Depends(require_session_user),
    orders: OrderService = Depends(get_order_service),
) -> OrderDetailResponse:
    return await orders.track_order(user_id=user_id, order_id=order_id)


@router.post("/{order_id}/cancel", response_model=CancelOrderResponse)
async def cancel_order(
    order_id: uuid.UUID,
    user_id: uuid.UUID = Depends(require_session_user),
    orders: OrderService = Depends(get_order_service),
) -> CancelOrderResponse:
    return await orders.cancel_order(user_id=user_id, order_id=order_id)


@router.get("/{order_id}/events")
async def order_events(
    order_id: uuid.UUID,
    request: Request,
    user_id: uuid.UUID = Depends(require_session_user),
    orders: OrderService = Depends(get_order_service),
) -> StreamingResponse:
    # Check ownership before opening stream
    initial = await orders.track_order(user_id=user_id, order_id=order_id)
    poll_interval = max(0.5, min(5.0, get_settings().sim_stage_seconds / 2))

    async def event_stream() -> AsyncIterator[str]:
        last_status = ""
        current = initial
        while True:
            if current.status != last_status:
                last_status = current.status
                yield f"data: {json.dumps(current.model_dump(mode='json'))}\n\n"
            if current.status in {"DELIVERED", "CANCELLED"}:
                break
            if await request.is_disconnected():
                break
            await asyncio.sleep(poll_interval)
            current = await orders.track_order(user_id=user_id, order_id=order_id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
