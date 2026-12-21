import uuid
from types import SimpleNamespace

import pytest
from groq import RateLimitError
from httpx import ASGITransport, AsyncClient, Request, Response

from app.agent.llm import GroqLLMClient
from app.agent.loop import GenieAgent, MCPHttpCaller
from app.agent.memory import ChatRepo
from app.agent.router import get_chat_repo
from app.core.errors import AppError
from app.core.security import hash_token
from app.main import create_app
from app.modules.auth.deps import (
    get_auth_service,
    get_cart_service,
    get_catalog_service,
    get_order_service,
    get_profile_service,
)
from app.modules.auth.service import AuthService
from app.modules.cart.service import CartService
from app.modules.catalog.service import CatalogService
from app.modules.orders.service import OrderService
from app.modules.profile.service import ProfileService
from tests.test_phase2_guardrails import DISHES
from tests.test_phase5_agent import InMemoryAgentStore, ScriptedLLM


def _rate_limit_error(retry_after: str = "6") -> RateLimitError:
    req = Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = Response(429, headers={"retry-after": retry_after}, request=req)
    return RateLimitError("rate limited", response=resp, body=None)


async def test_groq_client_rate_limit_fallback_and_429() -> None:
    client = GroqLLMClient(api_key="test-key")
    seen_models: list[str] = []

    class FakeCompletions:
        def __init__(self, fail_all: bool = False) -> None:
            self.fail_all = fail_all

        async def create(self, **kwargs):
            seen_models.append(kwargs["model"])
            if self.fail_all or kwargs["model"] == client.primary_model:
                raise _rate_limit_error("6")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="fallback ok", tool_calls=[])
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            )

    client._client = SimpleNamespace(  # type: ignore[assignment]
        chat=SimpleNamespace(completions=FakeCompletions(fail_all=False))
    )
    res = await client.complete([{"role": "user", "content": "hi"}], [])
    assert res.content == "fallback ok"
    assert res.model == client.fallback_model
    assert seen_models == [client.primary_model, client.fallback_model]

    client._client = SimpleNamespace(  # type: ignore[assignment]
        chat=SimpleNamespace(completions=FakeCompletions(fail_all=True))
    )
    with pytest.raises(AppError) as exc:
        await client.complete([{"role": "user", "content": "hi"}], [])
    assert exc.value.code == "RATE_LIMITED"
    assert exc.value.status_code == 429


async def test_usual_order_rechecked_by_guardrails_and_trace_isolation() -> None:
    store = InMemoryAgentStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    app = create_app(token_resolver=resolve)
    app.dependency_overrides[get_auth_service] = lambda: AuthService(store, store)
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(store)
    app.dependency_overrides[get_catalog_service] = lambda: CatalogService(store, store, store)
    app.dependency_overrides[get_cart_service] = lambda: CartService(store, store, store)
    app.dependency_overrides[get_order_service] = lambda: OrderService(store, store, store, store)
    app.dependency_overrides[get_chat_repo] = lambda: store

    # Find an open veg dish containing dairy
    dairy_dish = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and "dairy" in d["allergens"]
        and store.restaurants[d["restaurant_id"]]["is_open"]
    )

    uid_a = await store.create_user("a@l2.test", "hash")
    await store.upsert_profile(uid_a, "veg", [], "Bengaluru", None, 12.97, 77.59, None)
    await CartService(store, store, store).add_to_cart(uid_a, dairy_dish["id"], 1)
    orders_svc = OrderService(store, store, store, store)
    prev = await orders_svc.preview_order(uid_a)
    await orders_svc.place_order(uid_a, prev.confirmation_id)

    agent = GenieAgent(
        chat_repo=store,
        auth_service=AuthService(store, store),
        llm=ScriptedLLM([]),
        mcp_caller=MCPHttpCaller(mcp_url="http://testserver/mcp"),
        order_repo=store,
        profile_repo=store,
        cart_repo=store,
        catalog_repo=store,
    )

    # Safe before dairy allergy
    usual_ok = await agent._usual_summary(uid_a, await store.get_profile(uid_a) or {}, set())
    assert usual_ok is not None and dairy_dish["name"] in usual_ok

    # User adds dairy allergy -> past order must NOT be offered as usual
    await store.upsert_profile(uid_a, "veg", ["dairy"], "Bengaluru", None, 12.97, 77.59, None)
    usual_blocked = await agent._usual_summary(
        uid_a, await store.get_profile(uid_a) or {}, {"dairy"}
    )
    assert usual_blocked is None

    # Trace viewer two-user isolation
    sess = await store.get_or_create_session(uid_a, None)
    await store.insert_trace(sess["id"], "req-only-a", "mock", 10, 5, 20, [], "replied")

    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client_b:
            await client_b.post(
                "/api/auth/signup",
                json={"email": "b@l2.test", "password": "longpassword123"},
            )
            tr_b = await client_b.get("/api/traces/req-only-a")
            assert tr_b.status_code == 404
            assert tr_b.json()["error"]["code"] == "NOT_FOUND"

    # Keep ChatRepo import covered
    assert ChatRepo is not None
