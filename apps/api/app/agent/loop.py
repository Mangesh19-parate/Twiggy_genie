import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol

import httpx

from app.agent.gate import (
    extract_extra_allergens,
    extract_max_total,
    is_clear_no,
    is_clear_yes,
    is_clear_yes_with_total,
)
from app.agent.llm import LLMClientProto
from app.agent.memory import ChatRepoProto
from app.agent.prompts import SYSTEM_PROMPT, build_context_note
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import request_id_var
from app.guardrails.rules import check_dish_allowed

MAX_TOOL_CALLS_PER_TURN = 8

AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_restaurants",
            "description": "Search restaurants in the user's city filtered by diet and allergens.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": ["string", "null"]},
                    "cuisine": {"type": ["string", "null"]},
                    "veg_only": {"type": ["boolean", "null"]},
                    "max_price": {"type": ["integer", "null"]},
                    "min_rating": {"type": ["number", "null"]},
                    "max_eta_minutes": {"type": ["integer", "null"]},
                    "min_spice": {"type": ["integer", "null"]},
                    "limit": {"type": ["integer", "null"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_menu",
            "description": "Get full menu of a restaurant with allowed/blocked flags.",
            "parameters": {
                "type": "object",
                "properties": {"restaurant_id": {"type": "string"}},
                "required": ["restaurant_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_to_cart",
            "description": "Add a dish to the active cart (increments quantity).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dish_id": {"type": "string"},
                    "quantity": {"type": ["integer", "null"]},
                    "extra_allergens": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                    },
                    "replace_cart": {"type": ["boolean", "null"]},
                },
                "required": ["dish_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_cart_item",
            "description": "Set exact quantity for a cart item (0 removes).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dish_id": {"type": "string"},
                    "quantity": {"type": "integer"},
                },
                "required": ["dish_id", "quantity"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_cart",
            "description": "View the active cart, total, ETA, and warnings.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "preview_order",
            "description": "Preview the active cart and create a pending order confirmation.",
            "parameters": {
                "type": "object",
                "properties": {"max_total": {"type": ["integer", "null"]}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "track_order",
            "description": "Track an existing order status and timeline.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_order",
            "description": "Cancel an order in PLACED or ACCEPTED stage.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
]

ALLOWED_LLM_TOOLS = frozenset(t["function"]["name"] for t in AGENT_TOOLS)


class MCPCallerProto(Protocol):
    async def call_tool(
        self, agent_token: str, name: str, arguments: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]: ...


class MCPHttpCaller:
    """Calls /mcp over Streamable HTTP with an agent bearer token."""

    def __init__(
        self,
        mcp_url: str | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.mcp_url = mcp_url or get_settings().mcp_url
        self.client_factory = client_factory

    async def call_tool(
        self, agent_token: str, name: str, arguments: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {agent_token}",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        cm = (
            self.client_factory()
            if self.client_factory
            else httpx.AsyncClient(timeout=30.0)
        )
        async with cm as client:
            resp = await client.post(self.mcp_url, headers=headers, json=payload)
        if resp.status_code != 200:
            raise AppError(
                "MCP_ERROR",
                f"MCP tool call failed with HTTP {resp.status_code}.",
                status_code=502,
            )
        ct = resp.headers.get("content-type", "")
        if ct.startswith("text/event-stream"):
            lines = [ln[6:] for ln in resp.text.splitlines() if ln.startswith("data: ")]
            body = json.loads(lines[-1])
        else:
            body = resp.json()
        result = body.get("result", {})
        is_err = bool(result.get("isError", False))
        content = result.get("content") or []
        text_val = content[0].get("text", "{}") if content else "{}"
        try:
            parsed = json.loads(text_val)
        except json.JSONDecodeError:
            parsed = {"error": {"code": "MCP_ERROR", "message": text_val, "details": {}}}
        return is_err, parsed


class AuthMintProto(Protocol):
    async def create_agent_token(self, user_id: uuid.UUID) -> str: ...


class OrderLookupProto(Protocol):
    async def get_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None: ...
    async def list_user_orders(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> list[dict[str, Any]]: ...
    async def list_order_items(self, order_id: uuid.UUID) -> list[dict[str, Any]]: ...


class ProfileLookupProto(Protocol):
    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...


class CartLookupProto(Protocol):
    async def get_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...


class CatalogDishLookupProto(Protocol):
    async def get_dish_with_restaurant(self, dish_id: str) -> dict[str, Any] | None: ...


class GenieAgent:
    def __init__(
        self,
        chat_repo: ChatRepoProto,
        auth_service: AuthMintProto,
        llm: LLMClientProto,
        mcp_caller: MCPCallerProto,
        order_repo: OrderLookupProto,
        profile_repo: ProfileLookupProto,
        cart_repo: CartLookupProto,
        catalog_repo: CatalogDishLookupProto,
    ) -> None:
        self.chat_repo = chat_repo
        self.auth_service = auth_service
        self.llm = llm
        self.mcp_caller = mcp_caller
        self.order_repo = order_repo
        self.profile_repo = profile_repo
        self.cart_repo = cart_repo
        self.catalog_repo = catalog_repo

    async def _usual_summary(
        self, user_id: uuid.UUID, profile: dict[str, Any], blocked: set[str]
    ) -> str | None:
        recent = await self.order_repo.list_user_orders(user_id, limit=1)
        if not recent:
            return None
        last_order = recent[0]
        items = await self.order_repo.list_order_items(last_order["id"])
        if not items:
            return None
        for it in items:
            dish = await self.catalog_repo.get_dish_with_restaurant(it["dish_id"])
            if not dish or not dish.get("restaurant_is_open"):
                return None
            ok, _, _ = check_dish_allowed(
                profile["diet"],
                blocked,
                dish["veg_type"],
                bool(dish["jain_friendly"]),
                dish["allergens"],
            )
            if not ok:
                return None
        names = ", ".join(f"{it['quantity']}x {it['name']}" for it in items[:2])
        return f"Past order available: {names} from {last_order['restaurant_name']}."

    async def stream_turn(
        self,
        user_id: uuid.UUID,
        message: str,
        session_id: uuid.UUID | None = None,
        model_override: str | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        t0 = time.monotonic()
        rid = request_id_var.get() or uuid.uuid4().hex[:12]
        session = await self.chat_repo.get_or_create_session(user_id, session_id)
        sid: uuid.UUID = session["id"]
        agent_token = await self.auth_service.create_agent_token(user_id)

        # Deterministic constraint extraction before model runs
        captured_max = extract_max_total(message)
        if captured_max is not None:
            session["request_max_total"] = captured_max
            await self.chat_repo.set_request_max_total(sid, captured_max)

        captured_allergens = extract_extra_allergens(message)
        session_allergens = list(
            dict.fromkeys([*(session.get("extra_allergens") or []), *captured_allergens])
        )
        if captured_allergens:
            session["extra_allergens"] = session_allergens
            await self.chat_repo.set_extra_allergens(sid, session_allergens)
        request_max_total: int | None = session.get("request_max_total")
        pending_cid: uuid.UUID | None = session.get("pending_confirmation_id")

        tool_trace: list[dict[str, Any]] = []
        total_in = 0
        total_out = 0
        used_model: str | None = None
        outcome = "replied"
        reply_text = ""

        try:
            await self.chat_repo.append_message(sid, "user", {"text": message})

            # 1. Deterministic Order Gate
            if pending_cid is not None:
                conf = await self.order_repo.get_confirmation(pending_cid, user_id)
                needs_hv = bool(conf and conf.get("needs_high_value_ack"))
                needs_budget = bool(conf and conf.get("needs_budget_ack"))
                needs_second = needs_hv or needs_budget

                if conf is not None and needs_second:
                    total_amt = int(conf["total"])
                    if is_clear_yes_with_total(message, total_amt):
                        args: dict[str, Any] = {
                            "confirmation_id": str(pending_cid),
                            "confirm_high_value": needs_hv,
                            "confirm_over_budget": needs_budget,
                        }
                        yield ("tool_start", {"name": "place_order", "arguments": args})
                        is_err, res = await self.mcp_caller.call_tool(
                            agent_token, "place_order", args
                        )
                        tool_trace.append(
                            {"name": "place_order", "is_error": is_err, "arguments": args}
                        )
                        yield (
                            "tool_result",
                            {"name": "place_order", "is_error": is_err, "result": res},
                        )
                        await self.chat_repo.set_pending_confirmation(sid, None)
                        if is_err:
                            err_info = res.get("error", {})
                            code = err_info.get("code", "ORDER_ERROR")
                            msg = err_info.get("message", "Could not place order.")
                            reply_text = f"Could not place the order ({code}): {msg}"
                            outcome = f"gate_error:{code}"
                            yield ("error", err_info)
                        else:
                            await self.chat_repo.set_request_max_total(sid, None)
                            reply_text = (
                                f"Order placed! Order ID: `{res['order_id']}` "
                                f"(Status: {res['status']}, ETA: {res['eta_minutes']} min)."
                            )
                            outcome = "order_placed"
                            yield ("order_placed", res)
                        await self.chat_repo.append_message(
                            sid, "assistant", {"text": reply_text}
                        )
                        yield ("text_delta", {"delta": reply_text})
                        yield ("done", {"session_id": str(sid), "request_id": rid})
                        return
                    if is_clear_yes(message):
                        reasons = []
                        if needs_hv:
                            reasons.append("over ₹2,000")
                        if needs_budget:
                            reasons.append("over your default budget")
                        reply_text = (
                            f"This order is ₹{total_amt:,} ({' and '.join(reasons)}). "
                            f'Please confirm again by replying "yes {total_amt}".'
                        )
                        outcome = "awaiting_second_confirm"
                        await self.chat_repo.append_message(
                            sid, "assistant", {"text": reply_text}
                        )
                        yield ("text_delta", {"delta": reply_text})
                        yield ("done", {"session_id": str(sid), "request_id": rid})
                        return
                elif conf is not None and is_clear_yes(message):
                    args = {
                        "confirmation_id": str(pending_cid),
                        "confirm_high_value": False,
                        "confirm_over_budget": False,
                    }
                    yield ("tool_start", {"name": "place_order", "arguments": args})
                    is_err, res = await self.mcp_caller.call_tool(
                        agent_token, "place_order", args
                    )
                    tool_trace.append(
                        {"name": "place_order", "is_error": is_err, "arguments": args}
                    )
                    yield (
                        "tool_result",
                        {"name": "place_order", "is_error": is_err, "result": res},
                    )
                    await self.chat_repo.set_pending_confirmation(sid, None)

                    if is_err:
                        err_info = res.get("error", {})
                        code = err_info.get("code", "ORDER_ERROR")
                        msg = err_info.get("message", "Could not place order.")
                        reply_text = f"Could not place the order ({code}): {msg}"
                        outcome = f"gate_error:{code}"
                        yield ("error", err_info)
                    else:
                        await self.chat_repo.set_request_max_total(sid, None)
                        reply_text = (
                            f"Order placed! Order ID: `{res['order_id']}` "
                            f"(Status: {res['status']}, ETA: {res['eta_minutes']} min)."
                        )
                        outcome = "order_placed"
                        yield ("order_placed", res)

                    await self.chat_repo.append_message(sid, "assistant", {"text": reply_text})
                    yield ("text_delta", {"delta": reply_text})
                    yield ("done", {"session_id": str(sid), "request_id": rid})
                    return

                if is_clear_no(message) or message.strip():
                    # Any non-yes clears pending confirmation so edits/cancellations re-preview
                    await self.chat_repo.set_pending_confirmation(sid, None)

            # 2. Load fresh server context for the LLM
            profile = await self.profile_repo.get_profile(user_id)
            if profile is None:
                raise AppError("NOT_FOUND", "Profile not found.", status_code=404)

            _, cart_view = await self.mcp_caller.call_tool(agent_token, "view_cart", {})
            blocked = (
                set(profile.get("allergens") or [])
                | set(cart_view.get("extra_allergens") or [])
                | set(session_allergens)
            )
            usual = await self._usual_summary(user_id, profile, blocked)

            recent_rows = await self.chat_repo.list_recent_messages(sid, limit=12)
            # Exclude the user message we just appended so we format cleanly
            history_rows = recent_rows[:-1] if recent_rows else []
            llm_messages: list[dict[str, Any]] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "system",
                    "content": build_context_note(
                        profile, cart_view, request_max_total, usual, session_allergens
                    ),
                },
            ]
            if session.get("summary"):
                llm_messages.append(
                    {
                        "role": "system",
                        "content": f"Earlier conversation summary: {session['summary']}",
                    }
                )
            for row in history_rows:
                txt = row["content"].get("text", "")
                if txt:
                    llm_messages.append({"role": row["role"], "content": txt})
            llm_messages.append({"role": "user", "content": message})

            # 3. Tool-calling loop (max 8 calls, place_order NEVER offered)
            calls_used = 0
            while True:
                llm_resp = await self.llm.complete(
                    llm_messages, AGENT_TOOLS, model_override=model_override
                )
                used_model = llm_resp.model
                total_in += llm_resp.input_tokens
                total_out += llm_resp.output_tokens

                if not llm_resp.tool_calls:
                    reply_text = llm_resp.content.strip()
                    break

                llm_messages.append(
                    {
                        "role": "assistant",
                        "content": llm_resp.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments),
                                },
                            }
                            for tc in llm_resp.tool_calls
                        ],
                    }
                )

                for tc in llm_resp.tool_calls:
                    if calls_used >= MAX_TOOL_CALLS_PER_TURN:
                        reply_text = (
                            "I've reached the lookup limit for this turn. "
                            "Tell me which dish or preference you'd like to narrow down."
                        )
                        outcome = "tool_cap_reached"
                        break

                    if tc.name not in ALLOWED_LLM_TOOLS:
                        err_payload = AppError(
                            "FORBIDDEN_TOOL",
                            f"Tool {tc.name} is not available. Use preview_order.",
                            403,
                        ).to_dict()
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(err_payload),
                            }
                        )
                        continue

                    if "__invalid_json__" in tc.arguments:
                        err_payload = AppError(
                            "VALIDATION_ERROR",
                            "Invalid JSON tool arguments. Retry with valid JSON.",
                            422,
                        ).to_dict()
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(err_payload),
                            }
                        )
                        continue

                    args = {k: v for k, v in tc.arguments.items() if v is not None}
                    if (
                        tc.name
                        in {"search_restaurants", "get_menu", "add_to_cart", "preview_order"}
                        and session_allergens
                    ):
                        merged = list(
                            dict.fromkeys(
                                [*(args.get("extra_allergens") or []), *session_allergens]
                            )
                        )
                        args["extra_allergens"] = merged
                    if tc.name == "preview_order" and request_max_total is not None:
                        model_max = args.get("max_total")
                        args["max_total"] = (
                            min(int(model_max), request_max_total)
                            if model_max is not None
                            else request_max_total
                        )

                    calls_used += 1
                    yield ("tool_start", {"name": tc.name, "arguments": args})
                    is_err, res = await self.mcp_caller.call_tool(
                        agent_token, tc.name, args
                    )
                    err_code = res.get("error", {}).get("code") if is_err else None
                    tool_trace.append(
                        {"name": tc.name, "is_error": is_err, "error_code": err_code}
                    )
                    yield (
                        "tool_result",
                        {"name": tc.name, "is_error": is_err, "result": res},
                    )

                    if tc.name == "preview_order" and not is_err:
                        cid = uuid.UUID(res["confirmation_id"])
                        await self.chat_repo.set_pending_confirmation(sid, cid)
                        outcome = "preview_ready"
                        yield ("preview", res)

                    llm_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(res),
                        }
                    )

                if outcome == "tool_cap_reached":
                    break

            if not reply_text:
                reply_text = "How can I help with your order?"

            await self.chat_repo.append_message(sid, "assistant", {"text": reply_text})
            yield ("text_delta", {"delta": reply_text})
            yield ("done", {"session_id": str(sid), "request_id": rid})
        except AppError as err:
            outcome = f"error:{err.code}"
            yield ("error", err.to_dict()["error"])
            yield ("done", {"session_id": str(sid), "request_id": rid})
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            await self.chat_repo.insert_trace(
                session_id=sid,
                request_id=rid,
                model=used_model,
                input_tokens=total_in,
                output_tokens=total_out,
                latency_ms=latency_ms,
                tool_calls=tool_trace,
                outcome=outcome,
            )
            await self.chat_repo.commit()

    async def run_turn(
        self,
        user_id: uuid.UUID,
        message: str,
        session_id: uuid.UUID | None = None,
        model_override: str | None = None,
    ) -> dict[str, Any]:
        events: list[tuple[str, dict[str, Any]]] = []
        async for ev in self.stream_turn(
            user_id=user_id,
            message=message,
            session_id=session_id,
            model_override=model_override,
        ):
            events.append(ev)
        text = "".join(d.get("delta", "") for name, d in events if name == "text_delta")
        done_data = next((d for name, d in events if name == "done"), {})
        return {
            "session_id": done_data.get("session_id"),
            "request_id": done_data.get("request_id"),
            "text": text,
            "events": events,
        }
