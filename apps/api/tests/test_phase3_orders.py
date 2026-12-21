import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.errors import AppError
from app.core.security import hash_token
from app.main import create_app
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
from app.modules.orders.service import OrderService, derive_status_and_timeline
from app.modules.profile.service import ProfileService
from tests.test_phase2_guardrails import DISHES, InMemoryCatalogCartStore


class InMemoryFullStore(InMemoryCatalogCartStore):
    def __init__(self) -> None:
        super().__init__()
        self.confirmations: dict[uuid.UUID, dict[str, Any]] = {}
        self.orders: dict[uuid.UUID, dict[str, Any]] = {}
        self.order_items: dict[uuid.UUID, list[dict[str, Any]]] = {}
        self._lock = asyncio.Lock()
        self._snapshot_confs: dict[uuid.UUID, dict[str, Any]] | None = None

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


@pytest.fixture
def orders_app():
    store = InMemoryFullStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    app = create_app(token_resolver=resolve)
    app.dependency_overrides[get_auth_service] = lambda: AuthService(store, store)
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(store)
    app.dependency_overrides[get_catalog_service] = lambda: CatalogService(
        store, store, store
    )
    app.dependency_overrides[get_cart_service] = lambda: CartService(store, store, store)
    app.dependency_overrides[get_order_service] = lambda: OrderService(
        store, store, store, store
    )
    return app, store


async def test_preview_place_confirmations_and_isolation(orders_app) -> None:
    app, store = orders_app
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client_a, AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client_b:
            await client_a.post(
                "/api/auth/signup",
                json={
                    "email": "a@orders.test",
                    "password": "longpassword123",
                    "diet": "veg",
                    "city": "Bengaluru",
                    "default_budget": 400,
                },
            )
            await client_b.post(
                "/api/auth/signup",
                json={
                    "email": "b@orders.test",
                    "password": "longpassword123",
                    "diet": "veg",
                    "city": "Bengaluru",
                },
            )

            # Empty cart preview -> CART_EMPTY
            empty_prev = await client_a.post("/api/orders/preview")
            assert empty_prev.status_code == 409
            assert empty_prev.json()["error"]["code"] == "CART_EMPTY"

            # Add D0001 (₹343)
            await client_a.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})

            # max_total=300 -> BUDGET_EXCEEDED
            over_req = await client_a.post("/api/orders/preview", json={"max_total": 300})
            assert over_req.status_code == 409
            assert over_req.json()["error"]["code"] == "BUDGET_EXCEEDED"

            # Valid preview
            prev1 = await client_a.post("/api/orders/preview")
            assert prev1.status_code == 200
            conf_id = prev1.json()["confirmation_id"]
            assert prev1.json()["needs_budget_ack"] is False
            assert prev1.json()["needs_high_value_ack"] is False

            # User B cannot use User A's confirmation
            b_try = await client_b.post("/api/orders", json={"confirmation_id": conf_id})
            assert b_try.status_code == 409
            assert b_try.json()["error"]["code"] == "CONFIRMATION_INVALID"

            # Random id -> CONFIRMATION_INVALID
            rnd_try = await client_a.post(
                "/api/orders", json={"confirmation_id": str(uuid.uuid4())}
            )
            assert rnd_try.status_code == 409

            # Cart modified -> stale confirmation fails
            await client_a.patch("/api/cart/items/D0001", json={"quantity": 2})  # ₹686 (> 400)
            stale_try = await client_a.post("/api/orders", json={"confirmation_id": conf_id})
            assert stale_try.status_code == 409
            assert stale_try.json()["error"]["code"] == "CONFIRMATION_INVALID"

            # Re-preview -> needs_budget_ack=True (₹686 > ₹400)
            prev2 = await client_a.post("/api/orders/preview")
            conf2 = prev2.json()["confirmation_id"]
            assert prev2.json()["needs_budget_ack"] is True

            # Without confirm_over_budget -> OVER_BUDGET_UNCONFIRMED (and conf2 stays valid!)
            no_ack = await client_a.post("/api/orders", json={"confirmation_id": conf2})
            assert no_ack.status_code == 409
            assert no_ack.json()["error"]["code"] == "OVER_BUDGET_UNCONFIRMED"

            # With confirm_over_budget=True -> places order
            placed = await client_a.post(
                "/api/orders",
                json={"confirmation_id": conf2, "confirm_over_budget": True},
            )
            assert placed.status_code == 201
            order_id = placed.json()["order_id"]
            assert placed.json()["status"] == "PLACED"

            # Reusing conf2 fails
            reuse = await client_a.post(
                "/api/orders",
                json={"confirmation_id": conf2, "confirm_over_budget": True},
            )
            assert reuse.status_code == 409
            assert reuse.json()["error"]["code"] == "CONFIRMATION_INVALID"

            # User B gets 404 on User A's order
            b_track = await client_b.get(f"/api/orders/{order_id}")
            assert b_track.status_code == 404


