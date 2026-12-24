import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class OrderRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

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
    ) -> dict[str, Any]:
        row = (
            await self.session.execute(
                text(
                    """
                    insert into app.confirmations
                      (user_id, cart_id, cart_version, total, max_total,
                       address_snapshot, needs_high_value_ack, needs_budget_ack, expires_at)
                    values
                      (:user_id, :cart_id, :cart_version, :total, :max_total,
                       cast(:address_snapshot as jsonb), :needs_high_value_ack,
                       :needs_budget_ack, :expires_at)
                    returning id, user_id, cart_id, cart_version, total, max_total,
                              address_snapshot, needs_high_value_ack, needs_budget_ack,
                              expires_at, consumed_at
                    """
                ),
                {
                    "user_id": user_id,
                    "cart_id": cart_id,
                    "cart_version": cart_version,
                    "total": total,
                    "max_total": max_total,
                    "address_snapshot": json.dumps(address_snapshot),
                    "needs_high_value_ack": needs_high_value_ack,
                    "needs_budget_ack": needs_budget_ack,
                    "expires_at": expires_at,
                },
            )
        ).mappings().one()
        return dict(row)

    async def get_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select id, user_id, cart_id, cart_version, total, max_total, "
                    "       address_snapshot, needs_high_value_ack, needs_budget_ack, "
                    "       expires_at, consumed_at "
                    "from app.confirmations where id = :id and user_id = :uid"
                ),
                {"id": confirmation_id, "uid": user_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def lock_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select id, user_id, restaurant_id, extra_allergens, version, status "
                    "from app.carts where user_id = :user_id and status = 'active' "
                    "for update"
                ),
                {"user_id": user_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def consume_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "update app.confirmations set consumed_at = :now "
                    "where id = :id and user_id = :uid "
                    "  and consumed_at is null and expires_at > :now "
                    "returning id, user_id, cart_id, cart_version, total, max_total, "
                    "          address_snapshot, needs_high_value_ack, needs_budget_ack, "
                    "          expires_at, consumed_at"
                ),
                {"id": confirmation_id, "uid": user_id, "now": datetime.now(UTC)},
            )
        ).mappings().first()
        return dict(row) if row else None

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
    ) -> dict[str, Any]:
        order_row = (
            await self.session.execute(
                text(
                    """
                    insert into app.orders
                      (user_id, restaurant_id, confirmation_id, total, eta_minutes,
                       address_snapshot)
                    values
                      (:user_id, :restaurant_id, :confirmation_id, :total, :eta_minutes,
                       cast(:address_snapshot as jsonb))
                    returning id, user_id, restaurant_id, confirmation_id, total,
                              eta_minutes, address_snapshot, placed_at, cancelled_at
                    """
                ),
                {
                    "user_id": user_id,
                    "restaurant_id": restaurant_id,
                    "confirmation_id": confirmation_id,
                    "total": total,
                    "eta_minutes": eta_minutes,
                    "address_snapshot": json.dumps(address_snapshot),
                },
            )
        ).mappings().one()
        order = dict(order_row)
        for it in items:
            await self.session.execute(
                text(
                    "insert into app.order_items (order_id, dish_id, name, unit_price, quantity) "
                    "values (:order_id, :dish_id, :name, :unit_price, :quantity)"
                ),
                {
                    "order_id": order["id"],
                    "dish_id": it["dish_id"],
                    "name": it["name"],
                    "unit_price": it["price"],
                    "quantity": it["quantity"],
                },
            )
        await self.session.execute(
            text("update app.carts set status = 'ordered' where id = :cart_id"),
            {"cart_id": cart_id},
        )
        return order

    async def get_order(
        self, order_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select o.id, o.user_id, o.restaurant_id, r.name as restaurant_name, "
                    "o.confirmation_id, o.total, o.eta_minutes, o.address_snapshot, "
                    "o.placed_at, o.cancelled_at "
                    "from app.orders o join app.restaurants r on r.id = o.restaurant_id "
                    "where o.id = :id and o.user_id = :uid"
                ),
                {"id": order_id, "uid": user_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def list_order_items(self, order_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                text(
                    "select dish_id, name, unit_price, quantity "
                    "from app.order_items where order_id = :oid order by dish_id"
                ),
                {"oid": order_id},
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    async def list_user_orders(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                text(
                    "select o.id, o.restaurant_id, r.name as restaurant_name, "
                    "o.confirmation_id, o.total, "
                    "o.eta_minutes, o.address_snapshot, o.placed_at, o.cancelled_at "
                    "from app.orders o join app.restaurants r on r.id = o.restaurant_id "
                    "where o.user_id = :uid order by o.placed_at desc limit :limit"
                ),
                {"uid": user_id, "limit": limit},
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    async def mark_cancelled(
        self, order_id: uuid.UUID, user_id: uuid.UUID
    ) -> datetime:
        now = datetime.now(UTC)
        row = (
            await self.session.execute(
                text(
                    "update app.orders set cancelled_at = :now "
                    "where id = :id and user_id = :uid and cancelled_at is null "
                    "returning cancelled_at"
                ),
                {"id": order_id, "uid": user_id, "now": now},
            )
        ).one()
        return row[0]

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()
