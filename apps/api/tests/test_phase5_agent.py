import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st

from app.agent.gate import (
    extract_extra_allergens,
    extract_max_total,
    extract_unsupported_allergens,
    is_clear_no,
    is_clear_yes,
    is_clear_yes_with_total,
    parse_budget_constraint,
)
from app.agent.llm import LLMResponse, LLMToolCall
from app.agent.loop import AGENT_TOOLS, GenieAgent, MCPHttpCaller
from app.agent.prompts import build_context_note
from app.agent.router import get_chat_repo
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
from tests.test_phase3_orders import InMemoryFullStore


class InMemoryAgentStore(InMemoryFullStore):
    def __init__(self) -> None:
        super().__init__()
        self.chat_sessions: dict[uuid.UUID, dict[str, Any]] = {}
        self.chat_messages: dict[uuid.UUID, list[dict[str, Any]]] = {}
        self.traces: list[dict[str, Any]] = []

    async def get_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        c = self.confirmations.get(confirmation_id)
        return dict(c) if c and c["user_id"] == user_id else None

    async def get_or_create_session(
        self, user_id: uuid.UUID, session_id: uuid.UUID | None
    ) -> dict[str, Any]:
        if session_id and session_id in self.chat_sessions:
            s = self.chat_sessions[session_id]
            if s["user_id"] == user_id:
                return dict(s)
        sid = uuid.uuid4()
        s = {
            "id": sid,
            "user_id": user_id,
            "pending_confirmation_id": None,
            "confirmation_stage": None,
            "pending_cart_version": None,
            "summary": None,
            "request_max_total": None,
            "extra_allergens": [],
            "created_at": datetime.now(UTC),
        }
        self.chat_sessions[sid] = s
        self.chat_messages[sid] = []
        return dict(s)

    async def set_pending_confirmation(
        self, session_id: uuid.UUID, confirmation_id: uuid.UUID | None
    ) -> None:
        await self.set_confirmation_state(
            session_id,
            confirmation_id,
            "PREVIEW_READY" if confirmation_id is not None else None,
            None,
        )

    async def set_confirmation_state(
        self,
        session_id: uuid.UUID,
        confirmation_id: uuid.UUID | None,
        stage: str | None,
        cart_version: int | None,
    ) -> None:
        sess = self.chat_sessions[session_id]
        sess["pending_confirmation_id"] = confirmation_id
        sess["confirmation_stage"] = stage
        sess["pending_cart_version"] = cart_version

    async def claim_confirmation_transition(
        self,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        expected_cid: uuid.UUID,
        expected_stage: str,
        expected_cart_version: int | None,
        next_cid: uuid.UUID | None,
        next_stage: str | None,
        next_cart_version: int | None,
    ) -> bool:
        sess = self.chat_sessions.get(session_id)
        if not sess or sess["user_id"] != user_id:
            return False
        cur_stage = sess.get("confirmation_stage") or "PREVIEW_READY"
        cur_ver = sess.get("pending_cart_version")
        if sess.get("pending_confirmation_id") != expected_cid or cur_stage != expected_stage:
            return False
        if (
            expected_cart_version is not None
            and cur_ver is not None
            and cur_ver != expected_cart_version
        ):
            return False
        sess["pending_confirmation_id"] = next_cid
        sess["confirmation_stage"] = next_stage
        sess["pending_cart_version"] = next_cart_version
        return True

    async def set_request_max_total(
        self, session_id: uuid.UUID, max_total: int | None
    ) -> None:
        self.chat_sessions[session_id]["request_max_total"] = max_total

    async def set_extra_allergens(
        self, session_id: uuid.UUID, allergens: list[str]
    ) -> None:
        self.chat_sessions[session_id]["extra_allergens"] = list(allergens)

    async def append_message(
        self, session_id: uuid.UUID, role: str, content: dict[str, Any]
    ) -> None:
        self.chat_messages[session_id].append({"role": role, "content": dict(content)})

    async def list_recent_messages(
        self, session_id: uuid.UUID, limit: int = 12
    ) -> list[dict[str, Any]]:
        return list(self.chat_messages[session_id][-limit:])

    async def update_summary(self, session_id: uuid.UUID, summary: str) -> None:
        self.chat_sessions[session_id]["summary"] = summary

    async def insert_trace(
        self,
        session_id: uuid.UUID,
        request_id: str,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        tool_calls: list[dict[str, Any]],
        outcome: str,
    ) -> None:
        self.traces.append(
            {
                "id": len(self.traces) + 1,
                "session_id": session_id,
                "request_id": request_id,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "latency_ms": latency_ms,
                "tool_calls": list(tool_calls),
                "outcome": outcome,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )

    async def get_trace_by_request_id(
        self, request_id: str, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        for tr in reversed(self.traces):
            sess = self.chat_sessions.get(tr["session_id"])
            if tr["request_id"] == request_id and sess and sess["user_id"] == user_id:
                return dict(tr)
        return None


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_override: str | None = None,
    ) -> LLMResponse:
        self.calls.append((messages, tools))
        return self.responses.pop(0)


def test_gate_matchers_and_extractors() -> None:
    assert is_clear_yes("yes") is True
    assert is_clear_yes("Yes, place it") is True
    assert is_clear_yes("yes! 👍") is True
    assert is_clear_yes("Haan!") is True
    assert is_clear_yes("haan, kar do") is True
    assert is_clear_yes("haanji") is True
    assert is_clear_yes("no") is False
    assert is_clear_yes("nahi") is False
    assert is_clear_yes("yes?") is False
    assert is_clear_yes("yes but make it two") is False
    assert is_clear_yes("ok what about dosa") is False
    assert is_clear_no("nahi cancel") is True

    assert is_clear_yes_with_total("yes 3430", 3430) is True
    assert is_clear_yes_with_total("Confirm ₹3,430!", 3430) is True
    assert is_clear_yes_with_total("haan 3430 kar do", 3430) is True
    assert is_clear_yes_with_total("ok", 3430) is False
    assert is_clear_yes_with_total("yes", 3430) is False
    assert is_clear_yes_with_total("3430", 3430) is False
    assert is_clear_yes_with_total("yes 1234", 3430) is False

    assert extract_max_total("something spicy under ₹300") == 300
    assert extract_max_total("something spicy under ₹300.") == 300
    assert extract_max_total("₹300 tak") == 300
    assert extract_max_total("300 rs tak") == 300
    assert extract_max_total("below rs 1,200 please") == 1200
    assert extract_max_total("500 ke andar") == 500
    assert extract_max_total("under 2k") == 2000
    assert extract_max_total("under 1.5k") == 1500
    assert extract_max_total("under 300 that arrives in 30 minutes") == 300
    assert extract_max_total("under 300, in 30 minutes") == 300
    assert extract_max_total("under 30 minutes") is None
    assert extract_max_total("under 30 minutes.") is None
    assert extract_max_total("under 30 mins") is None
    assert extract_max_total("within 2 hours") is None
    assert extract_max_total("under 5 km") is None
    assert extract_max_total("something tasty") is None

    allergen_cases = [
        ("I have a peanut allergy", ["peanut"]),
        ("I'm soy allergic", ["soy"]),
        ("no peanuts or dairy", ["peanut", "dairy"]),
        ("I'm allergic to peanuts and soy", ["peanut", "soy"]),
        ("no peanuts and allergic to dairy", ["peanut", "dairy"]),
        ("without nuts", ["peanut", "tree_nut"]),
        ("dairy-free", ["dairy"]),
        ("gluten free please", ["gluten"]),
        ("lactose intolerant", ["dairy"]),
        ("avoiding shellfish and eggs", ["shellfish", "egg"]),
        ("skip wheat and soya", ["gluten", "soy"]),
        ("allergies: peanut, dairy, soy", ["peanut", "dairy", "soy"]),
        ("allergic to tree nuts, peanuts, and shellfish", ["tree_nut", "peanut", "shellfish"]),
        ("can't eat peanuts or almonds", ["peanut", "tree_nut"]),
        ("cannot have milk or wheat", ["dairy", "gluten"]),
        ("don't add peanuts", ["peanut"]),
        ("hold the dairy", ["dairy"]),
        ("exclude soy", ["soy"]),
        ("stay away from shellfish", ["shellfish"]),
        ("peanut & dairy allergy", ["peanut", "dairy"]),
        ("peanut-free and egg-free", ["peanut", "egg"]),
        ("bina doodh aur ande ke", ["dairy", "egg"]),
        ("mujhko moongfali se allergy hai", ["peanut"]),
        ("peanuts aur soy se allergy", ["peanut", "soy"]),
        ("anda mat dalna", ["egg"]),
        ("doodh bina", ["dairy"]),
        ("peanuts nahi chahiye", ["peanut"]),
        ("bina kaju badam", ["tree_nut"]),
        ("no prawns or shrimp", ["shellfish"]),
        ("free from gluten and lactose", ["gluten", "dairy"]),
        ("allergy to: eggs, wheat", ["egg", "gluten"]),
        ("intolerant to soy", ["soy"]),
        ("egg fried rice please", []),
        ("peanut chutney", []),
        ("without spice", []),
    ]
    for phrase, expected in allergen_cases:
        assert extract_extra_allergens(phrase) == expected, f"Failed on: {phrase}"


async def test_agent_loop_constraint_capture_and_order_gate() -> None:
    store = InMemoryAgentStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory() -> AsyncIterator[MCPServices]:
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    # Scripted LLM forgets extra_allergens and max_total; gate must inject them!
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("t1", "add_to_cart", {"dish_id": "D0001", "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("t2", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(
                content="Preview ready for Mysore Masala Dosa (₹343). Reply yes to confirm.",
                model="mock",
            ),
            # Turn 2 ("yes but make it two"): LLM runs again to update cart + re-preview
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("t3", "update_cart_item", {"dish_id": "D0001", "quantity": 2})
                ],
                model="mock",
            ),
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("t4", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(
                content="Updated to 2x (₹686). Reply yes to confirm.",
                model="mock",
            ),
        ]
    )

    tok = mcp_service_factory_var.set(fake_factory)
    app = create_app(token_resolver=resolve)
    app.dependency_overrides[get_auth_service] = lambda: AuthService(store, store)
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(store)
    app.dependency_overrides[get_catalog_service] = lambda: CatalogService(store, store, store)
    app.dependency_overrides[get_cart_service] = lambda: CartService(store, store, store)
    app.dependency_overrides[get_order_service] = lambda: OrderService(store, store, store, store)
    app.dependency_overrides[get_chat_repo] = lambda: store

    def make_agent() -> GenieAgent:
        caller = MCPHttpCaller(
            mcp_url="http://testserver/mcp",
            client_factory=lambda: AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ),
        )
        return GenieAgent(
            chat_repo=store,
            auth_service=AuthService(store, store),
            llm=llm,
            mcp_caller=caller,
            order_repo=store,
            profile_repo=store,
            cart_repo=store,
            catalog_repo=store,
        )

    app.dependency_overrides[get_genie_agent] = make_agent

    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await client.post(
                    "/api/auth/signup",
                    json={
                        "email": "genie@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )

                # Turn 1: user specifies "no peanuts" & "under ₹800"
                r1 = await client.post(
                    "/api/chat",
                    json={"message": "Add D0001, no peanuts, under ₹800"},
                )
                assert r1.status_code == 200
                assert "event: preview" in r1.text
                assert len(store.orders) == 0

                # place_order must NEVER be in tools offered to LLM
                offered_names = {t["function"]["name"] for t in AGENT_TOOLS}
                assert "place_order" not in offered_names
                assert all(
                    "place_order" not in {t["function"]["name"] for t in call_tools}
                    for _, call_tools in llm.calls
                )

                # Injected extra_allergens persisted on active cart
                cart = await store.get_active_cart(next(iter(store.users)))
                assert cart is not None
                assert cart["extra_allergens"] == ["peanut"]

                # Parse session_id & request_id from done event
                done_line = [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1]
                done_data = json.loads(done_line[6:])["data"]
                sid = done_data["session_id"]
                rid = done_data["request_id"]

                # Trace viewer returns trace
                tr = await client.get(f"/api/traces/{rid}")
                assert tr.status_code == 200
                assert tr.json()["outcome"] == "preview_ready"

                # Turn 2: "yes but make it two" must NOT place order
                r2 = await client.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "yes but make it two"},
                )
                assert r2.status_code == 200
                assert len(store.orders) == 0

                # Turn 3: "haan" places order WITHOUT calling LLM
                calls_before = len(llm.calls)
                r3 = await client.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "haan"},
                )
                assert r3.status_code == 200
                assert len(llm.calls) == calls_before
                assert "event: order_placed" in r3.text
                assert len(store.orders) == 1
                placed_order = next(iter(store.orders.values()))
                assert placed_order["total"] == 686
                # Per-order request_max_total is cleared after order placement
                assert store.chat_sessions[uuid.UUID(sid)]["request_max_total"] is None
    finally:
        mcp_service_factory_var.reset(tok)


