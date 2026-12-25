import ssl
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings


def normalize_asyncpg_url(raw_url: str) -> tuple[str, dict[str, Any]]:
    """Normalize Render/Neon/Supabase PostgreSQL URLs for asyncpg while preserving TLS."""
    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    connect_args: dict[str, Any] = {}
    parsed = urlparse(url)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    kept: list[tuple[str, str]] = []
    sslmode: str | None = None
    sslrootcert: str | None = None
    for k, v in params:
        low = k.lower()
        if low == "sslmode":
            sslmode = v.strip().lower()
            continue
        if low == "sslrootcert":
            sslrootcert = v.strip() or None
            continue
        kept.append((k, v))

    if sslmode == "verify-full":
        ctx = (
            ssl.create_default_context(cafile=sslrootcert)
            if sslrootcert
            else ssl.create_default_context()
        )
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        connect_args["ssl"] = ctx
    elif sslmode == "verify-ca":
        ctx = (
            ssl.create_default_context(cafile=sslrootcert)
            if sslrootcert
            else ssl.create_default_context()
        )
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        connect_args["ssl"] = ctx
    elif sslmode == "require":
        connect_args["ssl"] = "require"
    elif sslmode == "disable":
        connect_args["ssl"] = False
    elif sslmode in {"prefer", "allow"}:
        connect_args["ssl"] = sslmode

    if len(kept) != len(params):
        url = urlunparse(parsed._replace(query=urlencode(kept)))

    if ":6543/" in url:
        # Supabase transaction pooler does not support asyncpg prepared statements.
        connect_args["statement_cache_size"] = 0
    return url, connect_args


@lru_cache
def get_engine() -> AsyncEngine:
    url, connect_args = normalize_asyncpg_url(get_settings().database_url)
    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=300,
        connect_args=connect_args,
    )


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session
