import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings

from app.agent.router import router as agent_router
from app.core.config import get_settings
from app.core.demo import configure_demo_app, demo_resolve_token
from app.core.errors import AppError
from app.core.logging import new_request_id
from app.mcp.auth import BearerAuth, TokenResolver
from app.mcp.server import mcp
from app.modules.auth.router import router as auth_router
from app.modules.cart.router import router as cart_router
from app.modules.catalog.router import router as catalog_router
from app.modules.orders.router import router as orders_router
from app.modules.profile.router import router as profile_router


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    async with mcp.session_manager.run():
        yield


def create_app(token_resolver: TokenResolver | None = None) -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Twiggy Genie API", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.origins_list(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def attach_request_id(request: Request, call_next):
        rid = new_request_id()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(auth_router)
    app.include_router(profile_router)
    app.include_router(catalog_router)
    app.include_router(cart_router)
    app.include_router(orders_router)
    app.include_router(agent_router)

    if settings.demo_mode:
        if settings.environment.lower() == "production" or (
            token_resolver is None
            and settings.database_url
            != "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres"
        ):
            raise RuntimeError("DEMO_MODE cannot be enabled in production.")
        if token_resolver is None:
            demo_store = configure_demo_app(app)

            async def _demo_resolver(raw: str):
                return await demo_resolve_token(demo_store, raw)

            token_resolver = _demo_resolver

    internal_hosts: list[str] = []
    mcp_netloc = urlparse(settings.effective_mcp_url()).netloc
    if mcp_netloc:
        internal_hosts.append(mcp_netloc)
    env_port = (os.environ.get("PORT") or "").strip()
    if env_port.isdigit():
        internal_hosts.extend([f"127.0.0.1:{env_port}", f"localhost:{env_port}"])
    allowed_hosts = list(
        dict.fromkeys(settings.hosts_list() + internal_hosts + ["testserver"])
    )
    mcp_app = mcp.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            validate_origin=False,
        ),
    )
    app.mount("/", BearerAuth(mcp_app, resolver=token_resolver))
    return app


app = create_app()
