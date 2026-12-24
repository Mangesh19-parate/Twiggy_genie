"""Post-deployment live smoke verification for public Vercel + Render + MCP endpoints."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from typing import Any

import httpx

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


def _parse_mcp_json(resp: httpx.Response) -> dict[str, Any]:
    ct = resp.headers.get("content-type", "")
    if ct.startswith("text/event-stream"):
        lines = [ln[6:] for ln in resp.text.splitlines() if ln.startswith("data: ")]
        return json.loads(lines[-1])
    return resp.json()


async def _mcp_call(
    client: httpx.AsyncClient,
    mcp_url: str,
    token: str,
    method: str,
    params: dict[str, Any],
    req_id: int,
) -> tuple[int, dict[str, Any]]:
    resp = await client.post(
        mcp_url,
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
    )
    return resp.status_code, _parse_mcp_json(resp)


async def verify_live(web_url: str, api_url: str, mcp_url: str) -> None:
    web = web_url.rstrip("/")
    api = api_url.rstrip("/")
    mcp = mcp_url.rstrip("/")
    email = f"live-smoke-{uuid.uuid4().hex[:8]}@example.com"
    password = f"Smoke-{uuid.uuid4().hex}"

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        r_health = await client.get(f"{api}/health")
        assert r_health.status_code == 200 and r_health.json() == {"status": "ok"}, r_health.text
        print(f"GET {api}/health -> {r_health.status_code}")

        r_signup = await client.post(
            f"{web}/api/auth/signup",
            json={
                "email": email,
                "password": password,
                "diet": "veg",
                "allergens": [],
                "city": "Bengaluru",
                "address": "Indiranagar",
            },
        )
        assert r_signup.status_code in {200, 201}, r_signup.text
        print(f"POST {web}/api/auth/signup -> {r_signup.status_code}")

        r_login = await client.post(
            f"{web}/api/auth/login",
            json={"email": email, "password": password},
        )
        assert r_login.status_code == 200, r_login.text
        print(f"POST {web}/api/auth/login -> {r_login.status_code}")

        r_profile = await client.get(f"{web}/api/profile")
        assert r_profile.status_code == 200, r_profile.text
        print(f"GET {web}/api/profile -> {r_profile.status_code}")

        r_tok = await client.post(
            f"{api}/api/eval/token",
            json={"email": email, "password": password},
        )
        assert r_tok.status_code == 200 and r_tok.json().get("token"), r_tok.text
        token = str(r_tok.json()["token"])
        print(f"POST {api}/api/eval/token -> {r_tok.status_code}")

        st_init, init_body = await _mcp_call(
            client,
            mcp,
            token,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "live-verify", "version": "1.0.0"},
            },
            1,
        )
        assert st_init == 200 and "result" in init_body, init_body
        print(f"MCP initialize -> {st_init}")

        st_list, list_body = await _mcp_call(client, mcp, token, "tools/list", {}, 2)
        assert st_list == 200, list_body
        tools = list_body["result"]["tools"]
        names = {t["name"] for t in tools}
        missing = sorted(MANDATORY_MCP_TOOLS - names)
        assert not missing, f"Missing mandatory MCP tools: {missing}"
        for tool in tools:
            assert isinstance(tool.get("inputSchema"), dict), tool
        print(f"MCP tools/list -> {st_list} ({len(tools)} tools, schemas valid)")

        st_s, search_body = await _mcp_call(
            client,
            mcp,
            token,
            "tools/call",
            {"name": "search_restaurants", "arguments": {"veg_only": True, "limit": 3}},
            3,
        )
        assert st_s == 200 and not search_body["result"].get("isError"), search_body
        search_data = json.loads(search_body["result"]["content"][0]["text"])
        dish_id = search_data["restaurants"][0]["matching_dishes"][0]["id"]

        _, add_body = await _mcp_call(
            client,
            mcp,
            token,
            "tools/call",
            {"name": "add_to_cart", "arguments": {"dish_id": dish_id, "quantity": 1}},
            4,
        )
        assert not add_body["result"].get("isError"), add_body

        _, prev_body = await _mcp_call(
            client, mcp, token, "tools/call", {"name": "preview_order", "arguments": {}}, 5
        )
        assert not prev_body["result"].get("isError"), prev_body
        preview = json.loads(prev_body["result"]["content"][0]["text"])

        _, place_body = await _mcp_call(
            client,
            mcp,
            token,
            "tools/call",
            {
                "name": "place_order",
                "arguments": {
                    "confirmation_id": preview["confirmation_id"],
                    "confirm_high_value": bool(preview.get("needs_high_value_ack")),
                    "confirm_over_budget": bool(preview.get("needs_budget_ack")),
                },
            },
            6,
        )
        assert not place_body["result"].get("isError"), place_body
        placed = json.loads(place_body["result"]["content"][0]["text"])
        order_id = placed["order_id"]

        _, track_body = await _mcp_call(
            client,
            mcp,
            token,
            "tools/call",
            {"name": "track_order", "arguments": {"order_id": order_id}},
            7,
        )
        assert not track_body["result"].get("isError"), track_body

        _, cancel_body = await _mcp_call(
            client,
            mcp,
            token,
            "tools/call",
            {"name": "cancel_order", "arguments": {"order_id": order_id}},
            8,
        )
        assert not cancel_body["result"].get("isError"), cancel_body
        print(
            "MCP tools/call lifecycle "
            "(search -> add -> preview -> place -> track -> cancel) -> OK"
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
