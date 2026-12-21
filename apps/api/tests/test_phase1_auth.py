import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.security import current_user_id_var, eval_limiter, hash_token, login_limiter
from app.main import create_app
from app.mcp.auth import BearerAuth
from app.modules.auth.deps import get_auth_service, get_profile_service
from app.modules.auth.service import AuthService
from app.modules.profile.service import ProfileService


class InMemoryStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, dict[str, Any]] = {}
        self.profiles: dict[uuid.UUID, dict[str, Any]] = {}
        self.tokens: dict[bytes, dict[str, Any]] = {}

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        norm = email.strip().lower()
        for u in self.users.values():
            if u["email"] == norm:
                return dict(u)
        return None

    async def get_user_by_id(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        u = self.users.get(user_id)
        return dict(u) if u else None

    async def create_user(
        self, email: str, password_hash: str | None, is_eval: bool = False
    ) -> uuid.UUID:
        uid = uuid.uuid4()
        self.users[uid] = {
            "id": uid,
            "email": email.strip().lower(),
            "password_hash": password_hash,
            "is_eval": is_eval,
            "created_at": datetime.now(UTC),
        }
        return uid

    async def insert_token(
        self, token_hash: bytes, user_id: uuid.UUID, kind: str, expires_at: datetime
    ) -> None:
        self.tokens[token_hash] = {
            "token_hash": token_hash,
            "user_id": user_id,
            "kind": kind,
            "expires_at": expires_at,
            "revoked_at": None,
        }

    async def lookup_token(
        self, token_hash: bytes, allowed_kinds: tuple[str, ...]
    ) -> uuid.UUID | None:
        tok = self.tokens.get(token_hash)
        if not tok:
            return None
        if tok["kind"] not in allowed_kinds:
            return None
        if tok["revoked_at"] is not None:
            return None
        if tok["expires_at"] <= datetime.now(UTC):
            return None
        return tok["user_id"]

    async def revoke_token(self, token_hash: bytes) -> None:
        if token_hash in self.tokens and self.tokens[token_hash]["revoked_at"] is None:
            self.tokens[token_hash]["revoked_at"] = datetime.now(UTC)

    async def revoke_user_tokens(self, user_id: uuid.UUID, kind: str) -> int:
        count = 0
        for tok in self.tokens.values():
            if tok["user_id"] == user_id and tok["kind"] == kind and tok["revoked_at"] is None:
                tok["revoked_at"] = datetime.now(UTC)
                count += 1
        return count

    async def trim_eval_users(self, cap: int) -> None:
        evals = sorted(
            (u for u in self.users.values() if u["is_eval"]),
            key=lambda u: u["created_at"],
            reverse=True,
        )
        for old in evals[max(0, cap - 1) :]:
            self.users.pop(old["id"], None)
            self.profiles.pop(old["id"], None)

    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        p = self.profiles.get(user_id)
        return dict(p) if p else None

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
    ) -> dict[str, Any]:
        row = {
            "user_id": user_id,
            "diet": diet,
            "allergens": list(allergens),
            "city": city,
            "address": address,
            "lat": lat,
            "lng": lng,
            "default_budget": default_budget,
        }
        self.profiles[user_id] = row
        return dict(row)

    async def commit(self) -> None:
        return None


@pytest.fixture
def test_app():
    login_limiter.reset()
    eval_limiter.reset()
    store = InMemoryStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    app = create_app(token_resolver=resolve)
    app.dependency_overrides[get_auth_service] = lambda: AuthService(store, store)
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(store)
    return app, store


