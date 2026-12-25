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


def test_production_startup_rejects_invalid_config_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_db_pw = "super_secret_pw_999"
    secret_groq = "test_secret_groq_value_12345"
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv(
        "DATABASE_URL",
        f"postgresql+asyncpg://u:{secret_db_pw}@db.example.com:5432/prod?sslmode=disable",
    )
    monkeypatch.setenv("GROQ_API_KEY", secret_groq)
    monkeypatch.setenv("ALLOWED_HOSTS", "*")
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://bad.example")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="Invalid production configuration") as exc_info:
            create_app(token_resolver=_allow_test_token)
        msg = str(exc_info.value)
        assert secret_db_pw not in msg
        assert secret_groq not in msg
        assert "COOKIE_SECURE" in msg
        assert "DATABASE_URL" in msg
        assert "ALLOWED_HOSTS" in msg
        assert "ALLOWED_ORIGINS" in msg
    finally:
        get_settings.cache_clear()


def test_normalize_asyncpg_url_preserves_verify_full_and_verify_ca() -> None:
    import ssl

    url_full, kw_full = normalize_asyncpg_url(
        "postgresql://u:p@db.example.com:5432/app?sslmode=verify-full"
    )
    assert url_full == "postgresql+asyncpg://u:p@db.example.com:5432/app"
    ctx_full = kw_full["ssl"]
    assert isinstance(ctx_full, ssl.SSLContext)
    assert ctx_full.verify_mode == ssl.CERT_REQUIRED
    assert ctx_full.check_hostname is True

    _, kw_ca = normalize_asyncpg_url(
        "postgresql://u:p@db.example.com:5432/app?sslmode=verify-ca"
    )
    ctx_ca = kw_ca["ssl"]
    assert isinstance(ctx_ca, ssl.SSLContext)
    assert ctx_ca.verify_mode == ssl.CERT_REQUIRED
    assert ctx_ca.check_hostname is False


async def test_ready_endpoint_dependencies_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main_mod

    state = {"mode": "down"}

    class _ScalarRes:
        def __init__(self, val) -> None:
            self._val = val

        def scalar_one_or_none(self):
            return self._val

        def one(self):
            return self._val

    class _FakeSession:
        async def __aenter__(self):
            if state["mode"] == "down":
                raise OSError("database unavailable")
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, stmt):
            sql = str(stmt).lower()
            if "alembic_version" in sql:
                rev = (
                    "0002_old"
                    if state["mode"] == "bad_mig"
                    else main_mod.EXPECTED_MIGRATION_REVISION
                )
                return _ScalarRes(rev)
            if "app.restaurants" in sql:
                return _ScalarRes((0, 0) if state["mode"] == "empty" else (120, 3000))
            return _ScalarRes(1)

    monkeypatch.setattr(main_mod, "get_sessionmaker", lambda: (lambda: _FakeSession()))
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("GROQ_API_KEY", "live-test-token-value")
    get_settings.cache_clear()
    try:
        app = create_app(token_resolver=_allow_test_token)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                # Liveness stays 200 even while DB is down
                assert (await client.get("/health")).status_code == 200

                r_down = await client.get("/ready")
                assert r_down.status_code == 503
                assert r_down.json()["checks"]["database"] == "unavailable"

                state["mode"] = "bad_mig"
                r_mig = await client.get("/ready")
                assert r_mig.status_code == 503
                assert r_mig.json()["checks"]["migrations"] == "mismatch"

                state["mode"] = "empty"
                r_empty = await client.get("/ready")
                assert r_empty.status_code == 503
                assert r_empty.json()["checks"]["catalog"] == "empty"

                # Recovers after DB comes back migrated & seeded
                state["mode"] = "ok"
                r_ok = await client.get("/ready")
                assert r_ok.status_code == 200
                assert r_ok.json() == {
                    "status": "ready",
                    "checks": {
                        "config": "ok",
                        "llm": "configured",
                        "database": "ok",
                        "migrations": "ok",
                        "catalog": "ok",
                    },
                }

        # Valid production app returns 503 on /ready if GROQ_API_KEY becomes unconfigured
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setenv("DEMO_MODE", "false")
        monkeypatch.setenv("COOKIE_SECURE", "true")
        monkeypatch.setenv(
            "DATABASE_URL", "postgresql+asyncpg://u:p@db.example.com:5432/prod?sslmode=verify-full"
        )
        monkeypatch.setenv("GROQ_API_KEY", "live-test-token-value")
        monkeypatch.setenv("MCP_URL", "https://api.example.com/mcp")
        monkeypatch.setenv("ALLOWED_HOSTS", "api.example.com")
        monkeypatch.setenv("ALLOWED_ORIGINS", "https://web.example.com")
        get_settings.cache_clear()
        prod_app = create_app(token_resolver=_allow_test_token)
        async with prod_app.router.lifespan_context(prod_app):
            async with AsyncClient(
                transport=ASGITransport(app=prod_app), base_url="http://api.example.com"
            ) as pclient:
                assert (await pclient.get("/ready")).status_code == 200
                monkeypatch.setenv("GROQ_API_KEY", "")
                get_settings.cache_clear()
                r_nolm = await pclient.get("/ready")
                assert r_nolm.status_code == 503
                assert r_nolm.json()["checks"]["llm"] == "unconfigured"
    finally:
        get_settings.cache_clear()


def test_proxy_client_ip_and_tournament_eval_burst() -> None:
    from types import SimpleNamespace

    from app.core.security import eval_limiter
    from app.modules.auth.router import _client_ip

    # Public peer cannot spoof X-Forwarded-For
    req_spoof = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.5"),
        headers={"x-forwarded-for": "203.0.113.99"},
    )
    assert _client_ip(req_spoof) == "198.51.100.5"

    # Trusted proxy uses rightmost untrusted hop
    req_proxy = SimpleNamespace(
        client=SimpleNamespace(host="10.0.1.5"),
        headers={"x-forwarded-for": "1.1.1.1, 203.0.113.42, 100.64.0.9"},
    )
    assert _client_ip(req_proxy) == "203.0.113.42"

    # Tournament eval burst (60 tokens from one runner IP) is allowed
    eval_limiter.reset()
    for _ in range(60):
        eval_limiter.check("eval:203.0.113.42")
    eval_limiter.reset()


def test_package_release_exclusions_and_secret_scan() -> None:
    from scripts import package_release

    for forbidden in (
        Path(".env"),
        Path("apps/api/.env"),
        Path(".git/config"),
        Path("apps/web/node_modules/pkg/index.js"),
        Path("apps/api/.venv/lib/site.py"),
        Path("apps/api/__pycache__/x.pyc"),
        Path("scratch.tmp"),
        Path("private.key"),
        Path("cert.pem"),
        Path("Thumbs.db"),
    ):
        assert package_release.is_excluded(forbidden) is True
    assert package_release.is_excluded(Path("apps/api/.env.example")) is False
