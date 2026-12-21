import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class SignupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    address: str | None = None
    default_budget: int | None = Field(default=None, gt=0)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class AuthUserResponse(BaseModel):
    user_id: uuid.UUID
    email: str


class TokenCreateResponse(BaseModel):
    token: str
    expires_at: datetime


class EvalTokenRequest(BaseModel):
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int | None = Field(default=None, gt=0)


class EvalTokenResponse(BaseModel):
    token: str
