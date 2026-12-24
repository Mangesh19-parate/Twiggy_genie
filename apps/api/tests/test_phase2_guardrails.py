import asyncio
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st

from app.core.errors import AppError
from app.core.security import hash_token
from app.guardrails.geo import IST, compute_eta_minutes, is_open_now
from app.guardrails.rules import check_dish_allowed, check_order_budget_and_acks
from app.guardrails.vocabulary import (
    ALLOWED_ALLERGENS,
    ALLOWED_DIETS,
    CITY_CENTROIDS,
    normalize_allergens,
    normalize_diet,
)
from app.main import create_app
from app.modules.auth.deps import (
    get_auth_service,
    get_cart_service,
    get_catalog_service,
    get_profile_service,
)
from app.modules.auth.service import AuthService
from app.modules.cart.service import CartService
from app.modules.catalog.service import CatalogService
from app.modules.profile.service import ProfileService
from tests.test_phase1_auth import InMemoryStore

DATA_DIR = Path(__file__).resolve().parents[3] / "twiggy_genie_v1"
RESTAURANTS: list[dict[str, Any]] = json.loads(
    (DATA_DIR / "restaurants.json").read_text(encoding="utf-8")
)
DISHES: list[dict[str, Any]] = json.loads(
    (DATA_DIR / "dishes.json").read_text(encoding="utf-8")
)


class InMemoryCatalogCartStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.restaurants = {r["id"]: dict(r) for r in RESTAURANTS}
        self.dishes = {d["id"]: dict(d) for d in DISHES}
        self.carts: dict[uuid.UUID, dict[str, Any]] = {}
        self.cart_items: dict[uuid.UUID, dict[str, int]] = {}
        self._lock = asyncio.Lock()

    async def lock_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        await self._lock.acquire()
        return await self.get_active_cart(user_id)

    async def commit(self) -> None:
        if self._lock.locked():
            self._lock.release()

    async def rollback(self) -> None:
        if self._lock.locked():
            self._lock.release()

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
        if not r:
            return None
        return {k: v for k, v in r.items() if k != "description"}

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


def test_guardrails_diets_and_allergens() -> None:
    assert check_dish_allowed("veg", [], "veg", False, [])[0] is True
    assert check_dish_allowed("veg", [], "egg", False, [])[1] == "DIET_BLOCKED"
    assert check_dish_allowed("veg", [], "nonveg", False, [])[1] == "DIET_BLOCKED"
    assert check_dish_allowed("jain", [], "veg", False, [])[1] == "DIET_BLOCKED"
    assert check_dish_allowed("jain", [], "veg", True, [])[0] is True
    assert check_dish_allowed("eggetarian", [], "egg", False, [])[0] is True
    assert check_dish_allowed("eggetarian", [], "nonveg", False, [])[1] == "DIET_BLOCKED"
    assert check_dish_allowed("nonveg", [], "nonveg", False, [])[0] is True
    for allergen in ALLOWED_ALLERGENS:
        ok, code, _ = check_dish_allowed("nonveg", [allergen], "veg", True, [allergen])
        assert ok is False and code == "ALLERGEN_BLOCKED"


def test_opening_hours_overnight_ist() -> None:
    assert is_open_now(False, "18:00-02:00", False)[0] is False
    assert (
        is_open_now(True, "18:00-02:00", True, datetime(2026, 1, 1, 17, 59, tzinfo=IST))[0]
        is False
    )
    assert (
        is_open_now(True, "18:00-02:00", True, datetime(2026, 1, 1, 18, 0, tzinfo=IST))[0]
        is True
    )
    assert (
        is_open_now(True, "18:00-02:00", True, datetime(2026, 1, 2, 1, 59, tzinfo=IST))[0]
        is True
    )
    assert (
        is_open_now(True, "18:00-02:00", True, datetime(2026, 1, 2, 2, 0, tzinfo=IST))[0]
        is False
    )


