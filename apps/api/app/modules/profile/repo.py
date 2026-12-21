import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class ProfileRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select user_id, diet, allergens, city, address, lat, lng, default_budget "
                    "from app.profiles where user_id = :user_id"
                ),
                {"user_id": user_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def upsert_profile(
        self,
        user_id: uuid.UUID,
        diet: str,
        allergens: list[str],
        city: str,
        address: str | None,
        lat: float,
        lng: float,
        default_budget: int | None,
    ) -> dict[str, Any]:
        row = (
            await self.session.execute(
                text(
                    """
                    insert into app.profiles
                      (user_id, diet, allergens, city, address, lat, lng, default_budget)
                    values
                      (:user_id, :diet, :allergens, :city, :address, :lat, :lng, :default_budget)
                    on conflict (user_id) do update set
                      diet = excluded.diet,
                      allergens = excluded.allergens,
                      city = excluded.city,
                      address = excluded.address,
                      lat = excluded.lat,
                      lng = excluded.lng,
                      default_budget = excluded.default_budget
                    returning user_id, diet, allergens, city, address, lat, lng, default_budget
                    """
                ),
                {
                    "user_id": user_id,
                    "diet": diet,
                    "allergens": allergens,
                    "city": city,
                    "address": address,
                    "lat": lat,
                    "lng": lng,
                    "default_budget": default_budget,
                },
            )
        ).mappings().one()
        return dict(row)

    async def commit(self) -> None:
        await self.session.commit()
