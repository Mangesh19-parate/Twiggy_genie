import json
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, get_settings, validate_production_settings
from app.core.db import normalize_asyncpg_url
from app.main import create_app


async def _allow_test_token(raw_token: str) -> uuid.UUID | None:
    if raw_token == "test-token":
        return uuid.UUID("00000000-0000-0000-0000-000000000001")
    return None


async def test_health_and_mcp_tools_list() -> None:
    app = create_app(token_resolver=_allow_test_token)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
            assert "X-Request-ID" in health.headers

            unauth = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == "UNAUTHENTICATED"

            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": "Bearer test-token",
            }
            init_resp = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0.1.0"},
                    },
                },
            )
            assert init_resp.status_code == 200

            list_resp = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert list_resp.status_code == 200
            body = list_resp.text
            if list_resp.headers.get("content-type", "").startswith("text/event-stream"):
                data_lines = [
                    line[6:] for line in body.splitlines() if line.startswith("data: ")
                ]
                payload = json.loads(data_lines[-1])
            else:
                payload = list_resp.json()
            tool_names = [t["name"] for t in payload["result"]["tools"]]
            assert "search_restaurants" in tool_names


def test_validate_production_settings_valid_and_invalid() -> None:
    valid = Settings(
        database_url="postgresql+asyncpg://user:pass@db.example.com:5432/prod",
        groq_api_key="live-test-token-value",
        mcp_url="https://api.example.com/mcp",
        allowed_hosts="api.example.com,127.0.0.1:10000",
        allowed_origins="https://web.example.com",
        cookie_secure=True,
        environment="production",
        demo_mode=False,
    )
    assert validate_production_settings(valid) == []

    invalid = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@localhost:5432/postgres",
        groq_api_key="your_groq_api_key_here",
        mcp_url="ftp://bad-host/wrong",
        allowed_hosts="*",
        allowed_origins="http://web.example.com",
        cookie_secure=False,
        environment="development",
        demo_mode=True,
    )
    errors = validate_production_settings(invalid)
    assert len(errors) == 8


def test_create_app_rejects_demo_mode_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DEMO_MODE", "true")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="DEMO_MODE cannot be enabled in production"):
            create_app(token_resolver=_allow_test_token)
    finally:
        get_settings.cache_clear()


def test_frontend_bundle_has_no_private_env_references() -> None:
    web_root = Path(__file__).resolve().parents[2] / "web"
    files = list((web_root / "src").rglob("*.ts")) + list((web_root / "src").rglob("*.tsx"))
    files.append(web_root / "next.config.ts")
    forbidden = ("GROQ_API_KEY", "DATABASE_URL", "NEXT_PUBLIC_")
    for path in files:
        content = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in content, f"Forbidden env token {token} found in {path}"


def test_normalize_asyncpg_url_and_effective_mcp_port(monkeypatch: pytest.MonkeyPatch) -> None:
    url, kwargs = normalize_asyncpg_url("postgres://u:p@db.example.com:6543/app?sslmode=require")
    assert url == "postgresql+asyncpg://u:p@db.example.com:6543/app"
    assert kwargs["ssl"] == "require"
    assert kwargs["statement_cache_size"] == 0

    monkeypatch.setenv("PORT", "10000")
    s = Settings(mcp_url="http://127.0.0.1:8000/mcp")
    assert s.effective_mcp_url() == "http://127.0.0.1:10000/mcp"


async def test_allowed_hosts_auto_includes_port_internal_mcp_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("ALLOWED_HOSTS", "api.example.com")
    monkeypatch.setenv("MCP_URL", "http://127.0.0.1:10000/mcp")
    get_settings.cache_clear()
    try:
        app = create_app(token_resolver=_allow_test_token)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://127.0.0.1:10000",
            ) as client:
                r = await client.post(
                    "/mcp",
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                        "Authorization": "Bearer test-token",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                )
                assert r.status_code == 200
    finally:
        get_settings.cache_clear()
