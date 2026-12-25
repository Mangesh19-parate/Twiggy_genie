import re
import uuid
from datetime import datetime
from typing import Any, Protocol

from app.core.config import get_settings
from app.core.errors import AppError
from app.guardrails.geo import compute_eta_minutes, is_open_now, time_recommendation_score
from app.guardrails.rules import check_dish_allowed
from app.guardrails.vocabulary import normalize_allergens
from app.modules.catalog.schemas import (
    DishOut,
    MenuResponse,
    RestaurantOut,
    SearchRestaurantsResponse,
)

_STOP_WORDS = frozenset(
    {
        "something",
        "anything",
        "food",
        "dish",
        "dishes",
        "meal",
        "me",
        "a",
        "an",
        "the",
        "some",
        "please",
        "order",
        "get",
        "find",
        "want",
        "for",
        "with",
        "good",
        "nice",
        "tasty",
        "light",
        "mild",
        "hot",
        "kuch",
        "wala",
        "wali",
        "wale",
        "chahiye",
        "dikhao",
        "batao",
        "dijiye",
        "laao",
        "tak",
        "andar",
        "ke",
        "se",
        "mein",
        "jaldi",
        "delivery",
        "veg",
        "vegetarian",
        "jain",
        "eggetarian",
        "nonveg",
        "shakahari",
        "aur",
        "ya",
        "bhai",
        "breakfast",
        "lunch",
        "dinner",
        "snack",
        "snacks",
        "khana",
        "options",
        "option",
    }
)
_SPICE_WORDS = frozenset({"spicy", "teekha", "tikha", "masaledar", "karara"})
_MILD_WORDS = frozenset({"mild", "halka"})
_DESSERT_WORDS = frozenset({"sweet", "dessert", "desserts", "meetha", "mithai"})
_DESSERT_DISH_TOKENS = (
    "jamun",
    "halwa",
    "kheer",
    "payasam",
    "rasmalai",
    "kulfi",
    "barfi",
    "ladoo",
    "jalebi",
    "brownie",
    "cake",
    "ice",
    "pudding",
    "sweet",
    "dessert",
    "custard",
    "falooda",
    "phirni",
    "rabri",
    "shrikhand",
    "modak",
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


def _dish_to_out(
    d: dict[str, Any],
    allowed: bool,
    reason: str | None,
    recommendation_reason: str | None = None,
) -> DishOut:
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
        recommendation_reason=recommendation_reason,
    )


