import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text

from app.agent.router import router as agent_router
from app.core.config import get_settings, validate_production_settings
from app.core.db import get_sessionmaker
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

EXPECTED_MIGRATION_REVISION = "0003_confirmation_state"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    async with mcp.session_manager.run():
        yield


def create_app(token_resolver: TokenResolver | None = None) -> FastAPI:
    settings = get_settings()
    if settings.environment.lower() == "production":
        prod_errors = validate_production_settings(settings)
        if prod_errors:
            raise RuntimeError(
                "Invalid production configuration: " + "; ".join(prod_errors)
            )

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

    @app.get("/ready")
    async def ready() -> JSONResponse:
        cfg = get_settings()
        checks: dict[str, str] = {}

        if cfg.environment.lower() == "production":
            prod_errs = validate_production_settings(cfg)
            checks["config"] = "ok" if not prod_errs else "invalid"
        else:
            checks["config"] = "ok"

        if cfg.demo_mode:
            checks["llm"] = "demo"
            demo_store = getattr(app.state, "demo_store", None)
            has_data = (
                demo_store is not None
                and len(getattr(demo_store, "restaurants", {})) > 0
                and len(getattr(demo_store, "dishes", {})) > 0
            )
            checks["database"] = "demo"
            checks["migrations"] = "demo"
            checks["catalog"] = "ok" if has_data else "empty"
            all_ok = checks["config"] == "ok" and has_data
            return JSONResponse(
                status_code=200 if all_ok else 503,
                content={"status": "ready" if all_ok else "not_ready", "checks": checks},
            )

        checks["llm"] = "configured" if cfg.has_live_groq_key() else "unconfigured"
        try:
            async def _probe_db() -> tuple[str | None, int, int]:
                async with get_sessionmaker()() as session:
                    await session.execute(text("select 1"))
                    mig = (
                        await session.execute(
                            text("select version_num from app.alembic_version limit 1")
                        )
                    ).scalar_one_or_none()
                    counts = (
                        await session.execute(
                            text(
                                "select (select count(*) from app.restaurants), "
                                "(select count(*) from app.dishes)"
                            )
                        )
                    ).one()
                    return (str(mig) if mig is not None else None, int(counts[0]), int(counts[1]))

            mig_ver, rest_count, dish_count = await asyncio.wait_for(_probe_db(), timeout=3.0)
            checks["database"] = "ok"
            checks["migrations"] = (
                "ok" if mig_ver == EXPECTED_MIGRATION_REVISION else "mismatch"
            )
            checks["catalog"] = "ok" if (rest_count > 0 and dish_count > 0) else "empty"
        except Exception:
            checks["database"] = "unavailable"
            checks["migrations"] = "unknown"
            checks["catalog"] = "unknown"

        all_ok = (
            checks["config"] == "ok"
            and checks["database"] == "ok"
            and checks["migrations"] == "ok"
            and checks["catalog"] == "ok"
            and (cfg.environment.lower() != "production" or checks["llm"] == "configured")
        )
        return JSONResponse(
            status_code=200 if all_ok else 503,
            content={"status": "ready" if all_ok else "not_ready", "checks": checks},
        )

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
