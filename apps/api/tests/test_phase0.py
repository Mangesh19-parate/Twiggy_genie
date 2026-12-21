import json
import uuid

from httpx import ASGITransport, AsyncClient

from app.main import create_app


async def _allow_test_token(raw_token: str) -> uuid.UUID | None:
    if raw_token == "test-token":
        return uuid.UUID("00000000-0000-0000-0000-000000000001")
    return None


async def test_health_and_mcp_tools_list() -> None:
    app = create_app(token_resolver=_allow_test_token)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
            assert "X-Request-ID" in health.headers

            unauth = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == "UNAUTHENTICATED"

            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": "Bearer test-token",
            }
            init_resp = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0.1.0"},
                    },
                },
            )
            assert init_resp.status_code == 200

            list_resp = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert list_resp.status_code == 200
            body = list_resp.text
            if list_resp.headers.get("content-type", "").startswith("text/event-stream"):
                data_lines = [
                    line[6:] for line in body.splitlines() if line.startswith("data: ")
                ]
                payload = json.loads(data_lines[-1])
            else:
                payload = list_resp.json()
            tool_names = [t["name"] for t in payload["result"]["tools"]]
            assert "search_restaurants" in tool_names
