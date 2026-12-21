import uuid

from pydantic import BaseModel, Field


class ProfileResponse(BaseModel):
    user_id: uuid.UUID
    diet: str
    allergens: list[str]
    city: str
    address: str | None
    lat: float
    lng: float
    default_budget: int | None


class ProfileUpdateRequest(BaseModel):
    diet: str | None = None
    allergens: list[str] | None = None
    city: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    default_budget: int | None = Field(default=None, gt=0)
