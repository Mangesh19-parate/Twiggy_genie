from collections.abc import Iterable

from app.core.errors import AppError

HIGH_VALUE_THRESHOLD = 2000


def check_dish_allowed(
    diet: str,
    blocked_allergens: Iterable[str],
    dish_veg_type: str,
    dish_jain_friendly: bool,
    dish_allergens: Iterable[str],
    dish_label: str = "Dish",
) -> tuple[bool, str | None, str | None]:
    """Return (allowed, error_code, reason) for one dish against diet & allergens."""
    blocked = set(blocked_allergens)
    present = set(dish_allergens)
    hits = sorted(blocked & present)
    if hits:
        return False, "ALLERGEN_BLOCKED", f"{dish_label} contains {', '.join(hits)}."

    if diet == "veg" and dish_veg_type != "veg":
        return False, "DIET_BLOCKED", f"{dish_label} is {dish_veg_type}, not vegetarian."
    if diet == "jain" and (dish_veg_type != "veg" or not dish_jain_friendly):
        return False, "DIET_BLOCKED", f"{dish_label} is not Jain-friendly."
    if diet == "eggetarian" and dish_veg_type not in {"veg", "egg"}:
        return False, "DIET_BLOCKED", f"{dish_label} is non-veg."

    return True, None, None


def preview_ack_flags(
    total: int,
    default_budget: int | None,
) -> tuple[bool, bool]:
    needs_high_value_ack = total > HIGH_VALUE_THRESHOLD
    needs_budget_ack = default_budget is not None and total > default_budget
    return needs_high_value_ack, needs_budget_ack


def check_order_budget_and_acks(
    total: int,
    default_budget: int | None,
    request_max_total: int | None,
    confirm_high_value: bool,
    confirm_over_budget: bool,
    budget_inclusive: bool = True,
) -> None:
    if request_max_total is not None and (
        total > request_max_total if budget_inclusive else total >= request_max_total
    ):
        raise AppError(
            "BUDGET_EXCEEDED",
            f"Order total ₹{total} exceeds limit ₹{request_max_total}.",
            status_code=409,
            details={"total": total, "max_total": request_max_total},
        )
    if total > HIGH_VALUE_THRESHOLD and not confirm_high_value:
        raise AppError(
            "HIGH_VALUE_UNCONFIRMED",
            f"Order total ₹{total} exceeds ₹{HIGH_VALUE_THRESHOLD}; confirmation required.",
            status_code=409,
            details={"total": total, "threshold": HIGH_VALUE_THRESHOLD},
        )
    if default_budget is not None and total > default_budget and not confirm_over_budget:
        raise AppError(
            "OVER_BUDGET_UNCONFIRMED",
            (
                f"Order total ₹{total} exceeds default budget ₹{default_budget}; "
                "confirmation required."
            ),
            status_code=409,
            details={"total": total, "default_budget": default_budget},
        )