async def test_multi_turn_allergy_persistence_and_high_value_double_confirm() -> None:
    store = InMemoryAgentStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory() -> AsyncIterator[MCPServices]:
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    peanut_dish_id = next(
        d["id"]
        for d in store.dishes.values()
        if "peanut" in d["allergens"] and store.restaurants[d["restaurant_id"]]["is_open"]
    )

    llm = ScriptedLLM(
        [
            # Turn 1: user says "I have a peanut allergy"
            LLMResponse(content="Got it, I will avoid peanuts.", model="mock"),
            # Turn 2: LLM ignores allergy and tries to add peanut dish; gate injects extra_allergens
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("a1", "add_to_cart", {"dish_id": peanut_dish_id, "quantity": 1})
                ],
                model="mock",
            ),
            LLMResponse(content="That dish has peanut so it was blocked.", model="mock"),
            # Turn 3: high-value order (>2000): 10x D0001 = ₹3430
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a2", "add_to_cart", {"dish_id": "D0001", "quantity": 10})],
                model="mock",
            ),
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("p1", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(content="Preview ready: ₹3430. Reply yes to confirm.", model="mock"),
        ]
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
        llm=llm,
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
            ) as client:
                await client.post(
                    "/api/auth/signup",
                    json={
                        "email": "hv2@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )
                t1 = await client.post("/api/chat", json={"message": "I have a peanut allergy"})
                done_line = [ln for ln in t1.text.splitlines() if ln.startswith("data: ")][-1]
                sid = json.loads(done_line[6:])["data"]["session_id"]

                # Turn 2: peanut dish must be blocked via persisted session allergen
                t2 = await client.post(
                    "/api/chat",
                    json={"session_id": sid, "message": f"add {peanut_dish_id}"},
                )
                assert "ALLERGEN_BLOCKED" in t2.text

                # Turn 3: preview ₹3430
                t3 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "order 10 D0001"}
                )
                assert "event: preview" in t3.text

                # Turn 4: single "ok" must NOT place >₹2,000 order
                t4 = await client.post("/api/chat", json={"session_id": sid, "message": "ok"})
                assert len(store.orders) == 0
                assert "yes 3430" in t4.text

                # Turn 5: explicit "yes 3430" places the order and returns confirmation_id
                t5 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" in t5.text
                assert "confirmation_id" in t5.text
                assert len(store.orders) == 1

                # Context note includes dish_id
                note = build_context_note(
                    {"city": "Bengaluru", "diet": "veg", "allergens": []},
                    {
                        "items": [
                            {
                                "dish_id": "D0001",
                                "name": "Dosa",
                                "quantity": 1,
                                "line_total": 343,
                            }
                        ],
                        "total": 343,
                    },
                    None,
                )
                assert "dish_id=D0001" in note
    finally:
        mcp_service_factory_var.reset(tok)