def _parse_query(
    query: str | None, min_spice: int | None, max_spice: int | None = None
) -> tuple[list[str], int | None, int | None, bool]:
    if not query:
        return [], min_spice, max_spice, False
    q_low = query.lower()
    raw_tokens = re.findall(r"[a-z0-9]+", q_low)
    eff_min_spice = min_spice
    eff_max_spice = max_spice
    wants_dessert = False
    is_mild_phrase = bool(
        re.search(r"\b(?:kam\s+(?:spicy|teekha|tikha)|less\s+spicy|low\s+spice)\b", q_low)
    )
    kept: list[str] = []
    skip_next_spice = False
    for idx, tok in enumerate(raw_tokens):
        if skip_next_spice:
            skip_next_spice = False
            continue
        if (
            tok in {"kam", "less", "low"}
            and idx + 1 < len(raw_tokens)
            and raw_tokens[idx + 1] in _SPICE_WORDS | {"spice"}
        ):
            eff_max_spice = min(eff_max_spice, 2) if eff_max_spice is not None else 2
            skip_next_spice = True
            continue
        if tok in _MILD_WORDS:
            eff_max_spice = min(eff_max_spice, 2) if eff_max_spice is not None else 2
        elif tok in _SPICE_WORDS and not is_mild_phrase:
            eff_min_spice = max(eff_min_spice or 0, 3)
        elif tok in _DESSERT_WORDS:
            wants_dessert = True
        elif tok not in _STOP_WORDS and not tok.isdigit():
            kept.append(tok)
    return kept, eff_min_spice, eff_max_spice, wants_dessert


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
        self, user_id: uuid.UUID, extra_allergens: list[str] | None = None
    ) -> tuple[dict[str, Any], set[str]]:
        profile = await self.profile_repo.get_profile(user_id)
        if profile is None:
            raise AppError("NOT_FOUND", "Profile not found.", status_code=404)
        cart = await self.cart_repo.get_active_cart(user_id)
        blocked = set(profile["allergens"])
        if cart:
            blocked.update(cart.get("extra_allergens", []))
        if extra_allergens:
            blocked.update(normalize_allergens(extra_allergens))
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
        max_spice: int | None = None,
        limit: int = 5,
        extra_allergens: list[str] | None = None,
        now_utc: datetime | None = None,
    ) -> SearchRestaurantsResponse:
        settings = get_settings()
        profile, blocked = await self._user_context(user_id, extra_allergens)
        restaurants = await self.catalog_repo.list_restaurants_in_city(profile["city"])

        q_tokens, eff_min_spice, eff_max_spice, wants_dessert = _parse_query(
            query, min_spice, max_spice
        )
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

        results: list[tuple[float, RestaurantOut]] = []
        has_explicit_pref = bool(
            q_tokens
            or c_filter
            or wants_dessert
            or eff_min_spice is not None
            or eff_max_spice is not None
        )
        for r in candidate_rests:
            rest_text = f"{r['id']} {r['name']} {r['cuisine']}".lower()
            rest_matches_q = bool(q_tokens and all(t in rest_text for t in q_tokens))
            rest_is_dessert = "dessert" in r["cuisine"].lower()
            opened, _ = is_open_now(
                bool(r["is_open"]),
                r["open_hours"],
                settings.enforce_hours,
                now_utc=now_utc,
            )
            if not opened:
                continue

            scored_dishes: list[tuple[float, int, DishOut]] = []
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
                if eff_min_spice is not None and int(d["spice_level"]) < eff_min_spice:
                    continue
                if eff_max_spice is not None and int(d["spice_level"]) > eff_max_spice:
                    continue
                dish_text = f"{d['id']} {d['name']} {rest_text}".lower()
                if q_tokens and not rest_matches_q and not all(t in dish_text for t in q_tokens):
                    continue
                if wants_dessert and not (
                    rest_is_dessert
                    or any(w in d["name"].lower() for w in _DESSERT_DISH_TOKENS)
                ):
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
                t_score, t_reason = time_recommendation_score(d, r, eta, now_utc=now_utc)
                scored_dishes.append(
                    (t_score, eta, _dish_to_out(d, True, None, recommendation_reason=t_reason))
                )

            if not scored_dishes:
                continue

            scored_dishes.sort(key=lambda item: (-item[0], item[1], item[2].price))
            top_dishes = [item[2] for item in scored_dishes[:3]]
            rest_score = scored_dishes[0][0]
            rest_eta = scored_dishes[0][1]
            results.append(
                (
                    rest_score,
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
                    ),
                )
            )

        if has_explicit_pref or max_eta_minutes is not None:
            results.sort(
                key=lambda item: (
                    not item[1].is_open,
                    item[1].eta_minutes if max_eta_minutes is not None else 0,
                    -(item[1].rating or 0.0),
                    -item[0],
                    item[1].id,
                )
            )
        else:
            results.sort(
                key=lambda item: (
                    not item[1].is_open,
                    -item[0],
                    -(item[1].rating or 0.0),
                    item[1].eta_minutes,
                    item[1].id,
                )
            )
        capped = max(1, min(limit, 5))
        hint: str | None = None
        if not results:
            cuisines = sorted({r["cuisine"] for r in restaurants if r["is_open"]})
            hint = (
                f"No matching options in {profile['city']}"
                f"{f' for {query!r}' if query else ''}. "
                f"Available cuisines: {', '.join(cuisines)}."
                if cuisines
                else f"No matching options in {profile['city']}."
            )
        return SearchRestaurantsResponse(
            restaurants=[item[1] for item in results[:capped]],
            hint=hint,
        )

    async def get_menu(
        self,
        user_id: uuid.UUID,
        restaurant_id: str,
        extra_allergens: list[str] | None = None,
    ) -> MenuResponse:
        settings = get_settings()
        profile, blocked = await self._user_context(user_id, extra_allergens)
        rest = await self.catalog_repo.get_restaurant(restaurant_id)
        if rest is None:
            city_rests = await self.catalog_repo.list_restaurants_in_city(profile["city"])
            q_low = restaurant_id.strip().lower()
            close = [
                f"{r['id']} ({r['name']})"
                for r in city_rests
                if q_low in r["name"].lower() or q_low in r["cuisine"].lower()
            ][:3]
            if not close:
                close = [f"{r['id']} ({r['name']})" for r in city_rests if r["is_open"]][:3]
            hint = (
                f" Use search_restaurants or try: {', '.join(close)}."
                if close
                else " Use search_restaurants to find valid restaurant IDs."
            )
            raise AppError(
                "NOT_FOUND",
                f"Restaurant {restaurant_id} not found in {profile['city']}.{hint}",
                status_code=404,
            )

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
