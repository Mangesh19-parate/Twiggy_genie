import uuid
from typing import Any, Protocol

from app.core.config import get_settings
from app.core.errors import AppError
from app.guardrails.geo import compute_eta_minutes, is_open_now
from app.guardrails.rules import check_dish_allowed
from app.modules.catalog.schemas import (
    DishOut,
    MenuResponse,
    RestaurantOut,
    SearchRestaurantsResponse,
)


class CatalogRepoProto(Protocol):
    async def list_restaurants_in_city(self, city: str) -> list[dict[str, Any]]: ...
    async def list_dishes_for_restaurants(
        self, restaurant_ids: list[str]
    ) -> list[dict[str, Any]]: ...
    async def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None: ...


class ProfileReaderProto(Protocol):
    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...


class CartAllergenReaderProto(Protocol):
    async def get_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...


def _dish_to_out(d: dict[str, Any], allowed: bool, reason: str | None) -> DishOut:
    return DishOut(
        id=d["id"],
        restaurant_id=d["restaurant_id"],
        name=d["name"],
        veg_type=d["veg_type"],
        jain_friendly=bool(d["jain_friendly"]),
        spice_level=int(d["spice_level"]),
        allergens=list(d["allergens"]),
        price=int(d["price"]),
        prep_minutes=int(d["prep_minutes"]),
        rating=float(d["rating"]) if d.get("rating") is not None else None,
        allowed=allowed,
        blocked_reason=reason,
    )


class CatalogService:
    def __init__(
        self,
        catalog_repo: CatalogRepoProto,
        profile_repo: ProfileReaderProto,
        cart_repo: CartAllergenReaderProto,
    ) -> None:
        self.catalog_repo = catalog_repo
        self.profile_repo = profile_repo
        self.cart_repo = cart_repo

    async def _user_context(
        self, user_id: uuid.UUID
    ) -> tuple[dict[str, Any], set[str]]:
        profile = await self.profile_repo.get_profile(user_id)
        if profile is None:
            raise AppError("NOT_FOUND", "Profile not found.", status_code=404)
        cart = await self.cart_repo.get_active_cart(user_id)
        blocked = set(profile["allergens"])
        if cart:
            blocked.update(cart.get("extra_allergens", []))
        return profile, blocked

    async def search_restaurants(
        self,
        user_id: uuid.UUID,
        query: str | None = None,
        cuisine: str | None = None,
        veg_only: bool | None = None,
        max_price: int | None = None,
        min_rating: float | None = None,
        max_eta_minutes: int | None = None,
        min_spice: int | None = None,
        limit: int = 5,
    ) -> SearchRestaurantsResponse:
        settings = get_settings()
        profile, blocked = await self._user_context(user_id)
        restaurants = await self.catalog_repo.list_restaurants_in_city(profile["city"])

        q = query.strip().lower() if query else None
        c_filter = cuisine.strip().lower() if cuisine else None

        candidate_rests: list[dict[str, Any]] = []
        for r in restaurants:
            if c_filter and c_filter not in r["cuisine"].lower():
                continue
            if min_rating is not None and (r.get("rating") or 0) < min_rating:
                continue
            candidate_rests.append(r)

        dishes = await self.catalog_repo.list_dishes_for_restaurants(
            [r["id"] for r in candidate_rests]
        )
        by_rest: dict[str, list[dict[str, Any]]] = {}
        for d in dishes:
            by_rest.setdefault(d["restaurant_id"], []).append(d)

        results: list[RestaurantOut] = []
        for r in candidate_rests:
            rest_matches_q = bool(
                q and (q in r["name"].lower() or q in r["cuisine"].lower())
            )
            opened, _ = is_open_now(
                bool(r["is_open"]), r["open_hours"], settings.enforce_hours
            )

            matched_dishes: list[DishOut] = []
            for d in by_rest.get(r["id"], []):
                allowed, _, _ = check_dish_allowed(
                    profile["diet"],
                    blocked,
                    d["veg_type"],
                    bool(d["jain_friendly"]),
                    d["allergens"],
                    dish_label=d["id"],
                )
                if not allowed:
                    continue
                if veg_only and d["veg_type"] != "veg":
                    continue
                if max_price is not None and int(d["price"]) > max_price:
                    continue
                if min_spice is not None and int(d["spice_level"]) < min_spice:
                    continue
                if q and not rest_matches_q and q not in d["name"].lower():
                    continue
                eta = compute_eta_minutes(
                    int(d["prep_minutes"]),
                    profile["lat"],
                    profile["lng"],
                    r["lat"],
                    r["lng"],
                    settings.delivery_speed_kmph,
                )
                if max_eta_minutes is not None and eta > max_eta_minutes:
                    continue
                matched_dishes.append(_dish_to_out(d, True, None))

            if not matched_dishes:
                continue

            top_dishes = matched_dishes[:3]
            rest_eta = compute_eta_minutes(
                top_dishes[0].prep_minutes,
                profile["lat"],
                profile["lng"],
                r["lat"],
                r["lng"],
                settings.delivery_speed_kmph,
            )
            results.append(
                RestaurantOut(
                    id=r["id"],
                    name=r["name"],
                    city=r["city"],
                    cuisine=r["cuisine"],
                    rating=float(r["rating"]) if r.get("rating") is not None else None,
                    open_hours=r["open_hours"],
                    is_open=opened,
                    price_band=r.get("price_band"),
                    eta_minutes=rest_eta,
                    matching_dishes=top_dishes,
                )
            )

        results.sort(key=lambda x: (not x.is_open, -(x.rating or 0.0), x.eta_minutes, x.id))
        capped = max(1, min(limit, 5))
        return SearchRestaurantsResponse(restaurants=results[:capped])

    async def get_menu(self, user_id: uuid.UUID, restaurant_id: str) -> MenuResponse:
        settings = get_settings()
        profile, blocked = await self._user_context(user_id)
        rest = await self.catalog_repo.get_restaurant(restaurant_id)
        if rest is None:
            raise AppError("NOT_FOUND", f"Restaurant {restaurant_id} not found.", status_code=404)

        raw_dishes = await self.catalog_repo.list_dishes_for_restaurants([restaurant_id])
        dishes_out: list[DishOut] = []
        for d in raw_dishes:
            allowed, _, reason = check_dish_allowed(
                profile["diet"],
                blocked,
                d["veg_type"],
                bool(d["jain_friendly"]),
                d["allergens"],
                dish_label=d["id"],
            )
            dishes_out.append(_dish_to_out(d, allowed, reason))

        opened, _ = is_open_now(
            bool(rest["is_open"]), rest["open_hours"], settings.enforce_hours
        )
        base_prep = min((d.prep_minutes for d in dishes_out), default=15)
        rest_out = RestaurantOut(
            id=rest["id"],
            name=rest["name"],
            city=rest["city"],
            cuisine=rest["cuisine"],
            rating=float(rest["rating"]) if rest.get("rating") is not None else None,
            open_hours=rest["open_hours"],
            is_open=opened,
            price_band=rest.get("price_band"),
            eta_minutes=compute_eta_minutes(
                base_prep,
                profile["lat"],
                profile["lng"],
                rest["lat"],
                rest["lng"],
                settings.delivery_speed_kmph,
            ),
        )
        return MenuResponse(restaurant=rest_out, dishes=dishes_out)
