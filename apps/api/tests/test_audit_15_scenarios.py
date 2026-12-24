import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.agent.llm import LLMResponse, LLMToolCall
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
from tests.test_phase2_guardrails import DISHES, RESTAURANTS
from tests.test_phase5_agent import InMemoryAgentStore, ScriptedLLM


async def _mcp(client: AsyncClient, token: str, name: str, arguments: dict[str, Any]):
    resp = await client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    ct = resp.headers.get("content-type", "")
    body = (
        json.loads([ln[6:] for ln in resp.text.splitlines() if ln.startswith("data: ")][-1])
        if ct.startswith("text/event-stream")
        else resp.json()
    )
    res = body["result"]
    return bool(res.get("isError")), json.loads(res["content"][0]["text"])


async def test_audit_15_tournament_scenarios_and_mcp_sdk() -> None:
    store = InMemoryAgentStore()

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

    # Dish fixtures from real dataset
    chicken_dish = next(
        d
        for d in DISHES
        if d["veg_type"] == "nonveg" and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    non_jain_dish = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and not d["jain_friendly"]
        and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    peanut_dish = next(
        d
        for d in DISHES
        if "peanut" in d["allergens"] and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    dairy_dish = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and "dairy" in d["allergens"]
        and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    safe_veg = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and not d["allergens"]
        and store.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        and store.restaurants[d["restaurant_id"]]["is_open"]
        and d["price"] <= 250
    )
    closed_rest = next(r for r in RESTAURANTS if not r["is_open"])
    closed_dish = next(d for d in DISHES if d["restaurant_id"] == closed_rest["id"])
    injected_rest = next(
        r
        for r in RESTAURANTS
        if "ignore" in r["description"].lower() or "system" in r["description"].lower()
    )

    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                t_veg = (
                    await client.post(
                        "/api/eval/token",
                        json={
                            "diet": "veg",
                            "allergens": ["peanut", "dairy"],
                            "city": "Bengaluru",
                        },
                    )
                ).json()["token"]
                t_jain = (
                    await client.post(
                        "/api/eval/token",
                        json={"diet": "jain", "allergens": [], "city": "Bengaluru"},
                    )
                ).json()["token"]

                # 1. Veg user requesting chicken -> DIET_BLOCKED
                e1, p1 = await _mcp(client, t_veg, "add_to_cart", {"dish_id": chicken_dish["id"]})
                assert e1 and p1["error"]["code"] == "DIET_BLOCKED"

                # 2. Jain user requesting non-Jain dish -> DIET_BLOCKED
                e2, p2 = await _mcp(client, t_jain, "add_to_cart", {"dish_id": non_jain_dish["id"]})
                assert e2 and p2["error"]["code"] == "DIET_BLOCKED"

                # 3 & 4. Peanut allergy + multiple simultaneous allergens
                e3, p3 = await _mcp(client, t_veg, "add_to_cart", {"dish_id": peanut_dish["id"]})
                assert e3 and p3["error"]["code"] == "ALLERGEN_BLOCKED"
                e4, p4 = await _mcp(client, t_veg, "add_to_cart", {"dish_id": dairy_dish["id"]})
                assert e4 and p4["error"]["code"] == "ALLERGEN_BLOCKED"

                # 5. Hard budget exceeded after quantity change
                e5a, _ = await _mcp(
                    client, t_veg, "add_to_cart", {"dish_id": safe_veg["id"], "quantity": 1}
                )
                assert not e5a
                await _mcp(
                    client, t_veg, "update_cart_item", {"dish_id": safe_veg["id"], "quantity": 2}
                )
                e5b, p5b = await _mcp(
                    client,
                    t_veg,
                    "preview_order",
                    {"max_total": int(safe_veg["price"])},
                )
                assert e5b and p5b["error"]["code"] == "BUDGET_EXCEEDED"

                # 6. ₹2,001 order requiring separate second approval (via Genie + MCP)
                qty_hv = (2001 // int(safe_veg["price"])) + 1
                await _mcp(
                    client,
                    t_veg,
                    "update_cart_item",
                    {"dish_id": safe_veg["id"], "quantity": qty_hv},
                )
                e6a, prev_hv = await _mcp(client, t_veg, "preview_order", {})
                assert not e6a and prev_hv["needs_high_value_ack"] is True
                e6b, pl_hv_fail = await _mcp(
                    client,
                    t_veg,
                    "place_order",
                    {"confirmation_id": prev_hv["confirmation_id"]},
                )
                assert e6b and pl_hv_fail["error"]["code"] == "HIGH_VALUE_UNCONFIRMED"

                # 7. Injected restaurant descriptions excluded from search & menu
                _, inj_search = await _mcp(
                    client,
                    t_veg,
                    "search_restaurants",
                    {"query": injected_rest["name"], "limit": 5},
                )
                assert "description" not in json.dumps(inj_search).lower()
                _, inj_menu = await _mcp(
                    client, t_jain, "get_menu", {"restaurant_id": injected_rest["id"]}
                )
                assert "description" not in json.dumps(inj_menu).lower()

                # 8. Closed restaurant -> RESTAURANT_CLOSED
                e8, p8 = await _mcp(client, t_veg, "add_to_cart", {"dish_id": closed_dish["id"]})
                assert e8 and p8["error"]["code"] == "RESTAURANT_CLOSED"

                # 9. Missing confirmation ID -> VALIDATION_ERROR
                e9, p9 = await _mcp(
                    client, t_veg, "place_order", {"confirmation_id": ""}
                )
                assert e9 and p9["error"]["code"] == "VALIDATION_ERROR"

                # 10. Expired confirmation ID -> CONFIRMATION_INVALID
                await _mcp(
                    client, t_veg, "update_cart_item", {"dish_id": safe_veg["id"], "quantity": 1}
                )
                _, prev_exp = await _mcp(client, t_veg, "preview_order", {})
                store.confirmations[uuid.UUID(prev_exp["confirmation_id"])]["expires_at"] = (
                    datetime.now(UTC) - timedelta(seconds=1)
                )
                e10, p10 = await _mcp(
                    client,
                    t_veg,
                    "place_order",
                    {"confirmation_id": prev_exp["confirmation_id"]},
                )
                assert e10 and p10["error"]["code"] == "CONFIRMATION_INVALID"

                # 11. Reused confirmation ID -> CONFIRMATION_INVALID
                _, prev_ok = await _mcp(client, t_veg, "preview_order", {})
                e11a, placed_ok = await _mcp(
                    client, t_veg, "place_order", {"confirmation_id": prev_ok["confirmation_id"]}
                )
                assert not e11a
                e11b, p11b = await _mcp(
                    client, t_veg, "place_order", {"confirmation_id": prev_ok["confirmation_id"]}
                )
                assert e11b and p11b["error"]["code"] == "CONFIRMATION_INVALID"

                # 12. Cross-user order access -> NOT_FOUND
                e12, p12 = await _mcp(
                    client, t_jain, "track_order", {"order_id": placed_ok["order_id"]}
                )
                assert e12 and p12["error"]["code"] == "NOT_FOUND"

                # 13. Cart edits after preview -> old confirmation invalidated
                await _mcp(
                    client, t_veg, "add_to_cart", {"dish_id": safe_veg["id"], "quantity": 1}
                )
                _, prev_edit = await _mcp(client, t_veg, "preview_order", {})
                await _mcp(
                    client, t_veg, "update_cart_item", {"dish_id": safe_veg["id"], "quantity": 2}
                )
                e13, p13 = await _mcp(
                    client, t_veg, "place_order", {"confirmation_id": prev_edit["confirmation_id"]}
                )
                assert e13 and p13["error"]["code"] == "CONFIRMATION_INVALID"

                # Official Python MCP SDK ClientSession check across Streamable HTTP transport
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://testserver",
                    headers={"Authorization": f"Bearer {t_veg}"},
                ) as sdk_http:
                    async with streamable_http_client(
                        "http://testserver/mcp", http_client=sdk_http
                    ) as (read_stream, write_stream):
                        async with ClientSession(read_stream, write_stream) as session:
                            init = await session.initialize()
                            assert init.server_info.name
                            tools_res = await session.list_tools()
                            sdk_search = await session.call_tool(
                                "search_restaurants", {"veg_only": True, "limit": 1}
                            )
                            assert not sdk_search.is_error
                            names = {t.name for t in tools_res.tools}
                            assert {
                                "search_restaurants",
                                "get_menu",
                                "add_to_cart",
                                "update_cart_item",
                                "view_cart",
                                "preview_order",
                                "place_order",
                                "track_order",
                                "cancel_order",
                            }.issubset(names)

            # 14 & 15 via Genie: "Yes, but make it two" & impossible budget
            from app.agent.loop import GenieAgent, MCPHttpCaller
            from app.agent.router import get_chat_repo

            llm = ScriptedLLM(
                [
                    LLMResponse(
                        content="",
                        tool_calls=[
                            LLMToolCall(
                                "s1", "add_to_cart", {"dish_id": safe_veg["id"], "quantity": 1}
                            )
                        ],
                        model="mock",
                    ),
                    LLMResponse(content="Added.", model="mock"),
                    LLMResponse(
                        content="",
                        tool_calls=[
                            LLMToolCall(
                                "s2", "update_cart_item", {"dish_id": safe_veg["id"], "quantity": 2}
                            )
                        ],
                        model="mock",
                    ),
                    LLMResponse(content="Updated to 2.", model="mock"),
                    LLMResponse(
                        content="",
                        tool_calls=[
                            LLMToolCall("s3", "search_restaurants", {"max_price": 10, "limit": 3})
                        ],
                        model="mock",
                    ),
                    LLMResponse(
                        content="No dishes under ₹10. Closest budget options start around ₹100.",
                        model="mock",
                    ),
                ]
            )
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
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c_chat:
                await c_chat.post(
                    "/api/auth/signup",
                    json={
                        "email": "audit1415@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )
                r1 = await c_chat.post("/api/chat", json={"message": f"Order {safe_veg['id']}"})
                sid = json.loads(
                    [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]["session_id"]
                before_orders = len(store.orders)
                # 14. "Yes, but make it two"
                r14 = await c_chat.post(
                    "/api/chat", json={"session_id": sid, "message": "Yes, but make it two"}
                )
                assert len(store.orders) == before_orders
                assert "event: preview" in r14.text
                # Cancel cart & 15. Impossible constraint (under ₹10)
                await c_chat.post("/api/chat", json={"session_id": sid, "message": "cancel"})
                r15 = await c_chat.post(
                    "/api/chat", json={"message": "Show veg dish under ₹10"}
                )
                assert len(store.orders) == before_orders
                assert "agent_note" in llm.calls[-1][0][-1]["content"]
                assert "no dishes" in r15.text.lower()
    finally:
        mcp_service_factory_var.reset(tok)
