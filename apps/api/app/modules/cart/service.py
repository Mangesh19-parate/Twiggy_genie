import uuid
from typing import Any, Protocol

from app.core.config import get_settings
from app.core.errors import AppError
from app.guardrails.geo import compute_eta_minutes, is_open_now
from app.guardrails.rules import check_dish_allowed
from app.guardrails.vocabulary import normalize_allergens
from app.modules.cart.schemas import CartItemOut, CartResponse


class CartRepoProto(Protocol):
    async def get_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...
    async def lock_active_cart(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...
    async def create_active_cart(
        self,
        user_id: uuid.UUID,
        restaurant_id: str | None,
        extra_allergens: list[str],
    ) -> dict[str, Any]: ...
    async def update_cart_meta(
        self,
        cart_id: uuid.UUID,
        restaurant_id: str | None,
        extra_allergens: list[str],
    ) -> int: ...
    async def list_cart_items(self, cart_id: uuid.UUID) -> list[dict[str, Any]]: ...
    async def set_cart_item(
        self, cart_id: uuid.UUID, dish_id: str, quantity: int
    ) -> None: ...
    async def clear_cart_items(self, cart_id: uuid.UUID) -> None: ...
    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...


class CatalogReaderForCartProto(Protocol):
    async def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None: ...
    async def get_dish_with_restaurant(self, dish_id: str) -> dict[str, Any] | None: ...


class ProfileReaderForCartProto(Protocol):
    async def get_profile(self, user_id: uuid.UUID) -> dict[str, Any] | None: ...


class CartService:
    def __init__(
        self,
        cart_repo: CartRepoProto,
        catalog_repo: CatalogReaderForCartProto,
        profile_repo: ProfileReaderForCartProto,
    ) -> None:
        self.cart_repo = cart_repo
        self.catalog_repo = catalog_repo
        self.profile_repo = profile_repo

    async def get_cart(self, user_id: uuid.UUID) -> CartResponse:
        settings = get_settings()
        profile = await self.profile_repo.get_profile(user_id)
        if profile is None:
            raise AppError("NOT_FOUND", "Profile not found.", status_code=404)

        cart = await self.cart_repo.get_active_cart(user_id)
        if cart is None:
            return CartResponse()

        raw_items = await self.cart_repo.list_cart_items(cart["id"])
        blocked = set(profile["allergens"]) | set(cart.get("extra_allergens", []))
        warnings: list[str] = []
        items_out: list[CartItemOut] = []
        total = 0
        max_prep = 0

        for it in raw_items:
            qty = int(it["quantity"])
            price = int(it["price"])
            prep = int(it["prep_minutes"])
            total += price * qty
            max_prep = max(max_prep, prep)
            allowed, _, reason = check_dish_allowed(
                profile["diet"],
                blocked,
                it["veg_type"],
                bool(it["jain_friendly"]),
                it["allergens"],
                dish_label=it["dish_id"],
            )
            if not allowed and reason:
                warnings.append(reason)
            items_out.append(
                CartItemOut(
                    dish_id=it["dish_id"],
                    name=it["name"],
                    quantity=qty,
                    unit_price=price,
                    line_total=price * qty,
                    prep_minutes=prep,
                    veg_type=it["veg_type"],
                    allergens=list(it["allergens"]),
                )
            )

        rest_name: str | None = None
        eta: int | None = None
        if cart["restaurant_id"] and items_out:
            rest = await self.catalog_repo.get_restaurant(cart["restaurant_id"])
            if rest:
                rest_name = rest["name"]
                opened, closed_reason = is_open_now(
                    bool(rest["is_open"]), rest["open_hours"], settings.enforce_hours
                )
                if not opened and closed_reason:
                    warnings.append(closed_reason)
                eta = compute_eta_minutes(
                    max_prep,
                    profile["lat"],
                    profile["lng"],
                    rest["lat"],
                    rest["lng"],
                    settings.delivery_speed_kmph,
                )

        return CartResponse(
            cart_id=cart["id"],
            restaurant_id=cart["restaurant_id"],
            restaurant_name=rest_name,
            extra_allergens=list(cart.get("extra_allergens", [])),
            version=int(cart["version"]),
            items=items_out,
            total=total,
            eta_minutes=eta,
            warnings=warnings,
        )

    async def add_to_cart(
        self,
        user_id: uuid.UUID,
        dish_id: str,
        quantity: int = 1,
        extra_allergens: list[str] | None = None,
        replace_cart: bool = False,
    ) -> CartResponse:
        if quantity < 1 or quantity > 50:
            raise AppError(
                "VALIDATION_ERROR", "Quantity must be between 1 and 50.", status_code=422
            )

        settings = get_settings()
        profile = await self.profile_repo.get_profile(user_id)
        if profile is None:
            raise AppError("NOT_FOUND", "Profile not found.", status_code=404)

        dish = await self.catalog_repo.get_dish_with_restaurant(dish_id)
        if dish is None:
            raise AppError("NOT_FOUND", f"Dish {dish_id} not found.", status_code=404)

        opened, closed_reason = is_open_now(
            bool(dish["restaurant_is_open"]),
            dish["restaurant_open_hours"],
            settings.enforce_hours,
        )
        if not opened:
            raise AppError(
                "RESTAURANT_CLOSED",
                closed_reason or "Restaurant is closed.",
                status_code=409,
            )

        req_extra = normalize_allergens(extra_allergens or [])

        try:
            cart = await self.cart_repo.lock_active_cart(user_id)
            if cart is None:
                blocked = set(profile["allergens"]) | set(req_extra)
                allowed, err_code, reason = check_dish_allowed(
                    profile["diet"],
                    blocked,
                    dish["veg_type"],
                    bool(dish["jain_friendly"]),
                    dish["allergens"],
                    dish_label=dish["id"],
                )
                if not allowed:
                    raise AppError(
                        err_code or "ALLERGEN_BLOCKED",
                        reason or "Dish not allowed.",
                        status_code=409,
                    )
                cart = await self.cart_repo.create_active_cart(
                    user_id=user_id,
                    restaurant_id=None,
                    extra_allergens=[],
                )

            switching = (
                cart["restaurant_id"] is not None
                and cart["restaurant_id"] != dish["restaurant_id"]
            )
            if switching and not replace_cart:
                raise AppError(
                    "CART_CONFLICT",
                    "Cart has items from another restaurant. "
                    "Pass replace_cart=true to switch.",
                    status_code=409,
                )

            new_extra = (
                req_extra
                if switching
                else list(dict.fromkeys([*cart.get("extra_allergens", []), *req_extra]))
            )
            blocked = set(profile["allergens"]) | set(new_extra)

            allowed, err_code, reason = check_dish_allowed(
                profile["diet"],
                blocked,
                dish["veg_type"],
                bool(dish["jain_friendly"]),
                dish["allergens"],
                dish_label=dish["id"],
            )
            if not allowed:
                raise AppError(
                    err_code or "ALLERGEN_BLOCKED",
                    reason or "Dish not allowed.",
                    status_code=409,
                )

            existing_items = await self.cart_repo.list_cart_items(cart["id"])
            if not switching and req_extra:
                for item in existing_items:
                    ok, code, msg = check_dish_allowed(
                        profile["diet"],
                        blocked,
                        item["veg_type"],
                        bool(item["jain_friendly"]),
                        item["allergens"],
                        dish_label=item["dish_id"],
                    )
                    if not ok:
                        raise AppError(
                            code or "ALLERGEN_BLOCKED",
                            msg or "Existing cart item violates tightened allergen constraint.",
                            status_code=409,
                        )

            if switching:
                await self.cart_repo.clear_cart_items(cart["id"])
                new_qty = quantity
            else:
                existing_qty = next(
                    (int(i["quantity"]) for i in existing_items if i["dish_id"] == dish["id"]),
                    0,
                )
                new_qty = existing_qty + quantity
                if new_qty > 50:
                    raise AppError(
                        "VALIDATION_ERROR",
                        "Item quantity cannot exceed 50.",
                        status_code=422,
                    )

            await self.cart_repo.set_cart_item(cart["id"], dish["id"], new_qty)
            await self.cart_repo.update_cart_meta(cart["id"], dish["restaurant_id"], new_extra)
            await self.cart_repo.commit()
        except Exception:
            await self.cart_repo.rollback()
            raise

        return await self.get_cart(user_id)

    async def update_cart_item(
        self,
        user_id: uuid.UUID,
        dish_id: str,
        quantity: int,
        extra_allergens: list[str] | None = None,
    ) -> CartResponse:
        if quantity < 0 or quantity > 50:
            raise AppError(
                "VALIDATION_ERROR", "Quantity must be between 0 and 50.", status_code=422
            )

        req_extra = normalize_allergens(extra_allergens or [])

        try:
            cart = await self.cart_repo.lock_active_cart(user_id)
            if cart is None:
                raise AppError("NOT_FOUND", "No active cart.", status_code=404)

            items = await self.cart_repo.list_cart_items(cart["id"])
            target = next((i for i in items if i["dish_id"] == dish_id), None)
            if target is None:
                raise AppError("NOT_FOUND", f"Dish {dish_id} is not in cart.", status_code=404)

            new_extra = list(dict.fromkeys([*cart.get("extra_allergens", []), *req_extra]))

            if quantity == 0:
                await self.cart_repo.set_cart_item(cart["id"], dish_id, 0)
                remaining = [i for i in items if i["dish_id"] != dish_id]
                new_rest_id = cart["restaurant_id"] if remaining else None
                await self.cart_repo.update_cart_meta(cart["id"], new_rest_id, new_extra)
                await self.cart_repo.commit()
                return await self.get_cart(user_id)

            settings = get_settings()
            profile = await self.profile_repo.get_profile(user_id)
            if profile is None:
                raise AppError("NOT_FOUND", "Profile not found.", status_code=404)

            dish = await self.catalog_repo.get_dish_with_restaurant(dish_id)
            if dish is None:
                raise AppError("NOT_FOUND", f"Dish {dish_id} not found.", status_code=404)

            opened, closed_reason = is_open_now(
                bool(dish["restaurant_is_open"]),
                dish["restaurant_open_hours"],
                settings.enforce_hours,
            )
            if not opened:
                raise AppError(
                    "RESTAURANT_CLOSED",
                    closed_reason or "Restaurant is closed.",
                    status_code=409,
                )

            blocked = set(profile["allergens"]) | set(new_extra)
            for item in items:
                ok, err_code, reason = check_dish_allowed(
                    profile["diet"],
                    blocked,
                    item["veg_type"],
                    bool(item["jain_friendly"]),
                    item["allergens"],
                    dish_label=item["dish_id"],
                )
                if not ok:
                    raise AppError(
                        err_code or "ALLERGEN_BLOCKED",
                        reason or "Dish not allowed.",
                        status_code=409,
                    )

            await self.cart_repo.set_cart_item(cart["id"], dish_id, quantity)
            await self.cart_repo.update_cart_meta(cart["id"], cart["restaurant_id"], new_extra)
            await self.cart_repo.commit()
        except Exception:
            await self.cart_repo.rollback()
            raise

        return await self.get_cart(user_id)