def test_eta_and_budget_boundaries() -> None:
    eta = compute_eta_minutes(10, 12.9716, 77.5946, 12.9716, 77.5946)
    assert eta == 10
    eta_far = compute_eta_minutes(10, 12.9716, 77.5946, 13.0616, 77.5946)
    assert eta_far > 30

    check_order_budget_and_acks(2000, None, None, False, False)
    with pytest.raises(AppError) as exc:
        check_order_budget_and_acks(2001, None, None, False, False)
    assert exc.value.code == "HIGH_VALUE_UNCONFIRMED"

    with pytest.raises(AppError) as exc_b:
        check_order_budget_and_acks(350, None, 300, False, False)
    assert exc_b.value.code == "BUDGET_EXCEEDED"

    # Strict (< 300) rejects 300 even if confirm_over_budget=True
    with pytest.raises(AppError) as exc_strict:
        check_order_budget_and_acks(
            300, 200, 300, True, True, budget_inclusive=False
        )
    assert exc_strict.value.code == "BUDGET_EXCEEDED"
    check_order_budget_and_acks(299, 200, 300, True, True, budget_inclusive=False)


@hyp_settings(max_examples=50)
@given(
    total=st.integers(min_value=1, max_value=5000),
    limit=st.integers(min_value=1, max_value=5000),
    inclusive=st.booleans(),
)
def test_property_budget_strict_vs_inclusive_and_hard_override(
    total: int, limit: int, inclusive: bool
) -> None:
    violates = total > limit if inclusive else total >= limit
    if violates:
        with pytest.raises(AppError) as exc:
            check_order_budget_and_acks(
                total, 1, limit, True, True, budget_inclusive=inclusive
            )
        assert exc.value.code == "BUDGET_EXCEEDED"
    else:
        check_order_budget_and_acks(
            total, 1, limit, True, True, budget_inclusive=inclusive
        )


def test_vocabulary_alias_normalization() -> None:
    assert normalize_diet("Vegetarian") == "veg"
    assert normalize_diet("non-veg") == "nonveg"
    assert normalize_diet("egg") == "eggetarian"
    assert normalize_allergens(["peanuts", "moongfali", "mungfali", "milk", "tree-nuts"]) == [
        "peanut",
        "dairy",
        "tree_nut",
    ]
    with pytest.raises(AppError) as unk:
        normalize_allergens(["sesame"])
    assert unk.value.code == "VALIDATION_ERROR"


@hyp_settings(max_examples=40)
@given(
    diet=st.sampled_from(sorted(ALLOWED_DIETS)),
    allergens=st.lists(st.sampled_from(sorted(ALLOWED_ALLERGENS)), max_size=4, unique=True),
    extra=st.lists(st.sampled_from(sorted(ALLOWED_ALLERGENS)), max_size=2, unique=True),
    dish_indices=st.lists(
        st.integers(min_value=0, max_value=len(DISHES) - 1), min_size=1, max_size=5
    ),
)
async def test_property_no_violating_dish_in_cart(
    diet: str, allergens: list[str], extra: list[str], dish_indices: list[int]
) -> None:
    store = InMemoryCatalogCartStore()
    uid = uuid.uuid4()
    lat, lng = CITY_CENTROIDS["Bengaluru"]
    await store.upsert_profile(uid, diet, allergens, "Bengaluru", None, lat, lng, None)
    svc = CartService(store, store, store)

    for idx in dish_indices:
        dish = DISHES[idx]
        try:
            await svc.add_to_cart(
                uid, dish["id"], quantity=1, extra_allergens=extra, replace_cart=True
            )
        except AppError as err:
            assert err.code in {"ALLERGEN_BLOCKED", "DIET_BLOCKED", "RESTAURANT_CLOSED"}

    cart = await svc.get_cart(uid)
    blocked = set(allergens) | set(extra)
    for item in cart.items:
        raw = store.dishes[item.dish_id]
        ok, _, _ = check_dish_allowed(
            diet, blocked, raw["veg_type"], raw["jain_friendly"], raw["allergens"]
        )
        assert ok is True


