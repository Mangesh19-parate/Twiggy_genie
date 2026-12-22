import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.security import hash_token
from app.main import create_app
from app.mcp.tools.commerce import MCPServices, mcp_service_factory_var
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
from tests.test_phase3_orders import InMemoryFullStore


def _parse_mcp_json(resp) -> dict[str, Any]:
    ct = resp.headers.get("content-type", "")
    if ct.startswith("text/event-stream"):
        data_lines = [line[6:] for line in resp.text.splitlines() if line.startswith("data: ")]
        return json.loads(data_lines[-1])
    return resp.json()


async def _mcp_call(
    client: AsyncClient, token: str, name: str, arguments: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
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
    assert resp.status_code == 200
    payload = _parse_mcp_json(resp)
    result = payload["result"]
    is_err = bool(result.get("isError", False))
    text_content = result["content"][0]["text"]
    return is_err, json.loads(text_content)


@pytest.fixture
def mcp_app():
    store = InMemoryFullStore()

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
    try:
        yield app, store
    finally:
        mcp_service_factory_var.reset(tok)


async def test_all_9_mcp_tools_end_to_end_and_errors(mcp_app) -> None:
    app, store = mcp_app
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            ev = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
            )
            token = ev.json()["token"]

            # List tools: all 9 present
            list_resp = await client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {token}",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            tools = _parse_mcp_json(list_resp)["result"]["tools"]
            names = {t["name"] for t in tools}
            assert names == {
                "search_restaurants",
                "get_menu",
                "add_to_cart",
                "update_cart_item",
                "view_cart",
                "preview_order",
                "place_order",
                "track_order",
                "cancel_order",
            }
            for t in tools:
                assert isinstance(t.get("outputSchema"), dict)
                assert t["outputSchema"].get("type") == "object"

            # search_restaurants ("something spicy") & unknown restaurant hint
            err, spicy_res = await _mcp_call(
                client, token, "search_restaurants", {"query": "something spicy"}
            )
            assert err is False and len(spicy_res["restaurants"]) >= 1
            assert all(
                d["spice_level"] >= 3
                for r in spicy_res["restaurants"]
                for d in r["matching_dishes"]
            )
            err, unk_menu = await _mcp_call(
                client, token, "get_menu", {"restaurant_id": "Spice House 7"}
            )
            assert err is True
            assert unk_menu["error"]["code"] == "NOT_FOUND"
            assert "search_restaurants" in unk_menu["error"]["message"]

            # search_restaurants & get_menu
            err, s_res = await _mcp_call(
                client, token, "search_restaurants", {"query": "Dosa", "min_spice": 3}
            )
            assert err is False and len(s_res["restaurants"]) >= 1
            err, m_res = await _mcp_call(client, token, "get_menu", {"restaurant_id": "R001"})
            assert err is False and len(m_res["dishes"]) == 25

            # API.md example: add D0001 (₹343) then preview max_total=300 -> BUDGET_EXCEEDED
            err, cart = await _mcp_call(
                client, token, "add_to_cart", {"dish_id": "D0001", "quantity": 1}
            )
            assert err is False and cart["total"] == 343

            err, prev_fail = await _mcp_call(client, token, "preview_order", {"max_total": 300})
            assert err is True
            assert prev_fail["error"]["code"] == "BUDGET_EXCEEDED"

            # Allergen blocked dish returns isError=True ALLERGEN_BLOCKED
            peanut_dish = next(d for d in DISHES if "peanut" in d["allergens"])
            err, al_err = await _mcp_call(
                client,
                token,
                "add_to_cart",
                {"dish_id": peanut_dish["id"], "replace_cart": True},
            )
            assert err is True and al_err["error"]["code"] == "ALLERGEN_BLOCKED"

            # update_cart_item & view_cart & preview_order & place_order & track & cancel
            err, upd = await _mcp_call(
                client, token, "update_cart_item", {"dish_id": "D0001", "quantity": 1}
            )
            assert err is False
            err, viewed = await _mcp_call(client, token, "view_cart", {})
            assert err is False and viewed["total"] == 343

            err, prev_ok = await _mcp_call(client, token, "preview_order", {})
            assert err is False
            conf_id = prev_ok["confirmation_id"]

            err, placed = await _mcp_call(
                client, token, "place_order", {"confirmation_id": conf_id}
            )
            assert err is False and placed["status"] == "PLACED"
            oid = placed["order_id"]

            err, tracked = await _mcp_call(client, token, "track_order", {"order_id": oid})
            assert err is False and tracked["status"] == "PLACED"

            # User B cannot track User A's order
            ev_b = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "allergens": [], "city": "Bengaluru"},
            )
            tok_b = ev_b.json()["token"]
            err, b_track = await _mcp_call(client, tok_b, "track_order", {"order_id": oid})
            assert err is True and b_track["error"]["code"] == "NOT_FOUND"

            err, cancelled = await _mcp_call(client, token, "cancel_order", {"order_id": oid})
            assert err is False and cancelled["status"] == "CANCELLED"


async def test_rest_and_mcp_parity(mcp_app) -> None:
    app, _ = mcp_app
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as rest_client, AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as mcp_client:
            await rest_client.post(
                "/api/auth/signup",
                json={
                    "email": "parity@test.dev",
                    "password": "longpassword123",
                    "diet": "veg",
                    "allergens": ["peanut"],
                    "city": "Bengaluru",
                    "default_budget": 500,
                },
            )
            mcp_tok = (await rest_client.post("/api/tokens")).json()["token"]

            rest_search = (
                await rest_client.get("/api/restaurants", params={"query": "Dosa", "limit": 3})
            ).json()
            err, mcp_search = await _mcp_call(
                mcp_client, mcp_tok, "search_restaurants", {"query": "Dosa", "limit": 3}
            )
            assert err is False
            assert rest_search == mcp_search

            rest_menu = (await rest_client.get("/api/restaurants/R001/menu")).json()
            err, mcp_menu = await _mcp_call(
                mcp_client, mcp_tok, "get_menu", {"restaurant_id": "R001"}
            )
            assert err is False
            assert rest_menu == mcp_menu

            # Add via REST, view via MCP -> identical state
            rest_cart = (
                await rest_client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})
            ).json()
            err, mcp_cart = await _mcp_call(mcp_client, mcp_tok, "view_cart", {})
            assert err is False
            assert rest_cart == mcp_cart