async def test_signup_login_logout_csrf_and_profile_isolation(test_app) -> None:
    app, store = test_app
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client_a, AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client_b:
            # Short password fails
            bad_pw = await client_a.post(
                "/api/auth/signup",
                json={"email": "a@example.com", "password": "short"},
            )
            assert bad_pw.status_code == 422

            # Signup A and B
            r_a = await client_a.post(
                "/api/auth/signup",
                json={
                    "email": "a@example.com",
                    "password": "supersecretpassword",
                    "diet": "veg",
                    "allergens": ["nuts"],
                    "city": "Bengaluru",
                    "default_budget": 500,
                },
            )
            assert r_a.status_code == 201
            assert "httponly" in r_a.headers["set-cookie"].lower()

            r_b = await client_b.post(
                "/api/auth/signup",
                json={
                    "email": "b@example.com",
                    "password": "anotherlongpassword",
                    "diet": "nonveg",
                    "city": "Mumbai",
                },
            )
            assert r_b.status_code == 201

            # Two-user profile isolation
            prof_a = await client_a.get("/api/profile")
            prof_b = await client_b.get("/api/profile")
            assert prof_a.json()["city"] == "Bengaluru"
            assert prof_a.json()["allergens"] == ["peanut", "tree_nut"]
            assert prof_b.json()["city"] == "Mumbai"
            assert prof_b.json()["allergens"] == []

            # Untrusted Origin blocked on cookie state change
            csrf = await client_a.put(
                "/api/profile",
                headers={"Origin": "https://evil.example"},
                json={"diet": "jain"},
            )
            assert csrf.status_code == 403

            # Valid update on A leaves B unchanged
            upd_a = await client_a.put(
                "/api/profile",
                headers={"Origin": "http://localhost:3000"},
                json={"diet": "jain", "city": "Pune"},
            )
            assert upd_a.status_code == 200
            assert upd_a.json()["diet"] == "jain"
            assert upd_a.json()["city"] == "Pune"
            assert (await client_b.get("/api/profile")).json()["diet"] == "nonveg"

            # Logout revokes session
            await client_a.post("/api/auth/logout")
            assert (await client_a.get("/api/profile")).status_code == 401

            # Login failure uses generic message; success works
            bad_login = await client_a.post(
                "/api/auth/login",
                json={"email": "a@example.com", "password": "wrongpassword"},
            )
            assert bad_login.status_code == 401
            assert bad_login.json()["error"]["message"] == "Invalid email or password."

            ok_login = await client_a.post(
                "/api/auth/login",
                json={"email": "a@example.com", "password": "supersecretpassword"},
            )
            assert ok_login.status_code == 200
            assert (await client_a.get("/api/profile")).status_code == 200


async def test_eval_token_and_mcp_tokens(test_app) -> None:
    app, store = test_app
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # Unknown allergen rejected
            bad = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "allergens": ["kryptonite"], "city": "Bengaluru"},
            )
            assert bad.status_code == 422

            ev = await client.post(
                "/api/eval/token",
                json={
                    "diet": "veg",
                    "allergens": ["nuts"],
                    "city": "Bengaluru",
                    "budget": 500,
                },
            )
            assert ev.status_code == 200
            eval_tok = ev.json()["token"]
            assert eval_tok.startswith("tw_")

            # Eval token works on /mcp
            mcp_resp = await client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {eval_tok}",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert mcp_resp.status_code == 200

            # Signup + mint + revoke MCP token
            await client.post(
                "/api/auth/signup",
                json={"email": "mcp@example.com", "password": "longpassword123"},
            )
            tok_resp = await client.post("/api/tokens")
            assert tok_resp.status_code == 201
            mcp_tok = tok_resp.json()["token"]
            assert await store.lookup_token(hash_token(mcp_tok), ("mcp",)) is not None

            rev = await client.delete("/api/tokens")
            assert rev.status_code == 200
            assert rev.json()["revoked"] == 1
            assert await store.lookup_token(hash_token(mcp_tok), ("mcp",)) is None


async def test_bearer_auth_concurrent_user_isolation() -> None:
    uid_a = uuid.uuid4()
    uid_b = uuid.uuid4()
    seen: list[tuple[str, uuid.UUID | None]] = []

    async def echo_app(scope, receive, send) -> None:
        await asyncio.sleep(0.01)
        seen.append((scope["path"], current_user_id_var.get()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def resolve(raw: str) -> uuid.UUID | None:
        return {"tok-a": uid_a, "tok-b": uid_b}.get(raw)

    wrapped = BearerAuth(echo_app, resolver=resolve)
    async with AsyncClient(
        transport=ASGITransport(app=wrapped),
        base_url="http://testserver",
    ) as client:
        r_a, r_b = await asyncio.gather(
            client.get("/a", headers={"Authorization": "Bearer tok-a"}),
            client.get("/b", headers={"Authorization": "Bearer tok-b"}),
        )
        assert r_a.status_code == 200
        assert r_b.status_code == 200
        assert dict(seen) == {"/a": uid_a, "/b": uid_b}
        assert current_user_id_var.get() is None
