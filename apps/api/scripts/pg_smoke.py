"""Postgres integration smoke check for CI: migrate + seed + MCP order + concurrency + cap."""

import asyncio
import json
import sys
import uuid
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.agent.llm import LLMResponse, LLMToolCall  # noqa: E402
from app.agent.loop import GenieAgent, MCPHttpCaller  # noqa: E402
from app.agent.memory import ChatRepo  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.db import get_engine, get_sessionmaker  # noqa: E402
from app.guardrails.vocabulary import CITY_CENTROIDS  # noqa: E402
from app.main import app  # noqa: E402
from app.modules.auth.repo import AuthRepo  # noqa: E402
from app.modules.auth.service import AuthService  # noqa: E402
from app.modules.cart.repo import CartRepo  # noqa: E402
from app.modules.catalog.repo import CatalogRepo  # noqa: E402
from app.modules.orders.repo import OrderRepo  # noqa: E402
from app.modules.profile.repo import ProfileRepo  # noqa: E402


async def _mcp_call(client: AsyncClient, token: str, method: str, params: dict) -> dict:
    resp = await client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert resp.status_code == 200, resp.text
    ct = resp.headers.get("content-type", "")
    if ct.startswith("text/event-stream"):
        lines = [ln[6:] for ln in resp.text.splitlines() if ln.startswith("data: ")]
        return json.loads(lines[-1])
    return resp.json()


async def main() -> None:
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # 1. Eval token + MCP tools/list outputSchema
            ev = await client.post(
                "/api/eval/token",
                json={
                    "diet": "veg",
                    "allergens": ["peanut"],
                    "city": "Bangalore",
                    "budget": 500,
                },
            )
            assert ev.status_code == 200, ev.text
            token = ev.json()["token"]

            listed = await _mcp_call(client, token, "tools/list", {})
            for tool in listed["result"]["tools"]:
                assert "outputSchema" in tool, f"Missing outputSchema on {tool['name']}"

            # 2. 5 parallel add_to_cart calls must sum to 5
            adds = await asyncio.gather(
                *[
                    _mcp_call(
                        client,
                        token,
                        "tools/call",
                        {"name": "add_to_cart", "arguments": {"dish_id": "D0001", "quantity": 1}},
                    )
                    for _ in range(5)
                ]
            )
            assert all(not r["result"].get("isError") for r in adds)
            viewed = await _mcp_call(
                client, token, "tools/call", {"name": "view_cart", "arguments": {}}
            )
            cart_data = json.loads(viewed["result"]["content"][0]["text"])
            assert cart_data["items"][0]["quantity"] == 5, cart_data

            # Reset to 1, preview, place, track
            await _mcp_call(
                client,
                token,
                "tools/call",
                {"name": "update_cart_item", "arguments": {"dish_id": "D0001", "quantity": 1}},
            )
            prev = await _mcp_call(
                client, token, "tools/call", {"name": "preview_order", "arguments": {}}
            )
            prev_data = json.loads(prev["result"]["content"][0]["text"])
            placed = await _mcp_call(
                client,
                token,
                "tools/call",
                {
                    "name": "place_order",
                    "arguments": {"confirmation_id": prev_data["confirmation_id"]},
                },
            )
            placed_data = json.loads(placed["result"]["content"][0]["text"])
            assert placed_data["status"] == "PLACED"

            # 2b. High-value (₹3,430) two-step confirmation state machine against Postgres
            class _HVSmokeLLM:
                def __init__(self) -> None:
                    self._resps = [
                        LLMResponse(
                            content="",
                            tool_calls=[
                                LLMToolCall(
                                    "a1", "add_to_cart", {"dish_id": "D0001", "quantity": 10}
                                )
                            ],
                            model="pg-smoke",
                        ),
                        LLMResponse(
                            content="",
                            tool_calls=[LLMToolCall("p1", "preview_order", {})],
                            model="pg-smoke",
                        ),
                        LLMResponse(content="Preview ₹3430 ready.", model="pg-smoke"),
                    ]

                async def complete(self, messages, tools, model_override=None):
                    return self._resps.pop(0)

            async with get_sessionmaker()() as db:
                auth_repo = AuthRepo(db)
                profile_repo = ProfileRepo(db)
                chat_repo = ChatRepo(db)
                order_repo = OrderRepo(db)
                hv_uid = await auth_repo.create_user(
                    f"hv-smoke-{uuid.uuid4().hex[:8]}@eval.local", None, True
                )
                lat, lng = CITY_CENTROIDS["Bengaluru"]
                await profile_repo.upsert_profile(
                    hv_uid, "veg", [], "Bengaluru", "Bengaluru Centroid", lat, lng, None
                )
                await auth_repo.commit()

                agent = GenieAgent(
                    chat_repo=chat_repo,
                    auth_service=AuthService(auth_repo, profile_repo),
                    llm=_HVSmokeLLM(),
                    mcp_caller=MCPHttpCaller(
                        mcp_url="http://testserver/mcp",
                        client_factory=lambda: AsyncClient(
                            transport=ASGITransport(app=app), base_url="http://testserver"
                        ),
                    ),
                    order_repo=order_repo,
                    profile_repo=profile_repo,
                    cart_repo=CartRepo(db),
                    catalog_repo=CatalogRepo(db),
                )
                t1 = await agent.run_turn(hv_uid, "order 10 D0001")
                sid = uuid.UUID(t1["session_id"])
                sess1 = await chat_repo.get_or_create_session(hv_uid, sid)
                assert sess1["confirmation_stage"] == "PREVIEW_READY"
                assert sess1["pending_confirmation_id"] is not None
                assert sess1["pending_cart_version"] is not None
                conf1 = await order_repo.get_confirmation(sess1["pending_confirmation_id"], hv_uid)
                assert conf1 is not None and sess1["pending_cart_version"] == conf1["cart_version"]

                # First message with exact total must NOT place order
                t2 = await agent.run_turn(hv_uid, "yes 3430", session_id=sid)
                assert not any(ev == "order_placed" for ev, _ in t2["events"])
                assert len(await order_repo.list_user_orders(hv_uid)) == 0
                sess2 = await chat_repo.get_or_create_session(hv_uid, sid)
                assert sess2["confirmation_stage"] == "AWAITING_SECOND_CONFIRMATION"

                # Second message with exact total places order
                t3 = await agent.run_turn(hv_uid, "yes 3430", session_id=sid)
                assert any(ev == "order_placed" for ev, _ in t3["events"])
                assert len(await order_repo.list_user_orders(hv_uid)) == 1
                sess3 = await chat_repo.get_or_create_session(hv_uid, sid)
                assert sess3["confirmation_stage"] == "PLACED"
                assert sess3["pending_confirmation_id"] is None

            # 3. Eval user cap with existing orders must not 500
            old_cap = get_settings().eval_user_cap
            get_settings().eval_user_cap = 2
            try:
                for _ in range(4):
                    r = await client.post(
                        "/api/eval/token",
                        json={"diet": "veg", "allergens": [], "city": "Bengaluru"},
                    )
                    assert r.status_code == 200, r.text
            finally:
                get_settings().eval_user_cap = old_cap

    await get_engine().dispose()
    print("Postgres smoke check passed.")


if __name__ == "__main__":
    asyncio.run(main())
