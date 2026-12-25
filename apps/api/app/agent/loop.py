import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from app.agent.gate import (
    STAGE_AWAITING_SECOND,
    STAGE_PLACED,
    STAGE_PREVIEW_READY,
    extract_extra_allergens,
    extract_unsupported_allergens,
    is_budget_clear_request,
    is_clear_no,
    is_clear_yes,
    is_clear_yes_with_total,
    is_swap_request,
    is_yes_attempt_with_wrong_number,
    parse_budget_constraint,
    parse_hinglish_intent,
)
from app.agent.llm import LLMClientProto, LLMResponse
from app.agent.memory import ChatRepoProto
from app.agent.prompts import SYSTEM_PROMPT, build_context_note
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import request_id_var
from app.guardrails.geo import get_ist_meal_window, is_open_now
from app.guardrails.rules import check_dish_allowed
from app.modules.orders.service import derive_status_and_timeline

MAX_TOOL_CALLS_PER_TURN = 8
MAX_INVALID_TOOL_RETRIES = 3
MAX_LLM_ROUNDS = 10
TURN_TIMEOUT_SECONDS = 45.0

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
                    "max_spice": {"type": ["integer", "null"]},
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
        self.mcp_url = mcp_url or get_settings().effective_mcp_url()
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
        try:
            async with cm as client:
                resp = await client.post(self.mcp_url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise AppError(
                "MCP_TIMEOUT",
                "MCP tool call timed out.",
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            raise AppError(
                "MCP_ERROR",
                f"MCP network failure: {exc}",
                status_code=502,
            ) from exc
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


_REQUIRED_STR_ARGS: dict[str, tuple[str, ...]] = {
    "get_menu": ("restaurant_id",),
    "add_to_cart": ("dish_id",),
    "update_cart_item": ("dish_id",),
    "track_order": ("order_id",),
    "cancel_order": ("order_id",),
}


def _validate_tool_args(name: str, args: dict[str, Any]) -> str | None:
    """Validate required fields and basic types before invoking MCP."""
    for key in _REQUIRED_STR_ARGS.get(name, ()):
        val = args.get(key)
        if not isinstance(val, str) or not val.strip():
            return f"Missing or invalid required argument '{key}' for {name}."
    if name == "update_cart_item":
        qty = args.get("quantity")
        if isinstance(qty, bool) or not isinstance(qty, int):
            return "Argument 'quantity' for update_cart_item must be an integer."
    if name == "add_to_cart" and "quantity" in args:
        qty = args["quantity"]
        if isinstance(qty, bool) or not isinstance(qty, int):
            return "Argument 'quantity' for add_to_cart must be an integer."
    return None


def _load_conv_state(session: dict[str, Any]) -> dict[str, Any]:
    """Load structured minimal conversation state from session summary JSON."""
    raw = session.get("summary")
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return dict(parsed)
        except json.JSONDecodeError:
            pass
    return {}


def _update_conv_state_from_tool(
    state: dict[str, Any], name: str, res: dict[str, Any]
) -> bool:
    """Persist structured IDs, active restaurant, and top recs (excluding descriptions)."""
    changed = False
    if name == "search_restaurants":
        recs: list[dict[str, Any]] = []
        for rest in res.get("restaurants") or []:
            rid = rest.get("id")
            rname = rest.get("name")
            eta = rest.get("eta_minutes")
            for dish in rest.get("matching_dishes") or []:
                did = dish.get("id")
                if not did or not dish.get("allowed", True):
                    continue
                recs.append(
                    {
                        "dish_id": did,
                        "name": dish.get("name"),
                        "restaurant_id": rid,
                        "restaurant_name": rname,
                        "price": dish.get("price"),
                        "spice_level": dish.get("spice_level"),
                        "eta_minutes": eta,
                        "reason": dish.get("recommendation_reason"),
                    }
                )
                if len(recs) >= 6:
                    break
            if len(recs) >= 6:
                break
        if recs:
            state["recent_recommendations"] = recs
            changed = True
    elif name == "get_menu":
        rest_info = res.get("restaurant") or {}
        rid = rest_info.get("id")
        rname = rest_info.get("name")
        eta = rest_info.get("eta_minutes")
        recs = [
            {
                "dish_id": it.get("id"),
                "name": it.get("name"),
                "restaurant_id": rid,
                "restaurant_name": rname,
                "price": it.get("price"),
                "spice_level": it.get("spice_level"),
                "eta_minutes": eta,
                "reason": it.get("recommendation_reason"),
            }
            for it in (res.get("dishes") or [])
            if it.get("allowed", True) and it.get("id")
        ][:6]
        if rid:
            state["active_restaurant"] = {"id": rid, "name": rname}
            changed = True
        if recs:
            state["recent_recommendations"] = recs
            changed = True
    elif name in {"add_to_cart", "update_cart_item", "view_cart"}:
        items = [
            {
                "dish_id": it.get("dish_id"),
                "name": it.get("name"),
                "quantity": it.get("quantity"),
            }
            for it in (res.get("items") or [])
        ]
        state["active_restaurant"] = (
            {"id": res.get("restaurant_id"), "name": res.get("restaurant_name")}
            if res.get("restaurant_id")
            else None
        )
        state["selected_items"] = items
        changed = True
    return changed


_REC_DISH_RE = re.compile(r"\b(D\d{4})\b", re.IGNORECASE)
_REC_REST_RE = re.compile(r"\b(R\d{3})\b", re.IGNORECASE)
_REC_PRICE_RE = re.compile(r"(?:₹|rs\.?|inr)\s*(\d[\d,]*)", re.IGNORECASE)
_REC_ETA_RE = re.compile(r"\b(?:eta\s*|in\s+|within\s+)?(\d+)\s*min(?:ute)?s?\b", re.IGNORECASE)


def _format_verified_recommendations(recs: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for r in recs[:3]:
        line = (
            f"- {r['name']} ({r['dish_id']}) from {r['restaurant_name']} "
            f"({r['restaurant_id']}) — ₹{int(r['price'])}"
        )
        if r.get("eta_minutes") is not None:
            line += f", ETA {int(r['eta_minutes'])} min"
        if r.get("reason"):
            line += f" ({r['reason']})"
        lines.append(line)
    return "\n".join(lines)


def _has_ungrounded_recommendation_claim(text: str, recs: list[dict[str, Any]]) -> bool:
    valid_dids = {str(r["dish_id"]).upper() for r in recs if r.get("dish_id")}
    valid_rids = {str(r["restaurant_id"]).upper() for r in recs if r.get("restaurant_id")}
    valid_prices = {int(r["price"]) for r in recs if r.get("price") is not None}
    valid_etas = {int(r["eta_minutes"]) for r in recs if r.get("eta_minutes") is not None}
    for did in _REC_DISH_RE.findall(text):
        if did.upper() not in valid_dids:
            return True
    for rid in _REC_REST_RE.findall(text):
        if rid.upper() not in valid_rids:
            return True
    for raw_p in _REC_PRICE_RE.findall(text):
        if int(raw_p.replace(",", "")) not in valid_prices:
            return True
    for raw_e in _REC_ETA_RE.findall(text):
        if valid_etas and int(raw_e) not in valid_etas:
            return True
    text_low = text.lower()
    rec_names = " ".join(str(r.get("name") or "").lower() for r in recs)
    for meat in (
        "chicken",
        "mutton",
        "lamb",
        "fish",
        "prawn",
        "prawns",
        "shrimp",
        "crab",
        "beef",
        "pork",
    ):
        if re.search(rf"\b{meat}\b", text_low) and meat not in rec_names:
            return True
    return False


def _reconcile_recommendation_reply(reply_text: str, recs: list[dict[str, Any]]) -> str:
    """Ensure factual recommendation details match structured tool results."""
    rendered = _format_verified_recommendations(recs)
    if (
        not reply_text
        or _has_ungrounded_recommendation_claim(reply_text, recs)
        or not all(
            str(r["dish_id"]).upper() in reply_text.upper()
            and f"₹{int(r['price'])}" in reply_text
            for r in recs[:1]
        )
    ):
        return f"Verified options:\n{rendered}"
    return reply_text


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
        self,
        user_id: uuid.UUID,
        profile: dict[str, Any],
        blocked: set[str],
        request_max_total: int | None = None,
    ) -> str | None:
        settings = get_settings()
        recent = await self.order_repo.list_user_orders(user_id, limit=10)
        if not recent:
            return None
        budget_limit = (
            request_max_total
            if request_max_total is not None
            else profile.get("default_budget")
        )
        user_city = (profile.get("city") or "").lower()
        for order in recent:
            if order.get("cancelled_at") is not None:
                continue
            items = await self.order_repo.list_order_items(order["id"])
            if not items:
                continue
            order_total = 0
            eligible = True
            for it in items:
                dish = await self.catalog_repo.get_dish_with_restaurant(it["dish_id"])
                if not dish:
                    eligible = False
                    break
                opened, _ = is_open_now(
                    bool(dish.get("restaurant_is_open")),
                    dish.get("restaurant_open_hours", ""),
                    settings.enforce_hours,
                )
                if not opened:
                    eligible = False
                    break
                if user_city and (dish.get("restaurant_city") or "").lower() != user_city:
                    eligible = False
                    break
                ok, _, _ = check_dish_allowed(
                    profile["diet"],
                    blocked,
                    dish["veg_type"],
                    bool(dish["jain_friendly"]),
                    dish["allergens"],
                )
                if not ok:
                    eligible = False
                    break
                order_total += int(dish["price"]) * int(it["quantity"])
            if not eligible:
                continue
            if budget_limit is not None and order_total > int(budget_limit):
                continue
            names = ", ".join(
                f"{it['quantity']}x {it['name']} [dish_id={it['dish_id']}]"
                for it in items[:3]
            )
            return (
                f"Past order available: {names} from {order['restaurant_name']} "
                f"[restaurant_id={order['restaurant_id']}, ₹{order_total}] "
                "(suggest only; requires a new preview and explicit user confirmation)."
            )
        return None

    async def _reconcile_uncertain_placement(
        self,
        user_id: uuid.UUID,
        sid: uuid.UUID,
        pending_cid: uuid.UUID,
        prior_stage: str,
        conf_ver: int,
    ) -> tuple[str, str, str, list[tuple[str, dict[str, Any]]]]:
        """Reconcile server order state without auto-retrying place_order."""
        extra_events: list[tuple[str, dict[str, Any]]] = []
        recent = await self.order_repo.list_user_orders(user_id, limit=5)
        matched = next(
            (o for o in recent if str(o.get("confirmation_id")) == str(pending_cid)),
            None,
        )
        if matched is not None:
            await self.chat_repo.set_request_max_total(sid, None)
            status, _ = derive_status_and_timeline(
                matched["placed_at"],
                matched.get("cancelled_at"),
                get_settings().sim_stage_seconds,
            )
            payload = {
                "order_id": str(matched["id"]),
                "status": status,
                "eta_minutes": int(matched["eta_minutes"]),
                "total": int(matched["total"]),
                "restaurant_id": matched["restaurant_id"],
                "placed_at": matched["placed_at"].isoformat(),
                "confirmation_id": str(pending_cid),
            }
            extra_events.append(("order_placed", payload))
            reply = (
                f"Order placed! Order ID: `{payload['order_id']}` "
                f"(Status: {status}, ETA: {payload['eta_minutes']} min)."
            )
            return reply, "order_placed", "CONFIRMED", extra_events

        conf_after = await self.order_repo.get_confirmation(pending_cid, user_id)
        cart_after = await self.cart_repo.get_active_cart(user_id)
        now = datetime.now(UTC)
        still_valid = (
            conf_after is not None
            and conf_after.get("consumed_at") is None
            and conf_after["expires_at"] > now
            and cart_after is not None
            and cart_after["id"] == conf_after["cart_id"]
            and int(cart_after["version"]) == int(conf_after["cart_version"])
        )
        if still_valid:
            await self.chat_repo.set_confirmation_state(
                sid, pending_cid, prior_stage, conf_ver
            )
            ticket_st = (
                "AWAITING_SECOND_APPROVAL"
                if prior_stage == STAGE_AWAITING_SECOND
                else "PREVIEW_READY"
            )
            extra_events.append(
                (
                    "error",
                    {
                        "code": "PLACEMENT_NETWORK_ERROR",
                        "message": "Placement timed out before completing; preview pending.",
                        "confirmation_id": str(pending_cid),
                    },
                )
            )
            return (
                "Order placement hit a network error before completing, "
                "and I verified no order was placed. Your preview is still valid to confirm.",
                "placement_uncertain_not_placed",
                ticket_st,
                extra_events,
            )

        extra_events.append(
            (
                "error",
                {
                    "code": "PLACEMENT_UNCERTAIN",
                    "message": "Order state could not be confirmed after network interruption.",
                    "confirmation_id": str(pending_cid),
                },
            )
        )
        return (
            "Order placement encountered a network error and its status is uncertain. "
            "I did not retry automatically to avoid duplicate orders—"
            "please check your Orders page before trying again.",
            "placement_uncertain",
            "FAILED",
            extra_events,
        )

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
        budget_parse = parse_budget_constraint(message)
        if budget_parse.amount is not None:
            eff_max = budget_parse.effective_max_total
            session["request_max_total"] = eff_max
            await self.chat_repo.set_request_max_total(sid, eff_max)
        elif is_budget_clear_request(message):
            session["request_max_total"] = None
            await self.chat_repo.set_request_max_total(sid, None)

        captured_allergens = extract_extra_allergens(message)
        unsupported_allergens = extract_unsupported_allergens(message)
        session_allergens = list(
            dict.fromkeys([*(session.get("extra_allergens") or []), *captured_allergens])
        )
        if captured_allergens:
            session["extra_allergens"] = session_allergens
            await self.chat_repo.set_extra_allergens(sid, session_allergens)
        request_max_total: int | None = session.get("request_max_total")
        pending_cid: uuid.UUID | None = session.get("pending_confirmation_id")
        conv_state = _load_conv_state(session)
        conv_state_dirty = False
        hinglish = parse_hinglish_intent(message)
        if hinglish.language == "hinglish":
            if conv_state.get("preferred_language") != "hinglish":
                conv_state["preferred_language"] = "hinglish"
                conv_state_dirty = True
            preferred_lang = "hinglish"
        else:
            preferred_lang = str(conv_state.get("preferred_language") or "english")
        meal_win = get_ist_meal_window()

        tool_trace: list[dict[str, Any]] = []
        total_in = 0
        total_out = 0
        used_model: str | None = None
        outcome = "replied"
        reply_text = ""
        gate_cid: str | None = str(pending_cid) if pending_cid is not None else None
        gate_ticket_state: str | None = None

        def _done_payload() -> dict[str, Any]:
            payload: dict[str, Any] = {"session_id": str(sid), "request_id": rid}
            if gate_cid and gate_ticket_state:
                payload["confirmation_id"] = gate_cid
                payload["ticket_state"] = gate_ticket_state
            return payload

        try:
            await self.chat_repo.append_message(sid, "user", {"text": message})

            if budget_parse.ambiguous:
                reply_text = (
                    "Your budget limit is ambiguous (range, approximate, or multiple amounts). "
                    "Please specify one exact maximum ₹ amount (for example, 'under ₹300')."
                )
                outcome = "ambiguous_budget"
                await self.chat_repo.append_message(sid, "assistant", {"text": reply_text})
                yield ("text_delta", {"delta": reply_text})
                yield ("done", _done_payload())
                return

            # 1. Deterministic Order Gate
            if pending_cid is None and session.get("confirmation_stage") == STAGE_PLACED:
                if is_clear_yes(message) or is_yes_attempt_with_wrong_number(message, -1):
                    reply_text = (
                        "Your order has already been placed. "
                        "Let me know if you'd like to start a new order!"
                    )
                    outcome = "already_placed"
                    await self.chat_repo.append_message(
                        sid, "assistant", {"text": reply_text}
                    )
                    yield ("text_delta", {"delta": reply_text})
                    yield ("done", {"session_id": str(sid), "request_id": rid})
                    return

            if pending_cid is not None:
                conf = await self.order_repo.get_confirmation(pending_cid, user_id)
                active_cart = await self.cart_repo.get_active_cart(user_id)
                stage = session.get("confirmation_stage") or STAGE_PREVIEW_READY
                expected_ver = session.get("pending_cart_version")

                now = datetime.now(UTC)
                expired = conf is not None and conf["expires_at"] <= now
                consumed = conf is not None and conf.get("consumed_at") is not None
                wrong_user = conf is not None and conf.get("user_id") != user_id
                cart_mismatch = (
                    conf is None
                    or active_cart is None
                    or active_cart["id"] != conf["cart_id"]
                    or int(active_cart["version"]) != int(conf["cart_version"])
                    or (
                        expected_ver is not None
                        and int(expected_ver) != int(active_cart["version"])
                    )
                )
                bad_stage = stage not in {STAGE_PREVIEW_READY, STAGE_AWAITING_SECOND}
                exceeds_hard_budget = (
                    conf is not None
                    and request_max_total is not None
                    and int(conf["total"]) > request_max_total
                )

                if (
                    expired
                    or consumed
                    or wrong_user
                    or cart_mismatch
                    or bad_stage
                    or exceeds_hard_budget
                ):
                    await self.chat_repo.set_confirmation_state(sid, None, None, None)
                    conf_total = int(conf["total"]) if conf is not None else -1
                    is_confirm_attempt = is_clear_yes(message) or (
                        conf is not None
                        and (
                            is_clear_yes_with_total(message, conf_total)
                            or is_yes_attempt_with_wrong_number(message, conf_total)
                        )
                    )
                    if is_confirm_attempt:
                        reply_text = (
                            "Your order preview has expired. Please ask for a new preview."
                            if expired
                            else (
                                f"Order total ₹{conf_total} exceeds your hard budget limit "
                                f"of ₹{request_max_total}. Please adjust your cart."
                                if exceeds_hard_budget
                                else "Your cart or confirmation changed after the preview. "
                                "Please ask for a new preview."
                            )
                        )
                        outcome = (
                            "confirmation_expired"
                            if expired
                            else (
                                "gate_error:BUDGET_EXCEEDED"
                                if exceeds_hard_budget
                                else "confirmation_invalidated"
                            )
                        )
                        gate_ticket_state = (
                            "EXPIRED"
                            if expired
                            else ("FAILED" if exceeds_hard_budget else "INVALIDATED")
                        )
                        await self.chat_repo.append_message(
                            sid, "assistant", {"text": reply_text}
                        )
                        yield ("text_delta", {"delta": reply_text})
                        yield ("done", _done_payload())
                        return
                else:
                    assert conf is not None
                    needs_hv = bool(conf.get("needs_high_value_ack"))
                    needs_budget = bool(conf.get("needs_budget_ack"))
                    needs_second = needs_hv or needs_budget
                    total_amt = int(conf["total"])
                    conf_ver = int(conf["cart_version"])
                    place_args: dict[str, Any] | None = None
                    gate_done = False

                    def _second_confirm_prompt() -> str:
                        if preferred_lang == "hinglish":
                            reasons_hi = []
                            if needs_hv:
                                reasons_hi.append("₹2,000 se zyada")
                            if needs_budget:
                                reasons_hi.append("default budget se zyada")
                            return (
                                f"Yeh order ₹{total_amt:,} ka hai ({' aur '.join(reasons_hi)}). "
                                f'Confirm karne ke liye "yes {total_amt}" likhein.'
                            )
                        reasons = []
                        if needs_hv:
                            reasons.append("over ₹2,000")
                        if needs_budget:
                            reasons.append("over your default budget")
                        return (
                            f"This order is ₹{total_amt:,} ({' and '.join(reasons)}). "
                            f'Please confirm again by replying "yes {total_amt}".'
                        )

                    if not needs_second:
                        if is_clear_yes(message) or is_clear_yes_with_total(message, total_amt):
                            claimed = await self.chat_repo.claim_confirmation_transition(
                                sid,
                                user_id,
                                pending_cid,
                                stage,
                                conf_ver,
                                None,
                                STAGE_PLACED,
                                None,
                            )
                            if not claimed:
                                reply_text = (
                                    "This confirmation is already being processed or changed."
                                )
                                outcome = "confirmation_conflict"
                                gate_ticket_state = "FAILED"
                                gate_done = True
                            else:
                                place_args = {
                                    "confirmation_id": str(pending_cid),
                                    "confirm_high_value": False,
                                    "confirm_over_budget": False,
                                }
                    elif stage == STAGE_PREVIEW_READY:
                        if is_clear_yes(message) or is_clear_yes_with_total(message, total_amt):
                            claimed = await self.chat_repo.claim_confirmation_transition(
                                sid,
                                user_id,
                                pending_cid,
                                STAGE_PREVIEW_READY,
                                conf_ver,
                                pending_cid,
                                STAGE_AWAITING_SECOND,
                                conf_ver,
                            )
                            if not claimed:
                                reply_text = (
                                    "This confirmation is already being processed or changed."
                                )
                                outcome = "confirmation_conflict"
                                gate_ticket_state = "FAILED"
                            else:
                                reply_text = _second_confirm_prompt()
                                outcome = "awaiting_second_confirm"
                                gate_ticket_state = "AWAITING_SECOND_APPROVAL"
                            gate_done = True
                        elif is_yes_attempt_with_wrong_number(message, total_amt):
                            reply_text = (
                                f"Amount did not match the order total of ₹{total_amt:,}. "
                                'Please reply "yes" to start confirmation, or "no" to cancel.'
                            )
                            outcome = "wrong_confirm_amount"
                            gate_ticket_state = "FAILED"
                            gate_done = True
                    elif stage == STAGE_AWAITING_SECOND:
                        if is_clear_yes_with_total(message, total_amt):
                            claimed = await self.chat_repo.claim_confirmation_transition(
                                sid,
                                user_id,
                                pending_cid,
                                STAGE_AWAITING_SECOND,
                                conf_ver,
                                None,
                                STAGE_PLACED,
                                None,
                            )
                            if not claimed:
                                reply_text = (
                                    "This confirmation is already being processed or changed."
                                )
                                outcome = "confirmation_conflict"
                                gate_ticket_state = "FAILED"
                                gate_done = True
                            else:
                                place_args = {
                                    "confirmation_id": str(pending_cid),
                                    "confirm_high_value": needs_hv,
                                    "confirm_over_budget": needs_budget,
                                }
                        elif is_clear_yes(message):
                            reply_text = _second_confirm_prompt()
                            outcome = "awaiting_second_confirm"
                            gate_ticket_state = "AWAITING_SECOND_APPROVAL"
                            gate_done = True
                        elif is_yes_attempt_with_wrong_number(message, total_amt):
                            reply_text = (
                                f"Amount did not match the order total of ₹{total_amt:,}. "
                                f'Please reply "yes {total_amt}" to confirm, or "no" to cancel.'
                            )
                            outcome = "wrong_confirm_amount"
                            gate_ticket_state = "AWAITING_SECOND_APPROVAL"
                            gate_done = True

                    if place_args is not None:
                        yield ("tool_start", {"name": "place_order", "arguments": place_args})
                        assert pending_cid is not None
                        pt0 = time.monotonic()
                        try:
                            is_err, res = await self.mcp_caller.call_tool(
                                agent_token, "place_order", place_args
                            )
                        except (AppError, httpx.HTTPError, TimeoutError):
                            dur_ms = int((time.monotonic() - pt0) * 1000)
                            tool_trace.append(
                                {
                                    "name": "place_order",
                                    "is_error": True,
                                    "error_code": "UNCERTAIN_RESULT",
                                    "duration_ms": dur_ms,
                                    "arguments": place_args,
                                }
                            )
                            (
                                reply_text,
                                outcome,
                                gate_ticket_state,
                                reconciled_events,
                            ) = await self._reconcile_uncertain_placement(
                                user_id, sid, pending_cid, stage, conf_ver
                            )
                            for ev_name, ev_data in reconciled_events:
                                yield (ev_name, ev_data)
                            gate_done = True
                        else:
                            dur_ms = int((time.monotonic() - pt0) * 1000)
                            err_code = res.get("error", {}).get("code") if is_err else None
                            tool_trace.append(
                                {
                                    "name": "place_order",
                                    "is_error": is_err,
                                    "error_code": err_code,
                                    "duration_ms": dur_ms,
                                    "arguments": place_args,
                                }
                            )
                            yield (
                                "tool_result",
                                {
                                    "name": "place_order",
                                    "is_error": is_err,
                                    "duration_ms": dur_ms,
                                    "result": res,
                                },
                            )
                            if is_err:
                                await self.chat_repo.set_confirmation_state(
                                    sid, None, None, None
                                )
                                err_info = res.get("error", {})
                                code = err_info.get("code", "ORDER_ERROR")
                                msg = err_info.get("message", "Could not place order.")
                                reply_text = f"Could not place the order ({code}): {msg}"
                                outcome = f"gate_error:{code}"
                                gate_ticket_state = (
                                    "INVALIDATED"
                                    if code == "CONFIRMATION_INVALID"
                                    else "FAILED"
                                )
                                yield (
                                    "error",
                                    {**err_info, "confirmation_id": str(pending_cid)},
                                )
                            else:
                                await self.chat_repo.set_request_max_total(sid, None)
                                reply_text = (
                                    f"Order placed! Order ID: `{res['order_id']}` "
                                    f"(Status: {res['status']}, "
                                    f"ETA: {res['eta_minutes']} min)."
                                )
                                outcome = "order_placed"
                                gate_ticket_state = "CONFIRMED"
                                yield (
                                    "order_placed",
                                    {**res, "confirmation_id": str(pending_cid)},
                                )
                            gate_done = True

                    if gate_done:
                        await self.chat_repo.append_message(
                            sid, "assistant", {"text": reply_text}
                        )
                        yield ("text_delta", {"delta": reply_text})
                        yield ("done", _done_payload())
                        return

                    # Non-confirm message (cancel or edit) invalidates pending approval
                    await self.chat_repo.set_confirmation_state(sid, None, None, None)
                    gate_ticket_state = "INVALIDATED"
                    if is_clear_no(message):
                        await self.chat_repo.set_request_max_total(sid, None)
                        reply_text = (
                            "Theek hai, pending order preview cancel kar diya gaya hai. "
                            "Batayein kya change karna hai?"
                            if preferred_lang == "hinglish"
                            else "Okay, I cancelled that pending order preview. "
                            "Let me know what you'd like to change."
                        )
                        outcome = "confirmation_cancelled"
                        await self.chat_repo.append_message(
                            sid, "assistant", {"text": reply_text}
                        )
                        yield ("text_delta", {"delta": reply_text})
                        yield ("done", _done_payload())
                        return

            # 2. Load fresh server context for the LLM
            profile = await self.profile_repo.get_profile(user_id)
            if profile is None:
                raise AppError("NOT_FOUND", "Profile not found.", status_code=404)

            _, cart_view = await self.mcp_caller.call_tool(agent_token, "view_cart", {})
            if _update_conv_state_from_tool(conv_state, "view_cart", cart_view):
                conv_state_dirty = True

            # Ambiguous bare "yes" with empty cart & multiple recent recommendations
            recent_recs = conv_state.get("recent_recommendations") or []
            if (
                pending_cid is None
                and not (cart_view.get("items") or [])
                and is_clear_yes(message)
                and len(recent_recs) >= 2
            ):
                opts = "; ".join(
                    f"#{idx}: {r.get('name')} (dish_id={r.get('dish_id')}, ₹{r.get('price')})"
                    for idx, r in enumerate(recent_recs[:3], start=1)
                )
                reply_text = (
                    f"Kaunsi dish cart mein add karoon? Ek chunein: {opts}."
                    if preferred_lang == "hinglish"
                    else (
                        "Which dish would you like me to add to your cart? "
                        f"Please pick one: {opts}."
                    )
                )
                outcome = "clarify_ambiguous_yes"
                await self.chat_repo.append_message(sid, "assistant", {"text": reply_text})
                yield ("text_delta", {"delta": reply_text})
                yield ("done", _done_payload())
                return

            blocked = (
                set(profile.get("allergens") or [])
                | set(cart_view.get("extra_allergens") or [])
                | set(session_allergens)
            )
            usual = await self._usual_summary(
                user_id, profile, blocked, request_max_total=request_max_total
            )

            recent_rows = await self.chat_repo.list_recent_messages(sid, limit=12)
            # Exclude the user message we just appended so we format cleanly
            history_rows = recent_rows[:-1] if recent_rows else []
            llm_messages: list[dict[str, Any]] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "system",
                    "content": build_context_note(
                        profile,
                        cart_view,
                        request_max_total,
                        usual,
                        session_allergens,
                        unsupported_allergens=unsupported_allergens,
                        conv_state=conv_state,
                        pending_stage=(
                            None
                            if pending_cid is None
                            else session.get("confirmation_stage")
                        ),
                        preferred_language=preferred_lang,
                        meal_window=meal_win,
                    ),
                },
            ]
            raw_summary = session.get("summary")
            if (
                isinstance(raw_summary, str)
                and raw_summary
                and not raw_summary.lstrip().startswith("{")
            ):
                llm_messages.append(
                    {
                        "role": "system",
                        "content": f"Earlier conversation summary: {raw_summary}",
                    }
                )
            for row in history_rows:
                txt = row["content"].get("text", "")
                if txt:
                    llm_messages.append({"role": row["role"], "content": txt})
            llm_messages.append({"role": "user", "content": message})

            # 3. Tool-calling loop (max 8 calls, place_order NEVER offered)
            calls_used = 0
            invalid_retries = 0
            llm_rounds = 0
            streamed_text = False
            swap_intent = is_swap_request(message)
            replacement_added_this_turn = False
            cart_mutated_since_preview = False
            cart_has_items_after_mutation = bool(cart_view.get("items"))
            turn_recs: list[dict[str, Any]] = []

            while True:
                llm_rounds += 1
                if llm_rounds > MAX_LLM_ROUNDS:
                    reply_text = (
                        "I've reached the lookup limit for this turn. "
                        "Tell me which dish or preference you'd like to narrow down."
                    )
                    outcome = "tool_cap_reached"
                    break
                remaining = TURN_TIMEOUT_SECONDS - (time.monotonic() - t0)
                if remaining <= 0:
                    reply_text = (
                        "This request took too long to process. "
                        "Please try narrowing down your restaurant or dish."
                    )
                    outcome = "turn_timeout"
                    break
                llm_resp: LLMResponse | None = None
                try:
                    stream_fn = getattr(self.llm, "stream_complete", None)
                    if callable(stream_fn):
                        streamed_chunks: list[str] = []
                        defer_stream = bool(turn_recs)
                        async with asyncio.timeout(remaining):
                            async for chunk in stream_fn(
                                llm_messages, AGENT_TOOLS, model_override=model_override
                            ):
                                if chunk["type"] == "text_delta":
                                    delta = str(chunk["delta"])
                                    if delta:
                                        streamed_chunks.append(delta)
                                        if not defer_stream:
                                            streamed_text = True
                                            yield ("text_delta", {"delta": delta})
                                elif chunk["type"] == "complete":
                                    llm_resp = chunk["response"]
                        if llm_resp is None:
                            llm_resp = LLMResponse(content="".join(streamed_chunks))
                    else:
                        llm_resp = await asyncio.wait_for(
                            self.llm.complete(
                                llm_messages, AGENT_TOOLS, model_override=model_override
                            ),
                            timeout=remaining,
                        )
                except TimeoutError:
                    reply_text = (
                        "This request took too long to process. "
                        "Please try narrowing down your restaurant or dish."
                    )
                    outcome = "turn_timeout"
                    break
                used_model = llm_resp.model
                total_in += llm_resp.input_tokens
                total_out += llm_resp.output_tokens

                if not llm_resp.tool_calls:
                    reply_text = llm_resp.content.strip()
                    if (
                        turn_recs
                        and not cart_mutated_since_preview
                        and not gate_cid
                    ):
                        reply_text = _reconcile_recommendation_reply(reply_text, turn_recs)
                    if cart_mutated_since_preview and cart_has_items_after_mutation:
                        p_args: dict[str, Any] = {}
                        if request_max_total is not None:
                            p_args["max_total"] = request_max_total
                        if session_allergens:
                            p_args["extra_allergens"] = session_allergens
                        yield ("tool_start", {"name": "preview_order", "arguments": p_args})
                        pt0 = time.monotonic()
                        try:
                            p_err, p_res = await self.mcp_caller.call_tool(
                                agent_token, "preview_order", p_args
                            )
                        except (AppError, httpx.HTTPError, TimeoutError) as exc:
                            p_err = True
                            p_res = {
                                "error": {
                                    "code": "MCP_ERROR",
                                    "message": str(exc),
                                    "details": {},
                                }
                            }
                        p_dur = int((time.monotonic() - pt0) * 1000)
                        p_code = p_res.get("error", {}).get("code") if p_err else None
                        tool_trace.append(
                            {
                                "name": "preview_order",
                                "is_error": p_err,
                                "error_code": p_code,
                                "duration_ms": p_dur,
                            }
                        )
                        yield (
                            "tool_result",
                            {
                                "name": "preview_order",
                                "is_error": p_err,
                                "duration_ms": p_dur,
                                "result": p_res,
                            },
                        )
                        if not p_err:
                            cid = uuid.UUID(p_res["confirmation_id"])
                            conf_row = await self.order_repo.get_confirmation(cid, user_id)
                            cart_ver = int(conf_row["cart_version"]) if conf_row else None
                            await self.chat_repo.set_confirmation_state(
                                sid, cid, STAGE_PREVIEW_READY, cart_ver
                            )
                            gate_cid = str(cid)
                            gate_ticket_state = "PREVIEW_READY"
                            outcome = "preview_ready"
                            yield ("preview", p_res)
                        else:
                            await self.chat_repo.set_confirmation_state(sid, None, None, None)
                            err_msg = p_res.get("error", {}).get(
                                "message", "Could not refresh preview."
                            )
                            note = f"\n\nNote: {err_msg}" if reply_text else f"Note: {err_msg}"
                            reply_text = f"{reply_text}{note}".strip()
                            if streamed_text:
                                yield ("text_delta", {"delta": note})
                            outcome = f"preview_error:{p_code or 'ORDER_ERROR'}"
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

                    calls_used += 1

                    if tc.name not in ALLOWED_LLM_TOOLS:
                        invalid_retries += 1
                        tool_trace.append(
                            {
                                "name": tc.name,
                                "is_error": True,
                                "error_code": "FORBIDDEN_TOOL",
                            }
                        )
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
                        if invalid_retries >= MAX_INVALID_TOOL_RETRIES:
                            reply_text = (
                                "I had trouble completing that lookup. "
                                "Please rephrase what you'd like to order."
                            )
                            outcome = "invalid_tool_cap"
                            break
                        continue

                    if "__invalid_json__" in tc.arguments:
                        invalid_retries += 1
                        tool_trace.append(
                            {
                                "name": tc.name,
                                "is_error": True,
                                "error_code": "VALIDATION_ERROR",
                            }
                        )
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
                        if invalid_retries >= MAX_INVALID_TOOL_RETRIES:
                            reply_text = (
                                "I had trouble formatting that lookup. "
                                "Please rephrase what you'd like to order."
                            )
                            outcome = "invalid_tool_cap"
                            break
                        continue

                    args = {k: v for k, v in tc.arguments.items() if v is not None}
                    arg_err = _validate_tool_args(tc.name, args)
                    if arg_err is not None:
                        invalid_retries += 1
                        tool_trace.append(
                            {
                                "name": tc.name,
                                "is_error": True,
                                "error_code": "VALIDATION_ERROR",
                            }
                        )
                        err_payload = AppError("VALIDATION_ERROR", arg_err, 422).to_dict()
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(err_payload),
                            }
                        )
                        if invalid_retries >= MAX_INVALID_TOOL_RETRIES:
                            reply_text = (
                                "I had trouble validating those tool arguments. "
                                "Please rephrase what you'd like to order."
                            )
                            outcome = "invalid_tool_cap"
                            break
                        continue

                    if (
                        swap_intent
                        and tc.name == "update_cart_item"
                        and args.get("quantity") == 0
                        and not replacement_added_this_turn
                    ):
                        invalid_retries += 1
                        tool_trace.append(
                            {
                                "name": tc.name,
                                "is_error": True,
                                "error_code": "SWAP_VALIDATION_REQUIRED",
                            }
                        )
                        err_payload = AppError(
                            "SWAP_VALIDATION_REQUIRED",
                            "Validate and add the replacement dish with add_to_cart "
                            "before removing the existing cart item.",
                            409,
                        ).to_dict()
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(err_payload),
                            }
                        )
                        if invalid_retries >= MAX_INVALID_TOOL_RETRIES:
                            reply_text = (
                                "Could not validate a replacement dish for that swap, "
                                "so your existing cart was left unchanged."
                            )
                            outcome = "invalid_tool_cap"
                            break
                        continue

                    if (
                        tc.name
                        in {
                            "search_restaurants",
                            "get_menu",
                            "add_to_cart",
                            "update_cart_item",
                            "preview_order",
                        }
                        and session_allergens
                    ):
                        merged = list(
                            dict.fromkeys(
                                [*(args.get("extra_allergens") or []), *session_allergens]
                            )
                        )
                        args["extra_allergens"] = merged
                    if tc.name == "search_restaurants":
                        if request_max_total is not None:
                            model_mp = args.get("max_price")
                            args["max_price"] = (
                                min(int(model_mp), request_max_total)
                                if model_mp is not None
                                else request_max_total
                            )
                        if hinglish.veg_only is True and "veg_only" not in args:
                            args["veg_only"] = True
                        if hinglish.min_spice is not None and "min_spice" not in args:
                            args["min_spice"] = hinglish.min_spice
                        if hinglish.max_spice is not None and "max_spice" not in args:
                            args["max_spice"] = hinglish.max_spice
                        if hinglish.max_eta_minutes is not None:
                            model_eta = args.get("max_eta_minutes")
                            args["max_eta_minutes"] = (
                                min(int(model_eta), hinglish.max_eta_minutes)
                                if model_eta is not None
                                else hinglish.max_eta_minutes
                            )
                    if tc.name == "preview_order" and request_max_total is not None:
                        model_max = args.get("max_total")
                        args["max_total"] = (
                            min(int(model_max), request_max_total)
                            if model_max is not None
                            else request_max_total
                        )

                    yield ("tool_start", {"name": tc.name, "arguments": args})
                    tt0 = time.monotonic()
                    try:
                        is_err, res = await self.mcp_caller.call_tool(
                            agent_token, tc.name, args
                        )
                    except (AppError, httpx.HTTPError, TimeoutError) as exc:
                        is_err = True
                        res = {
                            "error": {
                                "code": "MCP_ERROR",
                                "message": str(exc),
                                "details": {},
                            }
                        }
                    dur_ms = int((time.monotonic() - tt0) * 1000)
                    err_code = res.get("error", {}).get("code") if is_err else None
                    tool_trace.append(
                        {
                            "name": tc.name,
                            "is_error": is_err,
                            "error_code": err_code,
                            "duration_ms": dur_ms,
                        }
                    )
                    yield (
                        "tool_result",
                        {
                            "name": tc.name,
                            "is_error": is_err,
                            "duration_ms": dur_ms,
                            "result": res,
                        },
                    )

                    if not is_err:
                        if _update_conv_state_from_tool(conv_state, tc.name, res):
                            conv_state_dirty = True
                            if tc.name in {"search_restaurants", "get_menu"}:
                                turn_recs = list(conv_state.get("recent_recommendations") or [])
                        if tc.name in {"add_to_cart", "update_cart_item"}:
                            turn_recs = []
                            cart_mutated_since_preview = True
                            cart_has_items_after_mutation = bool(res.get("items"))
                            if tc.name == "add_to_cart":
                                replacement_added_this_turn = True
                        elif tc.name == "preview_order":
                            turn_recs = []
                            cart_mutated_since_preview = False
                            cid = uuid.UUID(res["confirmation_id"])
                            conf_row = await self.order_repo.get_confirmation(cid, user_id)
                            cart_ver = int(conf_row["cart_version"]) if conf_row else None
                            await self.chat_repo.set_confirmation_state(
                                sid, cid, STAGE_PREVIEW_READY, cart_ver
                            )
                            gate_cid = str(cid)
                            gate_ticket_state = "PREVIEW_READY"
                            outcome = "preview_ready"
                            yield ("preview", res)

                    tool_msg: dict[str, Any] = res
                    if not is_err and (
                        (tc.name == "search_restaurants" and not (res.get("restaurants") or []))
                        or (
                            tc.name == "get_menu"
                            and not any(
                                it.get("allowed", True) for it in (res.get("dishes") or [])
                            )
                        )
                    ):
                        tool_msg = {
                            **res,
                            "agent_note": (
                                "Zero allowed matches found. Do NOT invent IDs or prices; "
                                "explain constraints and offer one safe alternative or question."
                            ),
                        }

                    llm_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(tool_msg),
                        }
                    )

                if outcome in {"tool_cap_reached", "invalid_tool_cap"}:
                    break

            if not reply_text:
                reply_text = "How can I help with your order?"

            await self.chat_repo.append_message(sid, "assistant", {"text": reply_text})
            if not streamed_text:
                yield ("text_delta", {"delta": reply_text})
            yield ("done", _done_payload())
        except AppError as err:
            outcome = f"error:{err.code}"
            yield ("error", err.to_dict()["error"])
            yield ("done", _done_payload())
        finally:
            if conv_state_dirty:
                await self.chat_repo.update_summary(sid, json.dumps(conv_state))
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
