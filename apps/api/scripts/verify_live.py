"""Post-deployment live smoke verification for public Vercel + Render + MCP endpoints."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

MANDATORY_MCP_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}
EVAL_PROFILE = {
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 500,
}


async def _timed_req(
    client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
) -> tuple[httpx.Response, int]:
    t0 = time.monotonic()
    resp = await client.request(method, url, **kwargs)
    return resp, int((time.monotonic() - t0) * 1000)


def _tool_json(result: Any) -> dict[str, Any]:
    assert not result.is_error, result
    assert result.content, "Empty MCP tool response"
    return json.loads(result.content[0].text)


async def verify_live(web_url: str, api_url: str, mcp_url: str) -> None:
    web = web_url.rstrip("/")
    api = api_url.rstrip("/")
    mcp = mcp_url.rstrip("/")
    email = f"live-smoke-{uuid.uuid4().hex[:8]}@example.com"
    password = f"Smoke-{uuid.uuid4().hex}"

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        r_health, lat = await _timed_req(client, "GET", f"{api}/health")
        assert r_health.status_code == 200 and r_health.json() == {"status": "ok"}, r_health.text
        print(f"GET {api}/health -> {r_health.status_code} ({lat}ms)")

        r_ready, lat = await _timed_req(client, "GET", f"{api}/ready")
        assert r_ready.status_code == 200 and r_ready.json().get("status") == "ready", r_ready.text
        print(f"GET {api}/ready -> {r_ready.status_code} ({lat}ms) {r_ready.json()['checks']}")

        r_signup, lat = await _timed_req(
            client,
            "POST",
            f"{web}/api/auth/signup",
            json={
                "email": email,
                "password": password,
                "diet": "veg",
                "allergens": ["peanut"],
                "city": "Bengaluru",
                "address": "Indiranagar",
                "default_budget": 500,
            },
        )
        assert r_signup.status_code in {200, 201}, r_signup.text
        print(f"POST {web}/api/auth/signup -> {r_signup.status_code} ({lat}ms)")

        r_login, lat = await _timed_req(
            client,
            "POST",
            f"{web}/api/auth/login",
            json={"email": email, "password": password},
        )
        assert r_login.status_code == 200, r_login.text
        print(f"POST {web}/api/auth/login -> {r_login.status_code} ({lat}ms)")

        r_profile, lat = await _timed_req(client, "GET", f"{web}/api/profile")
        assert r_profile.status_code == 200, r_profile.text
        prof = r_profile.json()
        assert prof.get("city") == "Bengaluru" and "peanut" in (prof.get("allergens") or []), prof
        print(f"GET {web}/api/profile -> {r_profile.status_code} ({lat}ms)")

        r_tok, lat = await _timed_req(
            client,
            "POST",
            f"{api}/api/eval/token",
            json=EVAL_PROFILE,
        )
        assert r_tok.status_code == 200 and r_tok.json().get("token"), r_tok.text
        token = str(r_tok.json()["token"])
        print(f"POST {api}/api/eval/token -> {r_tok.status_code} ({lat}ms)")

        r_unauth, lat = await _timed_req(
            client,
            "POST",
            mcp,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_unauth.status_code == 401, r_unauth.text
        print(f"POST {mcp} (unauthenticated) -> {r_unauth.status_code} ({lat}ms)")

    async with httpx.AsyncClient(
        timeout=30.0,
        headers={"Authorization": f"Bearer {token}"},
    ) as sdk_http:
        async with streamable_http_client(
            mcp, http_client=sdk_http  # type: ignore[arg-type]
        ) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                t0 = time.monotonic()
                init = await session.initialize()
                assert init.server_info.name
                print(f"MCP initialize -> OK ({int((time.monotonic() - t0) * 1000)}ms)")

                t0 = time.monotonic()
                listed = await session.list_tools()
                names = {t.name for t in listed.tools}
                missing = sorted(MANDATORY_MCP_TOOLS - names)
                assert not missing, f"Missing mandatory MCP tools: {missing}"
                for tool in listed.tools:
                    assert isinstance(tool.input_schema, dict), tool
                    assert isinstance(
                        tool.output_schema, dict
                    ), f"Missing outputSchema: {tool.name}"
                print(
                    f"MCP tools/list -> {len(listed.tools)} tools, schemas valid "
                    f"({int((time.monotonic() - t0) * 1000)}ms)"
                )

                search_data = _tool_json(
                    await session.call_tool(
                        "search_restaurants",
                        {"veg_only": True, "max_price": 500, "limit": 3},
                    )
                )
                rest = search_data["restaurants"][0]
                dish_id = rest["matching_dishes"][0]["id"]

                menu_data = _tool_json(
                    await session.call_tool("get_menu", {"restaurant_id": rest["id"]})
                )
                assert menu_data["restaurant"]["id"] == rest["id"]

                add_data = _tool_json(
                    await session.call_tool("add_to_cart", {"dish_id": dish_id, "quantity": 1})
                )
                assert add_data["items"][0]["dish_id"] == dish_id

                view_data = _tool_json(await session.call_tool("view_cart", {}))
                assert view_data["items"][0]["dish_id"] == dish_id

                preview = _tool_json(await session.call_tool("preview_order", {}))
                placed = _tool_json(
                    await session.call_tool(
                        "place_order",
                        {
                            "confirmation_id": preview["confirmation_id"],
                            "confirm_high_value": bool(preview.get("needs_high_value_ack")),
                            "confirm_over_budget": bool(preview.get("needs_budget_ack")),
                        },
                    )
                )
                order_id = placed["order_id"]

                tracked = _tool_json(
                    await session.call_tool("track_order", {"order_id": order_id})
                )
                assert tracked["order_id"] == order_id

                cancelled = _tool_json(
                    await session.call_tool("cancel_order", {"order_id": order_id})
                )
                assert cancelled["status"] == "CANCELLED"
                print(
                    "MCP tools/call lifecycle (search -> get_menu -> add -> "
                    "view_cart -> preview -> place -> track -> cancel) -> OK"
                )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-url", required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--mcp-url", default=None)
    args = parser.parse_args()
    mcp_url = args.mcp_url or f"{args.api_url.rstrip('/')}/mcp"
    asyncio.run(verify_live(args.web_url, args.api_url, mcp_url))
    return 0


if __name__ == "__main__":
    sys.exit(main())