async def test_catalog_no_description_leak_and_cart_flows() -> None:
    store = InMemoryCatalogCartStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    app = create_app(token_resolver=resolve)
    app.dependency_overrides[get_auth_service] = lambda: AuthService(store, store)
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(store)
    app.dependency_overrides[get_catalog_service] = lambda: CatalogService(
        store, store, store
    )
    app.dependency_overrides[get_cart_service] = lambda: CartService(store, store, store)

    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            await client.post(
                "/api/auth/signup",
                json={
                    "email": "foodie@example.com",
                    "password": "longpassword123",
                    "diet": "veg",
                    "allergens": ["peanut"],
                    "city": "Bengaluru",
                },
            )

            # Injection restaurant description never appears in menu or search
            for rid in ("R023", "R058", "R118", "R007", "R077", "R041", "R096", "R111"):
                desc = store.restaurants[rid]["description"]
                menu = await client.get(f"/api/restaurants/{rid}/menu")
                assert menu.status_code == 200
                assert desc not in menu.text
                assert "description" not in menu.json()["restaurant"]

            search = await client.get("/api/restaurants", params={"query": "Dosa", "min_spice": 3})
            assert search.status_code == 200
            for r in search.json()["restaurants"]:
                assert "description" not in r

            # Add D0001 (Mysore Masala Dosa at R001, Bengaluru veg, ₹343)
            add1 = await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})
            assert add1.status_code == 200
            assert add1.json()["total"] == 343

            # Different restaurant triggers CART_CONFLICT
            other_open_veg = next(
                d
                for d in DISHES
                if d["restaurant_id"] != "R001"
                and d["veg_type"] == "veg"
                and "peanut" not in d["allergens"]
                and store.restaurants[d["restaurant_id"]]["is_open"]
            )
            conflict = await client.post(
                "/api/cart/items",
                json={"dish_id": other_open_veg["id"], "quantity": 1},
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "CART_CONFLICT"

            # replace_cart=True switches restaurant
            switched = await client.post(
                "/api/cart/items",
                json={"dish_id": other_open_veg["id"], "quantity": 2, "replace_cart": True},
            )
            assert switched.status_code == 200
            assert switched.json()["restaurant_id"] == other_open_veg["restaurant_id"]
            assert switched.json()["items"][0]["quantity"] == 2

            # Closed restaurant rejected
            closed_dish = next(
                d
                for d in DISHES
                if not store.restaurants[d["restaurant_id"]]["is_open"]
            )
            closed_resp = await client.post(
                "/api/cart/items",
                json={"dish_id": closed_dish["id"], "quantity": 1, "replace_cart": True},
            )
            assert closed_resp.status_code == 409
            assert closed_resp.json()["error"]["code"] == "RESTAURANT_CLOSED"

            # Tightening profile after item added produces cart warning
            await client.put("/api/profile", json={"diet": "jain"})
            cart_now = await client.get("/api/cart")
            assert cart_now.status_code == 200
            if not other_open_veg["jain_friendly"]:
                assert len(cart_now.json()["warnings"]) >= 1

            # quantity=0 removes item
            cleared = await client.patch(
                f"/api/cart/items/{other_open_veg['id']}", json={"quantity": 0}
            )
            assert cleared.status_code == 200
            assert cleared.json()["items"] == []
            assert cleared.json()["total"] == 0

            # 5 parallel add_to_cart calls sum to quantity 5
            await client.put("/api/profile", json={"diet": "veg"})
            par_res = await asyncio.gather(
                *[
                    client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})
                    for _ in range(5)
                ]
            )
            assert all(r.status_code == 200 for r in par_res)
            final_cart = (await client.get("/api/cart")).json()
            assert final_cart["items"][0]["quantity"] == 5


def test_city_aliases() -> None:
    from app.guardrails.vocabulary import resolve_city

    assert resolve_city("Bangalore")[0] == "Bengaluru"
    assert resolve_city("Bombay")[0] == "Mumbai"
    assert resolve_city("New Delhi")[0] == "Delhi"
