import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
from groq import APITimeoutError, RateLimitError
from httpx import ASGITransport, AsyncClient

import app.agent.loop as loop_mod
from app.agent.llm import GroqLLMClient, LLMResponse, LLMToolCall
from app.core.errors import AppError
from app.mcp.tools.commerce import mcp_service_factory_var
from tests.test_phase2_guardrails import DISHES, RESTAURANTS
from tests.test_phase5_agent import InMemoryAgentStore, ScriptedLLM, _setup_agent_app

_OPEN_REST_IDS = {r["id"] for r in RESTAURANTS if r["is_open"]}
_BY_REST: dict[str, list[dict[str, Any]]] = {}
for _d in DISHES:
    if _d["restaurant_id"] in _OPEN_REST_IDS and _d["veg_type"] == "veg" and not _d["allergens"]:
        _BY_REST.setdefault(_d["restaurant_id"], []).append(_d)

_PAIR_REST = next(rid for rid, ds in _BY_REST.items() if len(ds) >= 3)
_PAIR_DISHES = sorted(_BY_REST[_PAIR_REST], key=lambda x: x["price"])
D_CHEAP, D_MID, D_EXP = _PAIR_DISHES[0], _PAIR_DISHES[1], _PAIR_DISHES[-1]
D_SPICY = max(_BY_REST[_PAIR_REST], key=lambda x: x["spice_level"])
D_MILD = next(
    d
    for d in _BY_REST[_PAIR_REST]
    if d["id"] != D_SPICY["id"] and d["spice_level"] <= D_SPICY["spice_level"]
)


def _parse_done(sse_text: str) -> dict[str, Any]:
    lines = [ln for ln in sse_text.splitlines() if ln.startswith("data: ")]
    for ln in reversed(lines):
        payload = json.loads(ln[6:])
        if payload.get("event") == "done":
            return payload["data"]
    return json.loads(lines[-1][6:])["data"]


async def _signup(client: AsyncClient, email: str) -> None:
    resp = await client.post(
        "/api/auth/signup",
        json={
            "email": email,
            "password": "longpassword123",
            "diet": "veg",
            "allergens": [],
            "city": RESTAURANTS[0]["city"],
        },
    )
    assert resp.status_code in {200, 201}