async def test_invalid_tool_retry_cap() -> None:
    store = InMemoryAgentStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory() -> AsyncIterator[MCPServices]:
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    bad_llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall(f"b{i}", "search_restaurants", {"__invalid_json__": "{"})],
                model="mock",
            )
            for i in range(5)
        ]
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
        llm=bad_llm,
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
            ) as client:
                await client.post(
                    "/api/auth/signup",
                    json={
                        "email": "cap@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )
                r = await client.post("/api/chat", json={"message": "veg dosa"})
                assert r.status_code == 200
                # Stops after 3 invalid attempts instead of looping through all 5
                assert len(bad_llm.calls) == 3
                assert store.traces[-1]["outcome"] == "invalid_tool_cap"
    finally:
        mcp_service_factory_var.reset(tok)


async def test_high_value_first_message_with_total_requires_second_confirm() -> None:
    """Audit regression: replying 'yes 3430' immediately after preview must NOT place order."""
    store = InMemoryAgentStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory() -> AsyncIterator[MCPServices]:
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    llm = ScriptedLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a1", "add_to_cart", {"dish_id": "D0001", "quantity": 10})],
                model="mock",
            ),
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("p1", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(content="Preview ready: ₹3430. Reply yes to confirm.", model="mock"),
        ]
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
        llm=llm,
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
            ) as client:
                await client.post(
                    "/api/auth/signup",
                    json={
                        "email": "repro3430@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )
                r1 = await client.post("/api/chat", json={"message": "order 10 D0001"})
                assert "event: preview" in r1.text
                done_line = [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1]
                sid = json.loads(done_line[6:])["data"]["session_id"]

                # First approval message already includes exact total -> must NOT place order!
                r2 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert len(store.orders) == 0
                assert "event: order_placed" not in r2.text
                assert "yes 3430" in r2.text
                assert (
                    store.chat_sessions[uuid.UUID(sid)]["confirmation_stage"]
                    == "AWAITING_SECOND_CONFIRMATION"
                )

                # Separate second approval places the order
                r3 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" in r3.text
                assert len(store.orders) == 1
                assert store.chat_sessions[uuid.UUID(sid)]["confirmation_stage"] == "PLACED"

                # Repeated submission after PLACED must not place another order
                r4 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" not in r4.text
                assert len(store.orders) == 1
    finally:
        mcp_service_factory_var.reset(tok)


def _setup_agent_app(store: InMemoryAgentStore, llm: ScriptedLLM):
    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory() -> AsyncIterator[MCPServices]:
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
        llm=llm,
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
    return app, tok


async def test_confirmation_boundaries_1999_2000_2001_and_wrong_amounts() -> None:
    store = InMemoryAgentStore()
    for price, did in ((1999, "D_1999"), (2000, "D_2000"), (2001, "D_2001")):
        store.dishes[did] = {
            "id": did,
            "restaurant_id": "R001",
            "name": f"Test Dish {price}",
            "veg_type": "veg",
            "jain_friendly": True,
            "spice_level": 2,
            "allergens": [],
            "price": price,
            "prep_minutes": 15,
            "rating": 4.5,
        }

    llm = ScriptedLLM(
        [
            # 1) ₹1,999 -> single yes places order
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a1", "add_to_cart", {"dish_id": "D_1999", "quantity": 1})],
                model="mock",
            ),
            LLMResponse(
                content="", tool_calls=[LLMToolCall("p1", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Preview ₹1999.", model="mock"),
            # 2) ₹2,000 -> single yes places order
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a2", "add_to_cart", {"dish_id": "D_2000", "quantity": 1})],
                model="mock",
            ),
            LLMResponse(
                content="", tool_calls=[LLMToolCall("p2", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Preview ₹2000.", model="mock"),
            # 3) ₹2,001 -> requires second confirmation with exact total
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a3", "add_to_cart", {"dish_id": "D_2001", "quantity": 1})],
                model="mock",
            ),
            LLMResponse(
                content="", tool_calls=[LLMToolCall("p3", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Preview ₹2001.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await client.post(
                    "/api/auth/signup",
                    json={
                        "email": "bounds@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )

                # ₹1,999: 1 approval suffices
                r1 = await client.post("/api/chat", json={"message": "order D_1999"})
                sid1 = json.loads(
                    [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]["session_id"]
                c1 = await client.post("/api/chat", json={"session_id": sid1, "message": "yes"})
                assert "event: order_placed" in c1.text
                assert len(store.orders) == 1

                # ₹2,000 exact boundary: 1 approval suffices
                r2 = await client.post("/api/chat", json={"message": "order D_2000"})
                sid2 = json.loads(
                    [ln for ln in r2.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]["session_id"]
                c2 = await client.post("/api/chat", json={"session_id": sid2, "message": "yes"})
                assert "event: order_placed" in c2.text
                assert len(store.orders) == 2

                # ₹2,001 exact boundary: first message even with total does NOT place order
                r3 = await client.post("/api/chat", json={"message": "order D_2001"})
                sid3 = json.loads(
                    [ln for ln in r3.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]["session_id"]
                c3_first = await client.post(
                    "/api/chat", json={"session_id": sid3, "message": "yes 2001"}
                )
                assert "event: order_placed" not in c3_first.text
                assert len(store.orders) == 2
                assert (
                    store.chat_sessions[uuid.UUID(sid3)]["confirmation_stage"]
                    == "AWAITING_SECOND_CONFIRMATION"
                )

                # Wrong amount does NOT place order and stays AWAITING_SECOND_CONFIRMATION
                c3_wrong = await client.post(
                    "/api/chat", json={"session_id": sid3, "message": "yes 2000"}
                )
                assert "event: order_placed" not in c3_wrong.text
                assert "2,001" in c3_wrong.text
                assert len(store.orders) == 2
                assert (
                    store.chat_sessions[uuid.UUID(sid3)]["confirmation_stage"]
                    == "AWAITING_SECOND_CONFIRMATION"
                )

                # Second approval with exact total places order
                c3_ok = await client.post(
                    "/api/chat", json={"session_id": sid3, "message": "yes 2001"}
                )
                assert "event: order_placed" in c3_ok.text
                assert len(store.orders) == 3
    finally:
        mcp_service_factory_var.reset(tok)


async def test_confirmation_invalidation_expiry_cross_user_and_concurrency() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            # Preview 1 (for expiry)
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a1", "add_to_cart", {"dish_id": "D0001", "quantity": 10})],
                model="mock",
            ),
            LLMResponse(
                content="", tool_calls=[LLMToolCall("p1", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Preview ₹3430.", model="mock"),
            # Cross-user attacker gets a fresh session with no pending confirmation
            LLMResponse(content="Your cart is empty.", model="mock"),
            # Preview 2 (for cart edit invalidation)
            LLMResponse(
                content="", tool_calls=[LLMToolCall("p2", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Preview updated.", model="mock"),
            # Preview 3 (for concurrent placement)
            LLMResponse(
                content="", tool_calls=[LLMToolCall("p3", "preview_order", {})], model="mock"
            ),
            LLMResponse(content="Preview ready for race.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with (
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as client_a,
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as client_b,
            ):
                await client_a.post(
                    "/api/auth/signup",
                    json={
                        "email": "owner@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )
                await client_b.post(
                    "/api/auth/signup",
                    json={
                        "email": "attacker@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )

                # 1. Create ₹3,430 preview and move to AWAITING_SECOND_CONFIRMATION
                r1 = await client_a.post("/api/chat", json={"message": "order 10 D0001"})
                sid = json.loads(
                    [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]["session_id"]
                await client_a.post("/api/chat", json={"session_id": sid, "message": "yes"})
                sess_uuid = uuid.UUID(sid)
                assert (
                    store.chat_sessions[sess_uuid]["confirmation_stage"]
                    == "AWAITING_SECOND_CONFIRMATION"
                )

                # Cross-user attempt with User A's session_id must NOT place User A's order
                atk = await client_b.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" not in atk.text
                assert len(store.orders) == 0

                # Expired confirmation invalidates state and refuses placement
                cid1 = store.chat_sessions[sess_uuid]["pending_confirmation_id"]
                store.confirmations[cid1]["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
                exp = await client_a.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" not in exp.text
                assert "expired" in exp.text.lower()
                assert store.chat_sessions[sess_uuid]["pending_confirmation_id"] is None
                assert store.chat_sessions[sess_uuid]["confirmation_stage"] is None
                assert len(store.orders) == 0

                # 2. Fresh preview -> move to AWAITING_SECOND_CONFIRMATION -> edit cart via REST
                await client_a.post(
                    "/api/chat", json={"session_id": sid, "message": "preview again"}
                )
                await client_a.post("/api/chat", json={"session_id": sid, "message": "yes"})
                await client_a.patch(
                    "/api/cart/items/D0001", json={"quantity": 8}
                )  # ₹2744, version incremented!
                stale = await client_a.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" not in stale.text
                assert "changed" in stale.text.lower()
                assert store.chat_sessions[sess_uuid]["pending_confirmation_id"] is None
                assert len(store.orders) == 0

                # 3. Fresh preview (₹2,744): first-turn "yes 2744" -> AWAITING_SECOND_CONFIRMATION
                await client_a.post(
                    "/api/chat", json={"session_id": sid, "message": "preview again"}
                )
                first_hv = await client_a.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 2744"}
                )
                assert "event: order_placed" not in first_hv.text
                assert len(store.orders) == 0
                assert (
                    store.chat_sessions[sess_uuid]["confirmation_stage"]
                    == "AWAITING_SECOND_CONFIRMATION"
                )

                # Simultaneous second-turn "yes 2744" requests must place EXACTLY 1 order
                race2 = await asyncio.gather(
                    *[
                        client_a.post(
                            "/api/chat", json={"session_id": sid, "message": "yes 2744"}
                        )
                        for _ in range(10)
                    ]
                )
                placed_count = sum("event: order_placed" in r.text for r in race2)
                assert placed_count == 1
                assert len(store.orders) == 1
                assert store.chat_sessions[sess_uuid]["confirmation_stage"] == "PLACED"
    finally:
        mcp_service_factory_var.reset(tok)


NL_BUDGET_CASES: list[tuple[str, int | None, bool, bool]] = [
    # Required 9 audit/spec cases
    ("under ₹300.", 300, True, False),
    ("within Rs. 500", 500, True, False),
    ("₹300 tak", 300, True, False),
    ("300 rupaye ke andar", 300, True, False),
    ("500 se kam", 500, False, False),
    ("maximum 1,500", 1500, True, False),
    ("budget 2k", 2000, True, False),
    ("1.5k ke andar", 1500, True, False),
    ("₹300, delivery in 30 minutes", 300, True, False),
    # Strict below vs inclusive up-to
    ("below ₹300", 300, False, False),
    ("less than Rs. 450", 450, False, False),
    ("strictly under ₹400", 400, False, False),
    ("strictly below 600", 600, False, False),
    ("₹750 se kam", 750, False, False),
    ("up to ₹600", 600, True, False),
    ("upto 600", 600, True, False),
    ("at most ₹800", 800, True, False),
    ("not more than ₹900", 900, True, False),
    ("INR 1,200 max", 1200, True, False),
    ("budget: ₹2,500", 2500, True, False),
    ("budget of ₹1,000", 1000, True, False),
    ("1,000 tak", 1000, True, False),
    # Indian formats & decimals
    ("under ₹300.00", 300, True, False),
    ("Rs 1,250.50 tak", 1250, True, False),
    ("INR 499", 499, True, False),
    ("450 rupees", 450, True, False),
    ("350 rupaiye", 350, True, False),
    ("Rs. 1,00,000 max", 100000, True, False),
    ("under ₹299!", 299, True, False),
    # Non-money exclusions (time, distance, rating, quantity, servings)
    ("under 30 minutes", None, True, False),
    ("within 45 mins", None, True, False),
    ("under 2 hours", None, True, False),
    ("within 5 km", None, True, False),
    ("under 10 kilometers", None, True, False),
    ("above 4.5 stars", None, True, False),
    ("for 4 people", None, True, False),
    ("order 10 paneer biryanis", None, True, False),
    ("3 plates dosa", None, True, False),
    ("2 items please", None, True, False),
    ("under 4.5", None, True, False),
    ("something spicy", None, True, False),
    ("delivery in about 30 minutes", None, True, False),
    # Ambiguous & conflicting monetary statements
    ("between ₹200 and ₹400", None, True, True),
    ("₹200 to ₹400", None, True, True),
    ("Rs 200 - 400", None, True, True),
    ("around ₹300", None, True, True),
    ("approx 500", None, True, True),
    ("₹300 ke aas paas", None, True, True),
    ("under ₹300 or under ₹500", None, True, True),
    ("300ish", None, True, True),
    ("maybe ₹400", None, True, True),
    # Confirmation replies must not become budgets
    ("yes ₹3430", None, True, False),
    ("confirm 3430", None, True, False),
    ("haan 500", None, True, False),
]


@pytest.mark.parametrize(
    ("text", "exp_amount", "exp_inclusive", "exp_ambiguous"),
    NL_BUDGET_CASES,
)
def test_parameterized_monetary_extraction_54_cases(
    text: str, exp_amount: int | None, exp_inclusive: bool, exp_ambiguous: bool
) -> None:
    parsed = parse_budget_constraint(text)
    assert parsed.amount == exp_amount
    assert parsed.inclusive is exp_inclusive
    assert parsed.ambiguous is exp_ambiguous


@hyp_settings(max_examples=40)
@given(amount=st.integers(min_value=50, max_value=5000))
def test_property_budget_strict_and_non_money_units(amount: int) -> None:
    inc = parse_budget_constraint(f"₹{amount} tak")
    assert inc.amount == amount and inc.inclusive is True
    assert inc.effective_max_total == amount

    strict = parse_budget_constraint(f"{amount} se kam")
    assert strict.amount == amount and strict.inclusive is False
    assert strict.effective_max_total == amount - 1

    assert parse_budget_constraint(f"under {amount} minutes").amount is None
    assert parse_budget_constraint(f"within {amount} km").amount is None


@pytest.mark.parametrize(
    ("text", "exp_supported", "exp_unsupported"),
    [
        ("I have a peanut and milk allergy", ["peanut", "dairy"], []),
        ("mungfali se allergy hai", ["peanut"], []),
        ("moongfali aur doodh bina", ["peanut", "dairy"], []),
        (
            "no tree nuts, soy, gluten, egg, or shellfish",
            ["tree_nut", "soy", "gluten", "egg", "shellfish"],
            [],
        ),
        ("I have a sesame allergy", [], ["sesame"]),
        ("allergic to mustard and peanuts", ["peanut"], ["mustard"]),
    ],
)
def test_allergen_extraction_and_unsupported_detection(
    text: str, exp_supported: list[str], exp_unsupported: list[str]
) -> None:
    assert extract_extra_allergens(text) == exp_supported
    assert extract_unsupported_allergens(text) == exp_unsupported


async def test_ambiguous_strict_budget_hard_cap_and_unsupported_allergy_flow() -> None:
    store = InMemoryAgentStore()
    llm = ScriptedLLM(
        [
            # Turn 2 ("below ₹343"): strict <343 -> eff_max=342 -> D0001 (₹343) blocked on preview
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("a1", "add_to_cart", {"dish_id": "D0001", "quantity": 1})],
                model="mock",
            ),
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("p1", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(content="₹343 exceeds your strict <₹343 limit.", model="mock"),
            # Turn 3 ("₹343 tak"): inclusive <=343 -> preview succeeds
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("p2", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(content="Preview ready at ₹343.", model="mock"),
            # Turn 4 ("make it two"): edit keeps ₹343 hard budget -> update_cart_item + preview fail
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall("u1", "update_cart_item", {"dish_id": "D0001", "quantity": 2})
                ],
                model="mock",
            ),
            LLMResponse(
                content="",
                tool_calls=[LLMToolCall("p3", "preview_order", {})],
                model="mock",
            ),
            LLMResponse(content="2x ₹686 exceeds ₹343 budget.", model="mock"),
            # Turn 5 (unsupported sesame allergy + mungfali): context note carries warning
            LLMResponse(content="I cannot guarantee dishes are sesame-free.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await client.post(
                    "/api/auth/signup",
                    json={
                        "email": "safety@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": ["peanut"],
                        "city": "Bengaluru",
                        "default_budget": 200,
                    },
                )

                # Turn 1: ambiguous budget -> asks clarification without touching LLM or cart
                r1 = await client.post("/api/chat", json={"message": "between ₹200 and ₹400"})
                assert "ambiguous" in r1.text.lower()
                assert len(llm.calls) == 0
                done1 = json.loads(
                    [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]
                sid = done1["session_id"]

                # Turn 2: strict "below ₹343" sets eff_max=342 -> D0001 (₹343) gets BUDGET_EXCEEDED
                r2 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "order D0001 below ₹343"}
                )
                assert "BUDGET_EXCEEDED" in r2.text
                assert store.chat_sessions[uuid.UUID(sid)]["request_max_total"] == 342

                # Turn 3: inclusive "₹343 tak" sets eff_max=343 -> preview succeeds
                r3 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "preview ₹343 tak"}
                )
                assert "event: preview" in r3.text

                # Turn 4: "make it two" preserves request_max_total=343 -> ₹686 blocked
                r4 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "make it two"}
                )
                assert "BUDGET_EXCEEDED" in r4.text
                assert store.chat_sessions[uuid.UUID(sid)]["request_max_total"] == 343

                # Turn 5: sesame (unsupported) + mungfali (peanut) warns in system context
                await client.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "I have sesame and mungfali allergy"},
                )
                sys_ctx = llm.calls[-1][0][1]["content"]
                assert "UNSUPPORTED ALLERGY WARNING" in sys_ctx
                assert "sesame" in sys_ctx
                assert "peanut" in sys_ctx
    finally:
        mcp_service_factory_var.reset(tok)
