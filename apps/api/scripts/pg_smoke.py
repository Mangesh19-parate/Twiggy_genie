"""Postgres integration smoke check for CI: migrate + seed + MCP order + concurrency + cap."""

import asyncio
import json
import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.db import get_engine  # noqa: E402
from app.main import app  # noqa: E402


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