async def test_multiturn_01_make_it_two() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_MID["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(
                content="", tool_calls=[LLMToolCall("2", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Added 1x.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("3", "update_cart_item", {"dish_id": D_MID["id"], "quantity": 2})
                ],
                model="mock",
            ),
            LLMResponse(
                content="", tool_calls=[LLMToolCall("4", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Updated to 2x.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt01@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"Add {D_MID['id']}"})
                sid = _parse_done(r1.text)["session_id"]
                await c.post("/api/chat", json={"session_id": sid, "message": "make it two"})
                assert (
                    f"[#1] 1x {D_MID['name']} (dish_id={D_MID['id']}"
                    in llm.calls[3][0][1]["content"]
                )
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None and store.cart_items[cart["id"]][D_MID["id"]] == 2
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_02_remove_second_one() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1}),
                    LLMToolCall("2", "add_to_cart", {"dish_id": D_MID["id"], "quantity": 1}),
                ],
                model="mock",
            ),
            LLMResponse(content="Added both.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("3", "update_cart_item", {"dish_id": D_MID["id"], "quantity": 0})
                ],
                model="mock",
            ),
            LLMResponse(content="Removed second item.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt02@test.dev")
                r1 = await c.post("/api/chat", json={"message": "Add both"})
                sid = _parse_done(r1.text)["session_id"]
                r2 = await c.post(
                    "/api/chat", json={"session_id": sid, "message": "remove the second one"}
                )
                assert "event: preview" in r2.text
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None
                assert set(store.cart_items[cart["id"]]) == {D_CHEAP["id"]}
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_03_swap_validated_before_remove() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_SPICY["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Added spicy dish.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("2", "add_to_cart", {"dish_id": D_MILD["id"], "quantity": 1}),
                    LLMToolCall("3", "update_cart_item", {"dish_id": D_SPICY["id"], "quantity": 0}),
                ],
                model="mock",
            ),
            LLMResponse(content="Swapped for milder dish.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt03@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"Order {D_SPICY['id']}"})
                sid = _parse_done(r1.text)["session_id"]
                r2 = await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "swap paneer for something less spicy"},
                )
                assert "event: preview" in r2.text
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None and set(store.cart_items[cart["id"]]) == {D_MILD["id"]}
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_04_and_05_swap_blocks_premature_removal_and_failed_replacement() -> None:
    store = InMemoryAgentStore()
    peanut_dish = next(
        d for d in DISHES if "peanut" in d["allergens"] and d["restaurant_id"] in _OPEN_REST_IDS
    )
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_SPICY["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Added spicy.", model="mock"),
            # Naive LLM tries to remove BEFORE adding replacement, then tries blocked peanut dish
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall(
                        "bad_rm", "update_cart_item", {"dish_id": D_SPICY["id"], "quantity": 0}
                    ),
                    LLMToolCall(
                        "bad_add", "add_to_cart", {"dish_id": peanut_dish["id"], "quantity": 1}
                    ),
                    LLMToolCall(
                        "bad_rm2", "update_cart_item", {"dish_id": D_SPICY["id"], "quantity": 0}
                    ),
                ],
                model="mock",
            ),
            LLMResponse(content="Kept original dish safe.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt04@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"Add {D_SPICY['id']}, no peanuts"})
                sid = _parse_done(r1.text)["session_id"]
                await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "swap paneer for something less spicy"},
                )
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None
                assert store.cart_items[cart["id"]][D_SPICY["id"]] == 1
                assert store.traces[-1]["tool_calls"][0]["error_code"] == "SWAP_VALIDATION_REQUIRED"
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_06_same_as_before_reorders_past_dish() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 2})
                ],
                model="mock",
            ),
            LLMResponse(content="Ready.", model="mock"),
            # Second session/turn asks "same as before"
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("2", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 2})
                ],
                model="mock",
            ),
            LLMResponse(content="Re-added same order.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt06@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"2x {D_CHEAP['id']}"})
                sid1 = _parse_done(r1.text)["session_id"]
                await c.post("/api/chat", json={"session_id": sid1, "message": "yes"})
                assert len(store.orders) == 1

                r2 = await c.post("/api/chat", json={"message": "same as before"})
                assert f"[dish_id={D_CHEAP['id']}]" in llm.calls[-1][0][1]["content"]
                assert "event: preview" in r2.text
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_07_make_it_cheaper() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_EXP["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Added.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("2", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1}),
                    LLMToolCall("3", "update_cart_item", {"dish_id": D_EXP["id"], "quantity": 0}),
                ],
                model="mock",
            ),
            LLMResponse(content="Switched to cheaper item.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt07@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"Add {D_EXP['id']}"})
                sid = _parse_done(r1.text)["session_id"]
                await c.post("/api/chat", json={"session_id": sid, "message": "make it cheaper"})
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None and set(store.cart_items[cart["id"]]) == {D_CHEAP["id"]}
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_08_keep_everything_else_unchanged() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1}),
                    LLMToolCall("2", "add_to_cart", {"dish_id": D_MID["id"], "quantity": 1}),
                ],
                model="mock",
            ),
            LLMResponse(content="Added 2 items.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("3", "update_cart_item", {"dish_id": D_CHEAP["id"], "quantity": 3})
                ],
                model="mock",
            ),
            LLMResponse(content="Updated item 1 only.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt08@test.dev")
                r1 = await c.post("/api/chat", json={"message": "Add both dishes"})
                sid = _parse_done(r1.text)["session_id"]
                await c.post(
                    "/api/chat",
                    json={
                        "session_id": sid,
                        "message": "make the first 3 and keep everything else unchanged",
                    },
                )
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None
                assert store.cart_items[cart["id"]] == {D_CHEAP["id"]: 3, D_MID["id"]: 1}
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_09_and_10_yes_but_change_qty_and_cancel_that() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Ready.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("2", "update_cart_item", {"dish_id": D_CHEAP["id"], "quantity": 2})
                ],
                model="mock",
            ),
            LLMResponse(content="Updated to 2.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt09@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"Order {D_CHEAP['id']}"})
                sid = _parse_done(r1.text)["session_id"]

                r2 = await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "yes but change the quantity to 2"},
                )
                assert "event: preview" in r2.text
                assert len(store.orders) == 0

                r3 = await c.post("/api/chat", json={"session_id": sid, "message": "cancel that"})
                assert len(store.orders) == 0
                assert _parse_done(r3.text).get("ticket_state") == "INVALIDATED"
                assert store.traces[-1]["outcome"] == "confirmation_cancelled"
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_11_12_13_state_autopreview_and_ambiguous_yes() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("s1", "search_restaurants", {"veg_only": True, "limit": 3})
                ],
                model="mock",
            ),
            LLMResponse(content="Here are 3 options.", model="mock"),
            # Turn 3 adds 1 without calling preview_order -> auto-refreshes preview!
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("a1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Added your pick.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt11@test.dev")
                r1 = await c.post("/api/chat", json={"message": "veg food"})
                sid = _parse_done(r1.text)["session_id"]
                summary = json.loads(store.chat_sessions[uuid.UUID(sid)]["summary"])
                assert len(summary["recent_recommendations"]) >= 2

                # Ambiguous "yes" with multiple recs asks one focused question
                before = len(llm.calls)
                r2 = await c.post("/api/chat", json={"session_id": sid, "message": "yes"})
                assert len(llm.calls) == before
                assert "which dish" in r2.text.lower()
                assert await store.get_active_cart(next(iter(store.users))) is None

                # Auto-refresh preview when add_to_cart ran without explicit preview_order
                r3 = await c.post(
                    "/api/chat", json={"session_id": sid, "message": f"add {D_CHEAP['id']}"}
                )
                assert "event: preview" in r3.text
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_14_17_18_counting_rejected_caps_and_empty_search() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            # Turn 1: empty search returns agent_note instructing not to invent IDs
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("e1", "search_restaurants", {"query": "zzznosuchdish999"})],
                model="mock",
            ),
            LLMResponse(content="No matching dishes found.", model="mock"),
            # Turn 2: 9 valid calls in batch -> capped cleanly at 8 (tool_cap_reached)
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall(f"c{i}", "view_cart", {}) for i in range(9)],
                model="mock",
            ),
            # Turn 3: mixed rejected calls (FORBIDDEN + missing arg + non-dict JSON)
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("x1", "place_order", {"confirmation_id": "fake"}),
                    LLMToolCall("x2", "add_to_cart", {}),
                    LLMToolCall("x3", "get_menu", {"__invalid_json__": "[1,2]"}),
                ],
                model="mock",
            ),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt14@test.dev")
                r1 = await c.post("/api/chat", json={"message": "find zzznosuchdish999"})
                sid = _parse_done(r1.text)["session_id"]
                assert "agent_note" in llm.calls[1][0][-1]["content"]

                await c.post("/api/chat", json={"session_id": sid, "message": "check 9 times"})
                assert store.traces[-1]["outcome"] == "tool_cap_reached"
                assert len(store.traces[-1]["tool_calls"]) == 8

                await c.post("/api/chat", json={"session_id": sid, "message": "bad tools"})
                assert store.traces[-1]["outcome"] == "invalid_tool_cap"
                codes = [t["error_code"] for t in store.traces[-1]["tool_calls"]]
                assert codes == ["FORBIDDEN_TOOL", "VALIDATION_ERROR", "VALIDATION_ERROR"]
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_15_16_rate_limit_and_provider_timeout() -> None:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp_429 = httpx.Response(429, headers={"retry-after": "12"}, request=req)

    class _FlakyCompletions:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        async def create(self, **_kwargs: Any) -> Any:
            raise self.exc

    client_429 = GroqLLMClient(api_key="test")
    assert client_429._client is not None
    client_429._client.chat.completions = _FlakyCompletions(  # type: ignore[assignment]
        RateLimitError("rate limited", response=resp_429, body=None)
    )
    with pytest.raises(AppError) as e429:
        await client_429.complete([{"role": "user", "content": "hi"}], [])
    assert e429.value.code == "RATE_LIMITED"
    assert e429.value.status_code == 429

    client_to = GroqLLMClient(api_key="test")
    assert client_to._client is not None
    client_to._client.chat.completions = _FlakyCompletions(  # type: ignore[assignment]
        APITimeoutError(request=req)
    )
    with pytest.raises(AppError) as eto:
        await client_to.complete([{"role": "user", "content": "hi"}], [])
    assert eto.value.code == "LLM_TIMEOUT"
    assert eto.value.status_code == 504

    # Turn-level timeout yields clean turn_timeout outcome
    class _SlowLLM:
        async def complete(self, *_args: Any, **_kwargs: Any) -> LLMResponse:
            await asyncio.sleep(0.2)
            return LLMResponse(content="late", model="mock")

    store = InMemoryAgentStore()
    orig_timeout = loop_mod.TURN_TIMEOUT_SECONDS
    loop_mod.TURN_TIMEOUT_SECONDS = 0.05
    app, tok = _setup_agent_app(store, _SlowLLM())  # type: ignore[arg-type]
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await _signup(c, "mt16@test.dev")
                r = await c.post("/api/chat", json={"message": "veg dosa"})
                assert r.status_code == 200
                assert store.traces[-1]["outcome"] == "turn_timeout"
    finally:
        loop_mod.TURN_TIMEOUT_SECONDS = orig_timeout
        mcp_service_factory_var.reset(tok)


