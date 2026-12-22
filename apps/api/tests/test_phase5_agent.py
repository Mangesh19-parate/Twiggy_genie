import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from httpx import ASGITransport, AsyncClient

from app.agent.gate import (
    extract_extra_allergens,
    extract_max_total,
    is_clear_no,
    is_clear_yes,
    is_clear_yes_with_total,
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
        self.chat_sessions[session_id]["pending_confirmation_id"] = confirmation_id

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
    assert extract_max_total("below rs 1,200 please") == 1200
    assert extract_max_total("500 ke andar") == 500
    assert extract_max_total("under 2k") == 2000
    assert extract_max_total("under 1.5k") == 1500
    assert extract_max_total("under 300 that arrives in 30 minutes") == 300
    assert extract_max_total("under 30 minutes") is None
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

                # Turn 5: explicit "yes 3430" places the order
                t5 = await client.post(
                    "/api/chat", json={"session_id": sid, "message": "yes 3430"}
                )
                assert "event: order_placed" in t5.text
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
