from collections import Counter
from dataclasses import dataclass
from typing import Any

from app.guardrails.geo import compute_eta_minutes, is_open_now
from app.guardrails.rules import check_dish_allowed


@dataclass(frozen=True)
class PlannedMeal:
    restaurant_id: str
    restaurant_name: str
    items: list[dict[str, Any]]
    total: int
    eta_minutes: int
    avg_rating: float


def plan_group_meal(
    restaurants: list[dict[str, Any]],
    dishes_by_rest: dict[str, list[dict[str, Any]]],
    diet: str,
    blocked_allergens: set[str] | list[str],
    servings: int,
    max_total: int,
    user_lat: float,
    user_lng: float,
    enforce_hours: bool = False,
    speed_kmph: float = 25.0,
    limit: int = 3,
) -> list[PlannedMeal]:
    """Deterministically plan up to `limit` single-restaurant group meals <= max_total."""
    if servings < 1 or servings > 10 or max_total <= 0:
        return []

    plans: list[PlannedMeal] = []
    for rest in restaurants:
        opened, _ = is_open_now(
            bool(rest["is_open"]), rest["open_hours"], enforce_hours
        )
        if not opened:
            continue

        allowed_dishes = [
            d
            for d in dishes_by_rest.get(rest["id"], [])
            if check_dish_allowed(
                diet,
                blocked_allergens,
                d["veg_type"],
                bool(d["jain_friendly"]),
                d["allergens"],
            )[0]
            and int(d["price"]) <= max_total
        ]
        if not allowed_dishes:
            continue

        # Sort by rating desc, price asc, keep top 10 candidate dishes per restaurant
        candidates = sorted(
            allowed_dishes,
            key=lambda d: (-(float(d.get("rating") or 0.0)), int(d["price"]), d["id"]),
        )[:10]

        best_combo: tuple[float, int, list[dict[str, Any]]] | None = None

        def dfs(
            start: int,
            chosen: list[dict[str, Any]],
            running_sum: int,
            cands: list[dict[str, Any]] = candidates,
        ) -> None:
            nonlocal best_combo
            rem = servings - len(chosen)
            if rem == 0:
                score = sum(float(x.get("rating") or 0.0) for x in chosen) / servings
                if best_combo is None or (score, running_sum) > (
                    best_combo[0],
                    best_combo[1],
                ):
                    best_combo = (score, running_sum, list(chosen))
                return
            for i in range(start, len(cands)):
                d = cands[i]
                nxt = running_sum + int(d["price"])
                if nxt > max_total:
                    continue
                chosen.append(d)
                dfs(i, chosen, nxt, cands)
                chosen.pop()

        dfs(0, [], 0)
        if best_combo is None:
            continue

        score, total, combo = best_combo
        counts = Counter(d["id"] for d in combo)
        unique_by_id = {d["id"]: d for d in combo}
        items_out = [
            {
                "dish_id": did,
                "name": unique_by_id[did]["name"],
                "quantity": qty,
                "unit_price": int(unique_by_id[did]["price"]),
            }
            for did, qty in sorted(counts.items())
        ]
        max_prep = max(int(d["prep_minutes"]) for d in combo)
        eta = compute_eta_minutes(
            max_prep, user_lat, user_lng, rest["lat"], rest["lng"], speed_kmph
        )
        plans.append(
            PlannedMeal(
                restaurant_id=rest["id"],
                restaurant_name=rest["name"],
                items=items_out,
                total=total,
                eta_minutes=eta,
                avg_rating=round(score, 2),
            )
        )

    plans.sort(key=lambda p: (-p.avg_rating, p.eta_minutes, p.total, p.restaurant_id))
    return plans[:limit]