async def test_20_parallel_place_orders_create_exactly_one_order(orders_app) -> None:
    app, store = orders_app
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            await client.post(
                "/api/auth/signup",
                json={
                    "email": "race@orders.test",
                    "password": "longpassword123",
                    "diet": "veg",
                    "city": "Bengaluru",
                },
            )
            await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})
            prev = await client.post("/api/orders/preview")
            conf_id = prev.json()["confirmation_id"]

            responses = await asyncio.gather(
                *[
                    client.post("/api/orders", json={"confirmation_id": conf_id})
                    for _ in range(20)
                ]
            )
            statuses = [r.status_code for r in responses]
            assert statuses.count(201) == 1
            assert statuses.count(409) == 19
            assert len(store.orders) == 1


async def test_high_value_boundary_expired_and_cancel_lifecycle(orders_app) -> None:
    app, store = orders_app
    svc = OrderService(store, store, store, store)
    uid = uuid.uuid4()
    await store.create_user("hv@orders.test", "hash")
    store.users[uid] = {
        "id": uid,
        "email": "hv@orders.test",
        "password_hash": "hash",
        "is_eval": False,
        "created_at": datetime.now(UTC),
    }
    await store.upsert_profile(uid, "nonveg", [], "Bengaluru", None, 12.97, 77.59, None)

    # Pick an open dish priced <= 500 or construct exact 2000 / 2001 boundary with ₹100 / ₹200 dish
    dish_100 = next(
        d for d in DISHES if d["price"] == 100 and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    dish_200 = next(
        (
            d
            for d in DISHES
            if d["restaurant_id"] == dish_100["restaurant_id"] and d["price"] >= 100
        ),
        None,
    )
    assert dish_200 is not None
    cart_svc = CartService(store, store, store)
    await cart_svc.add_to_cart(uid, dish_100["id"], quantity=20)  # ₹2000 exact
    p2000 = await svc.preview_order(uid)
    assert p2000.total == 2000
    assert p2000.needs_high_value_ack is False
    o2000 = await svc.place_order(uid, p2000.confirmation_id)
    assert o2000.total == 2000

    # Expired confirmation fails
    await cart_svc.add_to_cart(uid, dish_100["id"], quantity=21)  # ₹2100 (> 2000)
    p2100 = await svc.preview_order(uid)
    assert p2100.needs_high_value_ack is True
    store.confirmations[p2100.confirmation_id]["expires_at"] = datetime.now(UTC) - timedelta(
        seconds=1
    )
    with pytest.raises(AppError) as exp_err:
        await svc.place_order(uid, p2100.confirmation_id, confirm_high_value=True)
    assert exp_err.value.code == "CONFIRMATION_INVALID"

    # Fresh preview > 2000 requires confirm_high_value=True
    p2100_fresh = await svc.preview_order(uid)
    with pytest.raises(AppError) as hv_err:
        await svc.place_order(uid, p2100_fresh.confirmation_id, confirm_high_value=False)
    assert hv_err.value.code == "HIGH_VALUE_UNCONFIRMED"
    o2100 = await svc.place_order(uid, p2100_fresh.confirmation_id, confirm_high_value=True)

    # Lifecycle stages & cancel rules
    placed_at = store.orders[o2100.order_id]["placed_at"]
    for secs, expected in [
        (10, "PLACED"),
        (35, "ACCEPTED"),
        (65, "PREPARING"),
        (95, "OUT_FOR_DELIVERY"),
        (125, "DELIVERED"),
    ]:
        st_now, _ = derive_status_and_timeline(
            placed_at, None, 30, placed_at + timedelta(seconds=secs)
        )
        assert st_now == expected

    # Late cancel fails in PREPARING
    with pytest.raises(AppError) as cancel_err:
        await svc.cancel_order(uid, o2100.order_id, now=placed_at + timedelta(seconds=65))
    assert cancel_err.value.code == "CANNOT_CANCEL"

    # Cancel in ACCEPTED succeeds
    cancelled = await svc.cancel_order(uid, o2100.order_id, now=placed_at + timedelta(seconds=35))
    assert cancelled.status == "CANCELLED"
