import uuid
from datetime import datetime
from typing import Any, Protocol

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import (
    eval_limiter,
    generate_token,
    hash_password,
    hash_token,
    login_limiter,
    token_expiry,
    verify_password,
)
from app.guardrails.vocabulary import normalize_allergens, normalize_diet, resolve_city
from app.modules.auth.schemas import EvalTokenRequest, SignupRequest


class AuthRepoProto(Protocol):
    async def get_user_by_email(self, email: str) -> dict[str, Any] | None: ...
    async def get_user_by_id(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...
    async def create_user(
        self, email: str, password_hash: str | None, is_eval: bool = False
    ) -> uuid.UUID: ...
    async def insert_token(
        self, token_hash: bytes, user_id: uuid.UUID, kind: str, expires_at: datetime
    ) -> None: ...
    async def lookup_token(
        self, token_hash: bytes, allowed_kinds: tuple[str, ...]
    ) -> uuid.UUID | None: ...
    async def revoke_token(self, token_hash: bytes) -> None: ...
    async def revoke_user_tokens(self, user_id: uuid.UUID, kind: str) -> int: ...
    async def trim_eval_users(self, cap: int) -> None: ...
    async def commit(self) -> None: ...


class ProfileRepoProto(Protocol):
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


class AuthService:
    def __init__(self, auth_repo: AuthRepoProto, profile_repo: ProfileRepoProto) -> None:
        self.auth_repo = auth_repo
        self.profile_repo = profile_repo

    async def signup(self, req: SignupRequest) -> tuple[uuid.UUID, str, str]:
        email = req.email.strip().lower()
        if "@" not in email or "." not in email.split("@")[-1]:
            raise AppError("VALIDATION_ERROR", "Invalid email.", status_code=422)

        existing = await self.auth_repo.get_user_by_email(email)
        if existing is not None:
            raise AppError("VALIDATION_ERROR", "Email already registered.", status_code=422)

        pw_hash = hash_password(req.password)
        diet = normalize_diet(req.diet)
        allergens = normalize_allergens(req.allergens)
        city, lat, lng = resolve_city(req.city)

        user_id = await self.auth_repo.create_user(email=email, password_hash=pw_hash)
        await self.profile_repo.upsert_profile(
            user_id=user_id,
            diet=diet,
            allergens=allergens,
            city=city,
            address=req.address,
            lat=lat,
            lng=lng,
            default_budget=req.default_budget,
        )
        raw_token, token_hash = generate_token()
        await self.auth_repo.insert_token(
            token_hash=token_hash,
            user_id=user_id,
            kind="session",
            expires_at=token_expiry("session"),
        )
        await self.auth_repo.commit()
        return user_id, email, raw_token

    async def login(self, email: str, password: str, client_ip: str) -> tuple[uuid.UUID, str, str]:
        norm_email = email.strip().lower()
        login_limiter.check(f"ip:{client_ip}")
        login_limiter.check(f"email:{norm_email}")

        user = await self.auth_repo.get_user_by_email(norm_email)
        if (
            user is None
            or not user.get("password_hash")
            or not verify_password(password, user["password_hash"])
        ):
            raise AppError("UNAUTHENTICATED", "Invalid email or password.", status_code=401)

        raw_token, token_hash = generate_token()
        await self.auth_repo.insert_token(
            token_hash=token_hash,
            user_id=user["id"],
            kind="session",
            expires_at=token_expiry("session"),
        )
        await self.auth_repo.commit()
        return user["id"], user["email"], raw_token

    async def logout(self, raw_token: str | None) -> None:
        if raw_token:
            await self.auth_repo.revoke_token(hash_token(raw_token))
            await self.auth_repo.commit()

    async def resolve_token(
        self, raw_token: str, allowed_kinds: tuple[str, ...]
    ) -> uuid.UUID | None:
        return await self.auth_repo.lookup_token(hash_token(raw_token), allowed_kinds)

    async def create_mcp_token(self, user_id: uuid.UUID) -> tuple[str, datetime]:
        raw_token, token_hash = generate_token()
        expires_at = token_expiry("mcp")
        await self.auth_repo.insert_token(
            token_hash=token_hash,
            user_id=user_id,
            kind="mcp",
            expires_at=expires_at,
        )
        await self.auth_repo.commit()
        return raw_token, expires_at

    async def revoke_mcp_tokens(self, user_id: uuid.UUID) -> int:
        count = await self.auth_repo.revoke_user_tokens(user_id, "mcp")
        await self.auth_repo.commit()
        return count

    async def create_agent_token(self, user_id: uuid.UUID) -> str:
        raw_token, token_hash = generate_token()
        await self.auth_repo.insert_token(
            token_hash=token_hash,
            user_id=user_id,
            kind="agent",
            expires_at=token_expiry("agent"),
        )
        await self.auth_repo.commit()
        return raw_token

    async def create_eval_token(self, req: EvalTokenRequest, client_ip: str) -> str:
        eval_limiter.check(f"eval:{client_ip}")

        diet = normalize_diet(req.diet)
        allergens = normalize_allergens(req.allergens)
        city, lat, lng = resolve_city(req.city)

        await self.auth_repo.trim_eval_users(get_settings().eval_user_cap)
        email = f"eval-{uuid.uuid4().hex}@eval.local"
        user_id = await self.auth_repo.create_user(
            email=email, password_hash=None, is_eval=True
        )
        await self.profile_repo.upsert_profile(
            user_id=user_id,
            diet=diet,
            allergens=allergens,
            city=city,
            address=f"{city} Centroid",
            lat=lat,
            lng=lng,
            default_budget=req.budget,
        )
        raw_token, token_hash = generate_token()
        await self.auth_repo.insert_token(
            token_hash=token_hash,
            user_id=user_id,
            kind="eval",
            expires_at=token_expiry("eval"),
        )
        await self.auth_repo.commit()
        return raw_token
