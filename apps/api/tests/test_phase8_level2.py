import uuid
from types import SimpleNamespace

import pytest
from groq import RateLimitError
from httpx import ASGITransport, AsyncClient, Request, Response

from app.agent.llm import GroqLLMClient, LLMResponse, LLMToolCall
from app.agent.loop import GenieAgent, MCPHttpCaller
from app.agent.memory import ChatRepo
from app.agent.router import get_chat_repo
from app.core.errors import AppError
from app.core.security import hash_token
from app.main import create_app
from app.mcp.tools.commerce import MCPServices, mcp_service_factory_var
from app.modules.auth.deps import (
    get_auth_service,
    get_cart_service,
    get_catalog_service,
    get_genie_agent,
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

    # Find an open veg dish containing dairy in Bengaluru
    dairy_dish = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and "dairy" in d["allergens"]
        and store.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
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


async def test_g1_incremental_streaming_and_tool_duration() -> None:
    client = GroqLLMClient(api_key="test-key")

    async def _fake_stream():
        for chunk in [
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="Here ", tool_calls=None))],
                usage=None,
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="you go!", tool_calls=None)
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=12, completion_tokens=6),
            ),
        ]:
            yield chunk

    class StreamingCompletions:
        async def create(self, **kwargs):
            assert kwargs["stream"] is True
            return _fake_stream()

    client._client = SimpleNamespace(  # type: ignore[assignment]
        chat=SimpleNamespace(completions=StreamingCompletions())
    )
    chunks = [ev async for ev in client.stream_complete([{"role": "user", "content": "hi"}], [])]
    deltas = [c["delta"] for c in chunks if c["type"] == "text_delta"]
    assert deltas == ["Here ", "you go!"]
    final_resp = [c["response"] for c in chunks if c["type"] == "complete"][0]
    assert final_resp.content == "Here you go!"
    assert final_resp.input_tokens == 12
    assert final_resp.output_tokens == 6

    # Also verify GenieAgent.stream_turn forwards incremental deltas and records duration_ms
    store = InMemoryAgentStore()

    class _StreamingAgentLLM:
        def __init__(self) -> None:
            self.round = 0

        async def complete(self, *_a, **_kw) -> LLMResponse:
            raise AssertionError("stream_complete should be preferred")

        async def stream_complete(self, *_a, **_kw):
            self.round += 1
            if self.round == 1:
                yield {
                    "type": "complete",
                    "response": LLMResponse(
                        content="",
                        tool_calls=[LLMToolCall("t1", "view_cart", {})],
                        model="stream-mock",
                    ),
                }
            else:
                yield {"type": "text_delta", "delta": "Cart "}
                yield {"type": "text_delta", "delta": "is empty."}
                yield {
                    "type": "complete",
                    "response": LLMResponse(content="Cart is empty.", model="stream-mock"),
                }

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory():
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    tok = mcp_service_factory_var.set(fake_factory)
    app = create_app(token_resolver=resolve)
    app.dependency_overrides[get_auth_service] = lambda: AuthService(store, store)
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(store)
    app.dependency_overrides[get_catalog_service] = lambda: CatalogService(store, store, store)
    app.dependency_overrides[get_cart_service] = lambda: CartService(store, store, store)
    app.dependency_overrides[get_order_service] = lambda: OrderService(store, store, store, store)
    app.dependency_overrides[get_chat_repo] = lambda: store
    app.dependency_overrides[get_genie_agent] = lambda: GenieAgent(
        chat_repo=store,
        auth_service=AuthService(store, store),
        llm=_StreamingAgentLLM(),
        mcp_caller=MCPHttpCaller(
            mcp_url="http://testserver/mcp",
            client_factory=lambda: AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ),
        ),
        order_repo=store,
        profile_repo=store,
        cart_repo=store,
        catalog_repo=store,
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await c.post(
                    "/api/auth/signup",
                    json={"email": "stream@l2.test", "password": "longpassword123"},
                )
                r = await c.post("/api/chat", json={"message": "check my cart"})
                assert r.status_code == 200
                text_deltas = [
                    line for line in r.text.splitlines() if '"event": "text_delta"' in line
                ]
                assert len(text_deltas) == 2
                assert "duration_ms" in store.traces[-1]["tool_calls"][0]
                assert '"duration_ms":' in r.text
    finally:
        mcp_service_factory_var.reset(tok)


async def test_g2_usual_summary_skips_cancelled_checks_city_and_budget() -> None:
    store = InMemoryAgentStore()
    uid = await store.create_user("g2@l2.test", "hash")
    await store.upsert_profile(uid, "veg", [], "Bengaluru", None, 12.97, 77.59, None)

    safe_dish = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and not d["allergens"]
        and store.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    cart_svc = CartService(store, store, store)
    orders_svc = OrderService(store, store, store, store)

    # Order 1: valid completed non-cancelled order
    await cart_svc.add_to_cart(uid, safe_dish["id"], 1)
    p1 = await orders_svc.preview_order(uid)
    o1 = await orders_svc.place_order(uid, p1.confirmation_id)

    # Order 2 (more recent): cancelled order with a second dish -> must be skipped!
    other_dish = next(
        d
        for d in DISHES
        if d["id"] != safe_dish["id"]
        and d["veg_type"] == "veg"
        and not d["allergens"]
        and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    await cart_svc.add_to_cart(uid, other_dish["id"], 1)
    p2 = await orders_svc.preview_order(uid)
    o2 = await orders_svc.place_order(uid, p2.confirmation_id)
    await orders_svc.cancel_order(uid, o2.order_id)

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

    profile = await store.get_profile(uid) or {}
    # Must fall back to Order 1 (non-cancelled), not cancelled Order 2
    usual = await agent._usual_summary(uid, profile, set())
    assert usual is not None and safe_dish["id"] in usual and other_dish["id"] not in usual

    # Budget lower than Order 1 price -> blocked
    usual_over = await agent._usual_summary(
        uid, profile, set(), request_max_total=int(safe_dish["price"]) - 1
    )
    assert usual_over is None

    # User changes city -> blocked by location check
    await store.upsert_profile(uid, "veg", [], "Mumbai", None, 19.07, 72.87, None)
    usual_city = await agent._usual_summary(uid, await store.get_profile(uid) or {}, set())
    assert usual_city is None
    assert o1.order_id != o2.order_id
