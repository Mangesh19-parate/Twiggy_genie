import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from app.core.config import get_settings
from app.core.errors import AppError
from app.guardrails.geo import compute_eta_minutes, is_open_now
from app.guardrails.rules import (
    check_dish_allowed,
    check_order_budget_and_acks,
    preview_ack_flags,
)
from app.guardrails.vocabulary import normalize_allergens
from app.modules.orders.schemas import (
    CancelOrderResponse,
    OrderDetailResponse,
    OrderItemOut,
    OrderPreviewResponse,
    PlaceOrderResponse,
    TimelineEntry,
)

ORDER_STAGES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")
CANCELLABLE_STAGES = frozenset({"PLACED", "ACCEPTED"})
CONFIRMATION_TTL = timedelta(minutes=5)


def derive_status_and_timeline(
    placed_at: datetime,
    cancelled_at: datetime | None,
    stage_seconds: int,
    now: datetime | None = None,
) -> tuple[str, list[TimelineEntry]]:
    cur = now or datetime.now(UTC)
    if cancelled_at is not None:
        elapsed_at_cancel = max(0.0, (cancelled_at - placed_at).total_seconds())
        reached = min(1, int(elapsed_at_cancel // max(1, stage_seconds)))
        tl = [
            TimelineEntry(
                status=ORDER_STAGES[idx],
                at=placed_at + timedelta(seconds=idx * stage_seconds),
            )
            for idx in range(reached + 1)
        ]
        tl.append(TimelineEntry(status="CANCELLED", at=cancelled_at))
        return "CANCELLED", tl

    elapsed = max(0.0, (cur - placed_at).total_seconds())
    stage_idx = min(len(ORDER_STAGES) - 1, int(elapsed // max(1, stage_seconds)))
    tl = [
        TimelineEntry(
            status=ORDER_STAGES[idx],
            at=placed_at + timedelta(seconds=idx * stage_seconds),
        )
        for idx in range(stage_idx + 1)
    ]
    return ORDER_STAGES[stage_idx], tl


class OrderRepoProto(Protocol):
    async def insert_confirmation(
        self,
        user_id: uuid.UUID,
        cart_id: uuid.UUID,
        cart_version: int,
        total: int,
        max_total: int | None,
        address_snapshot: dict[str, Any],
        needs_high_value_ack: bool,
        needs_budget_ack: bool,
        expires_at: datetime,
    ) -> dict[str, Any]: ...
    async def lock_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...
    async def consume_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None: ...
    async def create_order_and_close_cart(
        self,
        user_id: uuid.UUID,
        cart_id: uuid.UUID,
        restaurant_id: str,
        confirmation_id: uuid.UUID,
        total: int,
        eta_minutes: int,
        address_snapshot: dict[str, Any],
        items: list[dict[str, Any]],
    ) -> dict[str, Any]: ...
    async def get_order(
        self, order_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None: ...
    async def list_order_items(self, order_id: uuid.UUID) -> list[dict[str, Any]]: ...
    async def list_user_orders(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> list[dict[str, Any]]: ...
    async def mark_cancelled(
        self, order_id: uuid.UUID, user_id: uuid.UUID
    ) -> datetime: ...
    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...


class CartReaderForOrderProto(Protocol):
    async def get_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...
    async def list_cart_items(self, cart_id: uuid.UUID) -> list[dict[str, Any]]: ...


class CatalogReaderForOrderProto(Protocol):
    async def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None: ...


class ProfileReaderForOrderProto(Protocol):
    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...


class OrderService:
    def __init__(
        self,
        order_repo: OrderRepoProto,
        cart_repo: CartReaderForOrderProto,
        catalog_repo: CatalogReaderForOrderProto,
        profile_repo: ProfileReaderForOrderProto,
    ) -> None:
        self.order_repo = order_repo
        self.cart_repo = cart_repo
        self.catalog_repo = catalog_repo
        self.profile_repo = profile_repo

    async def _validate_cart_snapshot(
        self,
        user_id: uuid.UUID,
        cart: dict[str, Any] | None,
        extra_allergens: list[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], int, int]:
        if cart is None or not cart.get("restaurant_id"):
            raise AppError("CART_EMPTY", "Your cart is empty.", status_code=409)

        items = await self.cart_repo.list_cart_items(cart["id"])
        if not items:
            raise AppError("CART_EMPTY", "Your cart is empty.", status_code=409)

        profile = await self.profile_repo.get_profile(user_id)
        if profile is None:
            raise AppError("NOT_FOUND", "Profile not found.", status_code=404)

        rest = await self.catalog_repo.get_restaurant(cart["restaurant_id"])
        if rest is None:
            raise AppError("NOT_FOUND", "Restaurant not found.", status_code=404)

        settings = get_settings()
        opened, closed_reason = is_open_now(
            bool(rest["is_open"]), rest["open_hours"], settings.enforce_hours
        )
        if not opened:
            raise AppError(
                "RESTAURANT_CLOSED",
                closed_reason or "Restaurant is closed.",
                status_code=409,
            )

        blocked = set(profile["allergens"]) | set(cart.get("extra_allergens", []))
        if extra_allergens:
            blocked.update(normalize_allergens(extra_allergens))
        total = 0
        max_prep = 0
        for it in items:
            allowed, err_code, reason = check_dish_allowed(
                profile["diet"],
                blocked,
                it["veg_type"],
                bool(it["jain_friendly"]),
                it["allergens"],
                dish_label=it["dish_id"],
            )
            if not allowed:
                raise AppError(
                    err_code or "ALLERGEN_BLOCKED",
                    reason or "Cart item is no longer allowed.",
                    status_code=409,
                )
            total += int(it["price"]) * int(it["quantity"])
            max_prep = max(max_prep, int(it["prep_minutes"]))

        eta = compute_eta_minutes(
            max_prep,
            profile["lat"],
            profile["lng"],
            rest["lat"],
            rest["lng"],
            settings.delivery_speed_kmph,
        )
        return profile, rest, items, total, eta

    async def preview_order(
        self,
        user_id: uuid.UUID,
        max_total: int | None = None,
        extra_allergens: list[str] | None = None,
    ) -> OrderPreviewResponse:
        cart = await self.cart_repo.get_active_cart(user_id)
        profile, rest, items, total, eta = await self._validate_cart_snapshot(
            user_id, cart, extra_allergens=extra_allergens
        )
        assert cart is not None

        if max_total is not None and total > max_total:
            raise AppError(
                "BUDGET_EXCEEDED",
                f"Cart total ₹{total} exceeds max_total ₹{max_total}.",
                status_code=409,
                details={"total": total, "max_total": max_total},
            )

        needs_hv, needs_budget = preview_ack_flags(total, profile.get("default_budget"))
        address_snapshot = {
            "city": profile["city"],
            "address": profile.get("address"),
            "lat": profile["lat"],
            "lng": profile["lng"],
        }
        expires_at = datetime.now(UTC) + CONFIRMATION_TTL
        conf = await self.order_repo.insert_confirmation(
            user_id=user_id,
            cart_id=cart["id"],
            cart_version=int(cart["version"]),
            total=total,
            max_total=max_total,
            address_snapshot=address_snapshot,
            needs_high_value_ack=needs_hv,
            needs_budget_ack=needs_budget,
            expires_at=expires_at,
        )
        await self.order_repo.commit()

        return OrderPreviewResponse(
            confirmation_id=conf["id"],
            restaurant_id=rest["id"],
            restaurant_name=rest["name"],
            items=[
                OrderItemOut(
                    dish_id=it["dish_id"],
                    name=it["name"],
                    unit_price=int(it["price"]),
                    quantity=int(it["quantity"]),
                )
                for it in items
            ],
            total=total,
            eta_minutes=eta,
            expires_at=expires_at,
            needs_high_value_ack=needs_hv,
            needs_budget_ack=needs_budget,
            address_snapshot=address_snapshot,
        )

    async def place_order(
        self,
        user_id: uuid.UUID,
        confirmation_id: uuid.UUID,
        confirm_high_value: bool = False,
        confirm_over_budget: bool = False,
    ) -> PlaceOrderResponse:
        try:
            cart = await self.order_repo.lock_active_cart(user_id)
            conf = await self.order_repo.consume_confirmation(confirmation_id, user_id)
            if conf is None:
                raise AppError(
                    "CONFIRMATION_INVALID",
                    "Confirmation expired, already used, or unknown.",
                    status_code=409,
                )

            if (
                cart is None
                or cart["id"] != conf["cart_id"]
                or int(cart["version"]) != int(conf["cart_version"])
            ):
                raise AppError(
                    "CONFIRMATION_INVALID",
                    "Cart changed after preview; please preview again.",
                    status_code=409,
                )

            profile, rest, items, total, eta = await self._validate_cart_snapshot(
                user_id, cart
            )
            check_order_budget_and_acks(
                total=total,
                default_budget=profile.get("default_budget"),
                request_max_total=conf.get("max_total"),
                confirm_high_value=confirm_high_value,
                confirm_over_budget=confirm_over_budget,
            )

            order = await self.order_repo.create_order_and_close_cart(
                user_id=user_id,
                cart_id=cart["id"],
                restaurant_id=rest["id"],
                confirmation_id=conf["id"],
                total=total,
                eta_minutes=eta,
                address_snapshot=conf["address_snapshot"],
                items=items,
            )
            await self.order_repo.commit()
        except Exception:
            await self.order_repo.rollback()
            raise

        status, _ = derive_status_and_timeline(
            order["placed_at"],
            order.get("cancelled_at"),
            get_settings().sim_stage_seconds,
        )
        return PlaceOrderResponse(
            order_id=order["id"],
            status=status,
            eta_minutes=int(order["eta_minutes"]),
            total=int(order["total"]),
            restaurant_id=order["restaurant_id"],
            placed_at=order["placed_at"],
        )

    async def track_order(
        self, user_id: uuid.UUID, order_id: uuid.UUID, now: datetime | None = None
    ) -> OrderDetailResponse:
        order = await self.order_repo.get_order(order_id, user_id)
        if order is None:
            raise AppError("NOT_FOUND", "Order not found.", status_code=404)

        items = await self.order_repo.list_order_items(order["id"])
        status, timeline = derive_status_and_timeline(
            order["placed_at"],
            order.get("cancelled_at"),
            get_settings().sim_stage_seconds,
            now=now,
        )
        return OrderDetailResponse(
            order_id=order["id"],
            restaurant_id=order["restaurant_id"],
            restaurant_name=order.get("restaurant_name"),
            status=status,
            total=int(order["total"]),
            eta_minutes=int(order["eta_minutes"]),
            address_snapshot=order["address_snapshot"],
            placed_at=order["placed_at"],
            cancelled_at=order.get("cancelled_at"),
            items=[OrderItemOut(**it) for it in items],
            timeline=timeline,
        )

    async def list_orders(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> list[OrderDetailResponse]:
        orders = await self.order_repo.list_user_orders(user_id, limit=limit)
        stage_secs = get_settings().sim_stage_seconds
        out: list[OrderDetailResponse] = []
        for o in orders:
            status, timeline = derive_status_and_timeline(
                o["placed_at"], o.get("cancelled_at"), stage_secs
            )
            items = await self.order_repo.list_order_items(o["id"])
            out.append(
                OrderDetailResponse(
                    order_id=o["id"],
                    restaurant_id=o["restaurant_id"],
                    restaurant_name=o.get("restaurant_name"),
                    status=status,
                    total=int(o["total"]),
                    eta_minutes=int(o["eta_minutes"]),
                    address_snapshot=o["address_snapshot"],
                    placed_at=o["placed_at"],
                    cancelled_at=o.get("cancelled_at"),
                    items=[OrderItemOut(**it) for it in items],
                    timeline=timeline,
                )
            )
        return out

    async def cancel_order(
        self, user_id: uuid.UUID, order_id: uuid.UUID, now: datetime | None = None
    ) -> CancelOrderResponse:
        order = await self.order_repo.get_order(order_id, user_id)
        if order is None:
            raise AppError("NOT_FOUND", "Order not found.", status_code=404)

        status, _ = derive_status_and_timeline(
            order["placed_at"],
            order.get("cancelled_at"),
            get_settings().sim_stage_seconds,
            now=now,
        )
        if status == "CANCELLED":
            assert order["cancelled_at"] is not None
            return CancelOrderResponse(
                order_id=order["id"],
                status="CANCELLED",
                cancelled_at=order["cancelled_at"],
            )
        if status not in CANCELLABLE_STAGES:
            raise AppError(
                "CANNOT_CANCEL",
                f"Order in {status} stage cannot be cancelled.",
                status_code=409,
                details={"status": status},
            )

        cancelled_at = await self.order_repo.mark_cancelled(order["id"], user_id)
        await self.order_repo.commit()
        return CancelOrderResponse(
            order_id=order["id"], status="CANCELLED", cancelled_at=cancelled_at
        )
