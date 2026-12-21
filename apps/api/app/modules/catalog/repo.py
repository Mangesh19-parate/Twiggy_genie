from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class CatalogRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_restaurants_in_city(self, city: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                text(
                    "select id, name, city, cuisine, lat, lng, rating, "
                    "open_hours, is_open, price_band "
                    "from app.restaurants where lower(city) = lower(:city) "
                    "order by rating desc nulls last, id"
                ),
                {"city": city},
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    async def list_dishes_for_restaurants(
        self, restaurant_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not restaurant_ids:
            return []
        rows = (
            await self.session.execute(
                text(
                    "select id, restaurant_id, name, veg_type, jain_friendly, "
                    "spice_level, allergens, price, prep_minutes, rating "
                    "from app.dishes where restaurant_id = any(:rids) "
                    "order by rating desc nulls last, id"
                ),
                {"rids": restaurant_ids},
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    async def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select id, name, city, cuisine, lat, lng, rating, "
                    "open_hours, is_open, price_band "
                    "from app.restaurants where id = :id"
                ),
                {"id": restaurant_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def get_dish_with_restaurant(self, dish_id: str) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select d.id, d.restaurant_id, d.name, d.veg_type, d.jain_friendly, "
                    "d.spice_level, d.allergens, d.price, d.prep_minutes, d.rating, "
                    "r.name as restaurant_name, r.city as restaurant_city, "
                    "r.lat as restaurant_lat, r.lng as restaurant_lng, "
                    "r.open_hours as restaurant_open_hours, r.is_open as restaurant_is_open "
                    "from app.dishes d join app.restaurants r on r.id = d.restaurant_id "
                    "where d.id = :dish_id"
                ),
                {"dish_id": dish_id},
            )
        ).mappings().first()
        return dict(row) if row else None