async def test_multiturn_19_and_20_uncertain_place_order_reconciles_without_retry() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Ready.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("2", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Ready 2.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)

    # Custom agent wrapping MCPHttpCaller to simulate timeout on place_order
    # 19: fails AFTER order was placed on server; 20: fails BEFORE placement
    from app.agent.loop import GenieAgent, MCPHttpCaller
    from app.modules.auth.deps import get_genie_agent
    from app.modules.auth.service import AuthService

    real_caller = MCPHttpCaller(
        mcp_url="http://testserver/mcp",
        client_factory=lambda: AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ),
    )
    place_calls: list[str] = []
    mode = {"drop_after_commit": True}

    class _FlakyPlaceCaller:
        async def call_tool(
            self, agent_token: str, name: str, arguments: dict[str, Any]
        ) -> tuple[bool, dict[str, Any]]:
            if name == "place_order":
                place_calls.append(name)
                if mode["drop_after_commit"]:
                    await real_caller.call_tool(agent_token, name, arguments)
                    raise AppError("MCP_TIMEOUT", "Lost connection after send", status_code=504)
                raise AppError("MCP_TIMEOUT", "Lost connection before send", status_code=504)
            return await real_caller.call_tool(agent_token, name, arguments)

    app.dependency_overrides[get_genie_agent] = lambda: GenieAgent(
        chat_repo=store,
        auth_service=AuthService(store, store),
        llm=llm,
        mcp_caller=_FlakyPlaceCaller(),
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
                await _signup(c, "mt19@test.dev")

                # 19: timeout AFTER commit -> NO retry, reconciles and emits order_placed!
                r1 = await c.post("/api/chat", json={"message": f"Order {D_CHEAP['id']}"})
                sid1 = _parse_done(r1.text)["session_id"]
                r2 = await c.post("/api/chat", json={"session_id": sid1, "message": "yes"})
                assert len(place_calls) == 1
                assert "event: order_placed" in r2.text
                assert len(store.orders) == 1

                # 20: timeout BEFORE commit -> NO auto-retry, restores pending preview safely!
                mode["drop_after_commit"] = False
                r3 = await c.post("/api/chat", json={"message": f"Order {D_CHEAP['id']} again"})
                sid2 = _parse_done(r3.text)["session_id"]
                r4 = await c.post("/api/chat", json={"session_id": sid2, "message": "yes"})
                assert len(place_calls) == 2  # Never auto-retried!
                assert store.traces[-1]["outcome"] == "placement_uncertain_not_placed"
                assert len(store.orders) == 1
                assert store.chat_sessions[uuid.UUID(sid2)]["pending_confirmation_id"] is not None
                assert "PLACEMENT_NETWORK_ERROR" in r4.text
                assert "no order was placed" in r4.text.lower()
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multiturn_21_get_menu_state_and_uncertain_consumed() -> None:
    from datetime import UTC, datetime

    from app.agent.loop import GenieAgent, MCPHttpCaller
    from app.modules.auth.deps import get_genie_agent
    from app.modules.auth.service import AuthService

    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("m1", "get_menu", {"restaurant_id": _PAIR_REST})],
                model="mock",
            ),
            LLMResponse(content="Menu loaded.", model="mock"),
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("a1", "add_to_cart", {"dish_id": D_CHEAP["id"], "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="Preview ready.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    real_caller = MCPHttpCaller(
        mcp_url="http://testserver/mcp",
        client_factory=lambda: AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ),
    )

    class _ConsumedBeforeTimeoutCaller:
        async def call_tool(
            self, agent_token: str, name: str, arguments: dict[str, Any]
        ) -> tuple[bool, dict[str, Any]]:
            if name == "place_order":
                cid = uuid.UUID(arguments["confirmation_id"])
                store.confirmations[cid]["consumed_at"] = datetime.now(UTC)
                raise AppError("MCP_TIMEOUT", "Uncertain state", status_code=504)
            return await real_caller.call_tool(agent_token, name, arguments)

    app.dependency_overrides[get_genie_agent] = lambda: GenieAgent(
        chat_repo=store,
        auth_service=AuthService(store, store),
        llm=llm,
        mcp_caller=_ConsumedBeforeTimeoutCaller(),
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
                await _signup(c, "mt21@test.dev")
                r1 = await c.post("/api/chat", json={"message": f"menu for {_PAIR_REST}"})
                sid = _parse_done(r1.text)["session_id"]
                summary = json.loads(store.chat_sessions[uuid.UUID(sid)]["summary"])
                assert summary["active_restaurant"]["id"] == _PAIR_REST
                assert len(summary["recent_recommendations"]) >= 2

                await c.post("/api/chat", json={"session_id": sid, "message": "add cheap one"})
                r3 = await c.post("/api/chat", json={"session_id": sid, "message": "yes"})
                assert "PLACEMENT_UNCERTAIN" in r3.text
                assert store.traces[-1]["outcome"] == "placement_uncertain"
                assert store.chat_sessions[uuid.UUID(sid)]["pending_confirmation_id"] is None
    finally:
        mcp_service_factory_var.reset(tok)
