"""Opt-in in-memory demo backend seeded from twiggy_genie_v1 (DEMO_MODE=true only)."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.agent.gate import extract_max_total, parse_hinglish_intent
from app.agent.llm import GroqLLMClient, LLMResponse, LLMToolCall
from app.agent.loop import GenieAgent, MCPHttpCaller
from app.agent.router import get_chat_repo
from app.core.config import get_settings
from app.core.security import hash_token
from app.mcp.tools.commerce import MCPServices, set_default_mcp_service_factory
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


def _load_seed() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    root = Path(__file__).resolve().parents[4]
    data_dir = root / "data" if (root / "data").exists() else root / "twiggy_genie_v1"
    rests = json.loads((data_dir / "restaurants.json").read_text(encoding="utf-8"))
    dishes = json.loads((data_dir / "dishes.json").read_text(encoding="utf-8"))
    return {r["id"]: r for r in rests}, {d["id"]: d for d in dishes}


class DemoStore:
    def __init__(self) -> None:
        self.restaurants, self.dishes = _load_seed()
        self.users: dict[uuid.UUID, dict[str, Any]] = {}
        self.profiles: dict[uuid.UUID, dict[str, Any]] = {}
        self.tokens: dict[bytes, dict[str, Any]] = {}
        self.carts: dict[uuid.UUID, dict[str, Any]] = {}
        self.cart_items: dict[uuid.UUID, dict[str, int]] = {}
        self.confirmations: dict[uuid.UUID, dict[str, Any]] = {}
        self.orders: dict[uuid.UUID, dict[str, Any]] = {}
        self.order_items: dict[uuid.UUID, list[dict[str, Any]]] = {}
        self.chat_sessions: dict[uuid.UUID, dict[str, Any]] = {}
        self.chat_messages: dict[uuid.UUID, list[dict[str, Any]]] = {}
        self.traces: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._snapshot_confs: dict[uuid.UUID, dict[str, Any]] | None = None

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        norm = email.strip().lower()
        for u in self.users.values():
            if u["email"] == norm:
                return dict(u)
        return None

    async def get_user_by_id(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        u = self.users.get(user_id)
        return dict(u) if u else None

    async def create_user(
        self, email: str, password_hash: str | None, is_eval: bool = False
    ) -> uuid.UUID:
        uid = uuid.uuid4()
        self.users[uid] = {
            "id": uid,
            "email": email.strip().lower(),
            "password_hash": password_hash,
            "is_eval": is_eval,
            "created_at": datetime.now(UTC),
        }
        return uid

    async def insert_token(
        self, token_hash: bytes, user_id: uuid.UUID, kind: str, expires_at: datetime
    ) -> None:
        self.tokens[token_hash] = {
            "token_hash": token_hash,
            "user_id": user_id,
            "kind": kind,
            "expires_at": expires_at,
            "revoked_at": None,
        }

    async def lookup_token(
        self, token_hash: bytes, allowed_kinds: tuple[str, ...]
    ) -> uuid.UUID | None:
        tok = self.tokens.get(token_hash)
        if not tok or tok["kind"] not in allowed_kinds:
            return None
        if tok["revoked_at"] is not None or tok["expires_at"] <= datetime.now(UTC):
            return None
        return tok["user_id"]

    async def revoke_token(self, token_hash: bytes) -> None:
        if token_hash in self.tokens and self.tokens[token_hash]["revoked_at"] is None:
            self.tokens[token_hash]["revoked_at"] = datetime.now(UTC)

    async def revoke_user_tokens(self, user_id: uuid.UUID, kind: str) -> int:
        count = 0
        for tok in self.tokens.values():
            if tok["user_id"] == user_id and tok["kind"] == kind and tok["revoked_at"] is None:
                tok["revoked_at"] = datetime.now(UTC)
                count += 1
        return count

    async def trim_eval_users(self, cap: int) -> None:
        evals = sorted(
            (u for u in self.users.values() if u["is_eval"]),
            key=lambda u: u["created_at"],
            reverse=True,
        )
        for old in evals[max(0, cap - 1) :]:
            self.users.pop(old["id"], None)
            self.profiles.pop(old["id"], None)

    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        p = self.profiles.get(user_id)
        return dict(p) if p else None

    async def upsert_profile(
        self,
        user_id: uuid.UUID,
        diet: str,
        allergens: list[str],
        city: str,
        address: str | None,
        lat: float,
        lng: float,
        default_budget: int | None,
    ) -> dict[str, Any]:
        row = {
            "user_id": user_id,
            "diet": diet,
            "allergens": list(allergens),
            "city": city,
            "address": address,
            "lat": lat,
            "lng": lng,
            "default_budget": default_budget,
        }
        self.profiles[user_id] = row
        return dict(row)

    async def list_restaurants_in_city(self, city: str) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in r.items() if k != "description"}
            for r in self.restaurants.values()
            if r["city"].lower() == city.lower()
        ]

    async def list_dishes_for_restaurants(
        self, restaurant_ids: list[str]
    ) -> list[dict[str, Any]]:
        wanted = set(restaurant_ids)
        return [dict(d) for d in self.dishes.values() if d["restaurant_id"] in wanted]

    async def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None:
        r = self.restaurants.get(restaurant_id)
        return {k: v for k, v in r.items() if k != "description"} if r else None

    async def get_dish_with_restaurant(self, dish_id: str) -> dict[str, Any] | None:
        d = self.dishes.get(dish_id)
        if not d:
            return None
        r = self.restaurants[d["restaurant_id"]]
        return {
            **d,
            "restaurant_name": r["name"],
            "restaurant_city": r["city"],
            "restaurant_lat": r["lat"],
            "restaurant_lng": r["lng"],
            "restaurant_open_hours": r["open_hours"],
            "restaurant_is_open": r["is_open"],
        }

    async def get_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        for c in self.carts.values():
            if c["user_id"] == user_id and c["status"] == "active":
                return dict(c)
        return None

    async def create_active_cart(
        self, user_id: uuid.UUID, restaurant_id: str | None, extra_allergens: list[str]
    ) -> dict[str, Any]:
        cid = uuid.uuid4()
        cart = {
            "id": cid,
            "user_id": user_id,
            "restaurant_id": restaurant_id,
            "extra_allergens": list(extra_allergens),
            "version": 1,
            "status": "active",
        }
        self.carts[cid] = cart
        self.cart_items[cid] = {}
        return dict(cart)

    async def update_cart_meta(
        self, cart_id: uuid.UUID, restaurant_id: str | None, extra_allergens: list[str]
    ) -> int:
        c = self.carts[cart_id]
        c["restaurant_id"] = restaurant_id
        c["extra_allergens"] = list(extra_allergens)
        c["version"] += 1
        return int(c["version"])

    async def list_cart_items(self, cart_id: uuid.UUID) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for dish_id, qty in sorted(self.cart_items.get(cart_id, {}).items()):
            d = self.dishes[dish_id]
            out.append(
                {
                    "dish_id": dish_id,
                    "quantity": qty,
                    "name": d["name"],
                    "price": d["price"],
                    "prep_minutes": d["prep_minutes"],
                    "veg_type": d["veg_type"],
                    "jain_friendly": d["jain_friendly"],
                    "allergens": list(d["allergens"]),
                    "restaurant_id": d["restaurant_id"],
                }
            )
        return out

    async def set_cart_item(
        self, cart_id: uuid.UUID, dish_id: str, quantity: int
    ) -> None:
        if quantity <= 0:
            self.cart_items[cart_id].pop(dish_id, None)
        else:
            self.cart_items[cart_id][dish_id] = quantity

    async def clear_cart_items(self, cart_id: uuid.UUID) -> None:
        self.cart_items[cart_id].clear()

    async def insert_confirmation(
        self,
        user_id: uuid.UUID,
        cart_id: uuid.UUID,
        cart_version: int,
        total: int,
        max_total: int | None,
        address_snapshot: dict[str, Any],
        needs_high_value_ack: bool,
        needs_budget_ack: bool,
        expires_at: datetime,
    ) -> dict[str, Any]:
        cid = uuid.uuid4()
        row = {
            "id": cid,
            "user_id": user_id,
            "cart_id": cart_id,
            "cart_version": cart_version,
            "total": total,
            "max_total": max_total,
            "address_snapshot": dict(address_snapshot),
            "needs_high_value_ack": needs_high_value_ack,
            "needs_budget_ack": needs_budget_ack,
            "expires_at": expires_at,
            "consumed_at": None,
        }
        self.confirmations[cid] = row
        return dict(row)

    async def get_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        c = self.confirmations.get(confirmation_id)
        return dict(c) if c and c["user_id"] == user_id else None

    async def lock_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        await self._lock.acquire()
        self._snapshot_confs = {k: dict(v) for k, v in self.confirmations.items()}
        return await self.get_active_cart(user_id)

    async def consume_confirmation(
        self, confirmation_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        c = self.confirmations.get(confirmation_id)
        now = datetime.now(UTC)
        if not c or c["user_id"] != user_id:
            return None
        if c["consumed_at"] is not None or c["expires_at"] <= now:
            return None
        c["consumed_at"] = now
        return dict(c)

    async def create_order_and_close_cart(
        self,
        user_id: uuid.UUID,
        cart_id: uuid.UUID,
        restaurant_id: str,
        confirmation_id: uuid.UUID,
        total: int,
        eta_minutes: int,
        address_snapshot: dict[str, Any],
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        oid = uuid.uuid4()
        now = datetime.now(UTC)
        order = {
            "id": oid,
            "user_id": user_id,
            "restaurant_id": restaurant_id,
            "confirmation_id": confirmation_id,
            "total": total,
            "eta_minutes": eta_minutes,
            "address_snapshot": dict(address_snapshot),
            "placed_at": now,
            "cancelled_at": None,
        }
        self.orders[oid] = order
        self.order_items[oid] = [
            {
                "dish_id": it["dish_id"],
                "name": it["name"],
                "unit_price": it["price"],
                "quantity": it["quantity"],
            }
            for it in items
        ]
        self.carts[cart_id]["status"] = "ordered"
        return dict(order)

    async def get_order(
        self, order_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        o = self.orders.get(order_id)
        if not o or o["user_id"] != user_id:
            return None
        return {**o, "restaurant_name": self.restaurants[o["restaurant_id"]]["name"]}

    async def list_order_items(self, order_id: uuid.UUID) -> list[dict[str, Any]]:
        return [dict(it) for it in self.order_items.get(order_id, [])]

    async def list_user_orders(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> list[dict[str, Any]]:
        mine = sorted(
            (o for o in self.orders.values() if o["user_id"] == user_id),
            key=lambda x: x["placed_at"],
            reverse=True,
        )[:limit]
        return [
            {**o, "restaurant_name": self.restaurants[o["restaurant_id"]]["name"]}
            for o in mine
        ]

    async def mark_cancelled(self, order_id: uuid.UUID, user_id: uuid.UUID) -> datetime:
        now = datetime.now(UTC)
        self.orders[order_id]["cancelled_at"] = now
        return now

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
            "confirmation_stage": None,
            "pending_cart_version": None,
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
        await self.set_confirmation_state(
            session_id,
            confirmation_id,
            "PREVIEW_READY" if confirmation_id is not None else None,
            None,
        )

    async def set_confirmation_state(
        self,
        session_id: uuid.UUID,
        confirmation_id: uuid.UUID | None,
        stage: str | None,
        cart_version: int | None,
    ) -> None:
        sess = self.chat_sessions[session_id]
        sess["pending_confirmation_id"] = confirmation_id
        sess["confirmation_stage"] = stage
        sess["pending_cart_version"] = cart_version

    async def claim_confirmation_transition(
        self,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        expected_cid: uuid.UUID,
        expected_stage: str,
        expected_cart_version: int | None,
        next_cid: uuid.UUID | None,
        next_stage: str | None,
        next_cart_version: int | None,
    ) -> bool:
        sess = self.chat_sessions.get(session_id)
        if not sess or sess["user_id"] != user_id:
            return False
        cur_stage = sess.get("confirmation_stage") or "PREVIEW_READY"
        cur_ver = sess.get("pending_cart_version")
        if sess.get("pending_confirmation_id") != expected_cid or cur_stage != expected_stage:
            return False
        if (
            expected_cart_version is not None
            and cur_ver is not None
            and cur_ver != expected_cart_version
        ):
            return False
        sess["pending_confirmation_id"] = next_cid
        sess["confirmation_stage"] = next_stage
        sess["pending_cart_version"] = next_cart_version
        return True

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

    async def commit(self) -> None:
        self._snapshot_confs = None
        if self._lock.locked():
            self._lock.release()

    async def rollback(self) -> None:
        if self._snapshot_confs is not None:
            self.confirmations = self._snapshot_confs
            self._snapshot_confs = None
        if self._lock.locked():
            self._lock.release()


class DemoLLMClient:
    """Deterministic tool-calling client used in DEMO_MODE when GROQ_API_KEY is unset."""

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_override: str | None = None,
    ) -> LLMResponse:
        last = messages[-1]
        if last["role"] == "user":
            text = str(last["content"])
            low = text.lower()
            hi = parse_hinglish_intent(text)
            if "preview" in low and "cart" in low:
                return LLMResponse(
                    content="",
                    tool_calls=[LLMToolCall("demo_prev", "preview_order", {})],
                    model="demo-local",
                )
            max_price = extract_max_total(text)
            args: dict[str, Any] = {"limit": 3}
            if max_price is not None:
                args["max_price"] = max_price
            if hi.veg_only is not None:
                args["veg_only"] = hi.veg_only
            if hi.min_spice is not None:
                args["min_spice"] = hi.min_spice
            if hi.max_spice is not None:
                args["max_spice"] = hi.max_spice
            if hi.max_eta_minutes is not None:
                args["max_eta_minutes"] = hi.max_eta_minutes
            if "south indian" in low:
                args["cuisine"] = "South Indian"
            return LLMResponse(
                content="",
                tool_calls=[LLMToolCall("demo_search", "search_restaurants", args)],
                model="demo-local",
            )

        if last["role"] == "tool":
            prev_calls = messages[-2].get("tool_calls") or []
            last_tool = prev_calls[0]["function"]["name"] if prev_calls else ""
            payload = json.loads(str(last["content"]))
            user_txt = next(
                (
                    str(m.get("content", ""))
                    for m in reversed(messages)
                    if m.get("role") == "user"
                ),
                "",
            )
            user_hi = parse_hinglish_intent(user_txt)

            if last_tool == "search_restaurants":
                rests = [r for r in payload.get("restaurants", []) if r.get("is_open")]
                if rests and rests[0].get("matching_dishes"):
                    dish = rests[0]["matching_dishes"][0]
                    qty = user_hi.quantity or (
                        10 if ("10" in user_txt.lower() or "team" in user_txt.lower()) else 1
                    )
                    return LLMResponse(
                        content="",
                        tool_calls=[
                            LLMToolCall(
                                "demo_add",
                                "add_to_cart",
                                {"dish_id": dish["id"], "quantity": qty, "replace_cart": True},
                            )
                        ],
                        model="demo-local",
                    )
                return LLMResponse(
                    content=(
                        "In sharton par koi khuli dish nahi mili. "
                        "Price ya delivery time thoda badha kar dekhein."
                        if user_hi.language == "hinglish"
                        else "No open matching dishes found under those constraints. "
                        "Try relaxing price or ETA."
                    ),
                    model="demo-local",
                )

            if last_tool == "add_to_cart":
                return LLMResponse(
                    content="",
                    tool_calls=[LLMToolCall("demo_prev", "preview_order", {})],
                    model="demo-local",
                )

            if last_tool == "preview_order" and "confirmation_id" in payload:
                items = ", ".join(
                    f"{it['quantity']}x {it['name']} (₹{it['unit_price']})"
                    for it in payload.get("items", [])
                )
                if user_hi.language == "hinglish":
                    return LLMResponse(
                        content=(
                            f"{payload['restaurant_name']} se ticket tayyar hai: "
                            f"{items} — Total ₹{payload['total']}, "
                            f"ETA {payload['eta_minutes']} min. "
                            "Confirm karne ke liye 'haan' ya button dabayein."
                        ),
                        model="demo-local",
                    )
                return LLMResponse(
                    content=(
                        f"Prepared your order ticket from {payload['restaurant_name']}: "
                        f"{items} — Total ₹{payload['total']}, ETA {payload['eta_minutes']} min. "
                        "Click Confirm & place order or reply yes."
                    ),
                    model="demo-local",
                )

        return LLMResponse(
            content="Tell me what dish or cuisine you want, and I'll prepare an order preview.",
            model="demo-local",
        )


def configure_demo_app(app: FastAPI) -> DemoStore:
    store = DemoStore()

    async def fake_factory() -> AsyncIterator[MCPServices]:
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    set_default_mcp_service_factory(fake_factory)
    llm: Any = GroqLLMClient() if get_settings().groq_api_key else DemoLLMClient()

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
    return store


async def demo_resolve_token(store: DemoStore, raw: str) -> uuid.UUID | None:
    return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))
