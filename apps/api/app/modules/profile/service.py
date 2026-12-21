import uuid
from typing import Any, Protocol

from app.core.errors import AppError
from app.guardrails.vocabulary import normalize_allergens, normalize_diet, resolve_city
from app.modules.profile.schemas import ProfileUpdateRequest


class ProfileRepoFullProto(Protocol):
    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...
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
    ) -> dict[str, Any]: ...
    async def commit(self) -> None: ...


class ProfileService:
    def __init__(self, repo: ProfileRepoFullProto) -> None:
        self.repo = repo

    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any]:
        profile = await self.repo.get_profile(user_id)
        if profile is None:
            raise AppError("NOT_FOUND", "Profile not found.", status_code=404)
        return profile

    async def update_profile(
        self, user_id: uuid.UUID, req: ProfileUpdateRequest
    ) -> dict[str, Any]:
        current = await self.get_profile(user_id)

        diet = normalize_diet(req.diet) if req.diet is not None else current["diet"]
        allergens = (
            normalize_allergens(req.allergens)
            if req.allergens is not None
            else list(current["allergens"])
        )

        if req.city is not None:
            city, default_lat, default_lng = resolve_city(req.city)
            lat = req.lat if req.lat is not None else default_lat
            lng = req.lng if req.lng is not None else default_lng
        else:
            city = current["city"]
            lat = req.lat if req.lat is not None else current["lat"]
            lng = req.lng if req.lng is not None else current["lng"]

        fields_set = req.model_fields_set
        address = req.address if "address" in fields_set else current["address"]
        default_budget = (
            req.default_budget
            if "default_budget" in fields_set
            else current["default_budget"]
        )

        updated = await self.repo.upsert_profile(
            user_id=user_id,
            diet=diet,
            allergens=allergens,
            city=city,
            address=address,
            lat=lat,
            lng=lng,
            default_budget=default_budget,
        )
        await self.repo.commit()
        return updated
