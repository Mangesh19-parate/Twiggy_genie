import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class CartRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select id, user_id, restaurant_id, extra_allergens, version, status "
                    "from app.carts where user_id = :user_id and status = 'active'"
                ),
                {"user_id": user_id},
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

    async def create_active_cart(
        self,
        user_id: uuid.UUID,
        restaurant_id: str | None,
        extra_allergens: list[str],
    ) -> dict[str, Any]:
        row = (
            await self.session.execute(
                text(
                    "insert into app.carts (user_id, restaurant_id, extra_allergens) "
                    "values (:user_id, :restaurant_id, :extra_allergens) "
                    "on conflict (user_id) where status = 'active' do nothing "
                    "returning id, user_id, restaurant_id, extra_allergens, version, status"
                ),
                {
                    "user_id": user_id,
                    "restaurant_id": restaurant_id,
                    "extra_allergens": extra_allergens,
                },
            )
        ).mappings().first()
        if row is not None:
            return dict(row)
        existing = await self.lock_active_cart(user_id)
        assert existing is not None
        return existing

    async def update_cart_meta(
        self,
        cart_id: uuid.UUID,
        restaurant_id: str | None,
        extra_allergens: list[str],
    ) -> int:
        row = (
            await self.session.execute(
                text(
                    "update app.carts "
                    "set restaurant_id = :restaurant_id, "
                    "    extra_allergens = :extra_allergens, "
                    "    version = version + 1 "
                    "where id = :cart_id "
                    "returning version"
                ),
                {
                    "cart_id": cart_id,
                    "restaurant_id": restaurant_id,
                    "extra_allergens": extra_allergens,
                },
            )
        ).one()
        return int(row[0])

    async def list_cart_items(self, cart_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                text(
                    "select ci.dish_id, ci.quantity, d.name, d.price, d.prep_minutes, "
                    "d.veg_type, d.jain_friendly, d.allergens, d.restaurant_id "
                    "from app.cart_items ci "
                    "join app.dishes d on d.id = ci.dish_id "
                    "where ci.cart_id = :cart_id "
                    "order by d.id"
                ),
                {"cart_id": cart_id},
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    async def set_cart_item(
        self, cart_id: uuid.UUID, dish_id: str, quantity: int
    ) -> None:
        if quantity <= 0:
            await self.session.execute(
                text(
                    "delete from app.cart_items "
                    "where cart_id = :cart_id and dish_id = :dish_id"
                ),
                {"cart_id": cart_id, "dish_id": dish_id},
            )
        else:
            await self.session.execute(
                text(
                    "insert into app.cart_items (cart_id, dish_id, quantity) "
                    "values (:cart_id, :dish_id, :quantity) "
                    "on conflict (cart_id, dish_id) do update set quantity = excluded.quantity"
                ),
                {"cart_id": cart_id, "dish_id": dish_id, "quantity": quantity},
            )

    async def clear_cart_items(self, cart_id: uuid.UUID) -> None:
        await self.session.execute(
            text("delete from app.cart_items where cart_id = :cart_id"),
            {"cart_id": cart_id},
        )

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()
