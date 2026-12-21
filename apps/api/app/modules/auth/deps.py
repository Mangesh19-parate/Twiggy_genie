import uuid

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.llm import GroqLLMClient
from app.agent.loop import GenieAgent, MCPHttpCaller
from app.agent.memory import ChatRepo
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.core.security import SESSION_COOKIE_NAME
from app.modules.auth.repo import AuthRepo
from app.modules.auth.service import AuthService
from app.modules.cart.repo import CartRepo
from app.modules.cart.service import CartService
from app.modules.catalog.repo import CatalogRepo
from app.modules.catalog.service import CatalogService
from app.modules.orders.repo import OrderRepo
from app.modules.orders.service import OrderService
from app.modules.profile.repo import ProfileRepo
from app.modules.profile.service import ProfileService


def get_auth_service(db: AsyncSession = Depends(get_db)) -> AuthService:
    return AuthService(AuthRepo(db), ProfileRepo(db))


def get_profile_service(db: AsyncSession = Depends(get_db)) -> ProfileService:
    return ProfileService(ProfileRepo(db))


def get_catalog_service(db: AsyncSession = Depends(get_db)) -> CatalogService:
    return CatalogService(CatalogRepo(db), ProfileRepo(db), CartRepo(db))


def get_cart_service(db: AsyncSession = Depends(get_db)) -> CartService:
    return CartService(CartRepo(db), CatalogRepo(db), ProfileRepo(db))


def get_order_service(db: AsyncSession = Depends(get_db)) -> OrderService:
    return OrderService(OrderRepo(db), CartRepo(db), CatalogRepo(db), ProfileRepo(db))


def get_genie_agent(db: AsyncSession = Depends(get_db)) -> GenieAgent:
    return GenieAgent(
        chat_repo=ChatRepo(db),
        auth_service=AuthService(AuthRepo(db), ProfileRepo(db)),
        llm=GroqLLMClient(),
        mcp_caller=MCPHttpCaller(),
        order_repo=OrderRepo(db),
        profile_repo=ProfileRepo(db),
        cart_repo=CartRepo(db),
        catalog_repo=CatalogRepo(db),
    )


async def require_session_user(
    request: Request,
    auth: AuthService = Depends(get_auth_service),
) -> uuid.UUID:
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and origin not in get_settings().origins_list():
            raise AppError("UNAUTHENTICATED", "Untrusted origin.", status_code=403)
        content_len = request.headers.get("content-length")
        if content_len and int(content_len) > 0:
            ct = request.headers.get("content-type", "")
            if not ct.lower().startswith("application/json"):
                raise AppError(
                    "VALIDATION_ERROR",
                    "JSON content-type required.",
                    status_code=422,
                )

    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        raise AppError("UNAUTHENTICATED", "Authentication required.", status_code=401)
    user_id = await auth.resolve_token(raw_token, ("session",))
    if user_id is None:
        raise AppError("UNAUTHENTICATED", "Invalid or expired session.", status_code=401)
    return user_id
