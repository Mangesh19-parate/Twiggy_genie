import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from app.core.db import get_sessionmaker
from app.core.errors import AppError
from app.core.security import current_user_id_var
from app.modules.cart.repo import CartRepo
from app.modules.cart.schemas import CartResponse
from app.modules.cart.service import CartService
from app.modules.catalog.repo import CatalogRepo
from app.modules.catalog.schemas import MenuResponse, SearchRestaurantsResponse
from app.modules.catalog.service import CatalogService
from app.modules.orders.repo import OrderRepo
from app.modules.orders.schemas import (
    CancelOrderResponse,
    OrderDetailResponse,
    OrderPreviewResponse,
    PlaceOrderResponse,
)
from app.modules.orders.service import OrderService
from app.modules.profile.repo import ProfileRepo


@dataclass
class MCPServices:
    catalog: CatalogService
    cart: CartService
    orders: OrderService


ServiceFactory = Callable[[], AsyncIterator[MCPServices]]
mcp_service_factory_var: ContextVar[ServiceFactory | None] = ContextVar(
    "mcp_service_factory", default=None
)
_default_service_factory: ServiceFactory | None = None


def set_default_mcp_service_factory(factory: ServiceFactory | None) -> None:
    global _default_service_factory
    _default_service_factory = factory


@asynccontextmanager
async def default_services() -> AsyncIterator[MCPServices]:
    override = mcp_service_factory_var.get() or _default_service_factory
    if override is not None:
        async with asynccontextmanager(override)() as svc:
            yield svc
        return

    async with get_sessionmaker()() as session:
        profile_repo = ProfileRepo(session)
        catalog_repo = CatalogRepo(session)
        cart_repo = CartRepo(session)
        order_repo = OrderRepo(session)
        yield MCPServices(
            catalog=CatalogService(catalog_repo, profile_repo, cart_repo),
            cart=CartService(cart_repo, catalog_repo, profile_repo),
            orders=OrderService(order_repo, cart_repo, catalog_repo, profile_repo),
        )


def _err_result(err: AppError) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(err.to_dict()))],
        is_error=True,
    )


def _require_user_id() -> uuid.UUID:
    uid = current_user_id_var.get()
    if uid is None:
        raise ValueError("Missing user_id in context")
    return uid


def _parse_uuid(value: str, label: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


async def _call(fn: Callable[[], Any]) -> Any:
    try:
        return await fn()
    except AppError as err:
        return _err_result(err)


def register_commerce_tools(mcp: MCPServer) -> None:
    @mcp.tool()
    async def search_restaurants(
        query: str | None = None,
        cuisine: str | None = None,
        veg_only: bool | None = None,
        max_price: int | None = None,
        min_rating: float | None = None,
        max_eta_minutes: int | None = None,
        min_spice: int | None = None,
        max_spice: int | None = None,
        limit: int = 5,
        extra_allergens: list[str] | None = None,
    ) -> SearchRestaurantsResponse:
        """Search restaurants in the user's city filtered by diet, allergens, and constraints."""
        uid = _require_user_id()
        async with default_services() as svc:
            return await _call(
                lambda: svc.catalog.search_restaurants(
                    user_id=uid,
                    query=query,
                    cuisine=cuisine,
                    veg_only=veg_only,
                    max_price=max_price,
                    min_rating=min_rating,
                    max_eta_minutes=max_eta_minutes,
                    min_spice=min_spice,
                    max_spice=max_spice,
                    limit=limit,
                    extra_allergens=extra_allergens,
                )
            )

    @mcp.tool()
    async def get_menu(
        restaurant_id: str,
        extra_allergens: list[str] | None = None,
    ) -> MenuResponse:
        """Fetch a restaurant's menu with allowed status and blocked reasons for the user."""
        uid = _require_user_id()
        async with default_services() as svc:
            return await _call(
                lambda: svc.catalog.get_menu(
                    uid, restaurant_id, extra_allergens=extra_allergens
                )
            )

    @mcp.tool()
    async def add_to_cart(
        dish_id: str,
        quantity: int = 1,
        extra_allergens: list[str] | None = None,
        replace_cart: bool = False,
    ) -> CartResponse:
        """Add a dish to the active cart (increments existing quantity; single restaurant)."""
        uid = _require_user_id()
        async with default_services() as svc:
            return await _call(
                lambda: svc.cart.add_to_cart(
                    user_id=uid,
                    dish_id=dish_id,
                    quantity=quantity,
                    extra_allergens=extra_allergens,
                    replace_cart=replace_cart,
                )
            )

    @mcp.tool()
    async def update_cart_item(
        dish_id: str,
        quantity: int,
        extra_allergens: list[str] | None = None,
    ) -> CartResponse:
        """Set a cart item's exact quantity (0 removes the item)."""
        uid = _require_user_id()
        async with default_services() as svc:
            return await _call(
                lambda: svc.cart.update_cart_item(
                    uid, dish_id, quantity, extra_allergens=extra_allergens
                )
            )

    @mcp.tool()
    async def view_cart() -> CartResponse:
        """View the current active cart, total, ETA, and any guardrail warnings."""
        uid = _require_user_id()
        async with default_services() as svc:
            return await _call(lambda: svc.cart.get_cart(uid))

    @mcp.tool()
    async def preview_order(
        max_total: int | None = None,
        extra_allergens: list[str] | None = None,
    ) -> OrderPreviewResponse:
        """Create an expiring order preview and confirmation_id for the active cart."""
        uid = _require_user_id()
        async with default_services() as svc:
            return await _call(
                lambda: svc.orders.preview_order(
                    uid, max_total=max_total, extra_allergens=extra_allergens
                )
            )

    @mcp.tool()
    async def place_order(
        confirmation_id: str,
        confirm_high_value: bool = False,
        confirm_over_budget: bool = False,
    ) -> PlaceOrderResponse:
        """Place an order using a valid confirmation_id from preview_order."""
        uid = _require_user_id()
        cid = _parse_uuid(confirmation_id, "confirmation_id")
        if cid is None:
            return _err_result(AppError("VALIDATION_ERROR", "Invalid confirmation_id.", 422))  # type: ignore[return-value]
        async with default_services() as svc:
            return await _call(
                lambda: svc.orders.place_order(
                    user_id=uid,
                    confirmation_id=cid,
                    confirm_high_value=confirm_high_value,
                    confirm_over_budget=confirm_over_budget,
                )
            )

    @mcp.tool()
    async def track_order(order_id: str) -> OrderDetailResponse:
        """Track an order's current status and timeline."""
        uid = _require_user_id()
        oid = _parse_uuid(order_id, "order_id")
        if oid is None:
            return _err_result(AppError("VALIDATION_ERROR", "Invalid order_id.", 422))  # type: ignore[return-value]
        async with default_services() as svc:
            return await _call(lambda: svc.orders.track_order(uid, oid))

    @mcp.tool()
    async def cancel_order(order_id: str) -> CancelOrderResponse:
        """Cancel an order (allowed only in PLACED or ACCEPTED stages)."""
        uid = _require_user_id()
        oid = _parse_uuid(order_id, "order_id")
        if oid is None:
            return _err_result(AppError("VALIDATION_ERROR", "Invalid order_id.", 422))  # type: ignore[return-value]
        async with default_services() as svc:
            return await _call(lambda: svc.orders.cancel_order(uid, oid))
