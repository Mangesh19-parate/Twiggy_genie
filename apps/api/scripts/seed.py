"""Idempotent seed script for Twiggy Genie restaurants and dishes.

Usage: uv run python scripts/seed.py ../../data
"""

import asyncio
import json
import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from sqlalchemy import text  # noqa: E402

from app.core.db import get_engine  # noqa: E402
from app.guardrails.vocabulary import ALLOWED_ALLERGENS  # noqa: E402

ALLOWED_VEG_TYPES = {"veg", "egg", "nonveg"}


def load_data(data_dir: Path) -> tuple[list[dict], list[dict]]:
    if not data_dir.exists():
        raise FileNotFoundError(f"Data directory not found: {data_dir}")

    restaurants_file = data_dir / "restaurants.json"
    dishes_file = data_dir / "dishes.json"
    if not restaurants_file.exists() or not dishes_file.exists():
        raise FileNotFoundError(
            f"Expected restaurants.json and dishes.json in {data_dir}"
        )

    restaurants = json.loads(restaurants_file.read_text(encoding="utf-8"))
    dishes = json.loads(dishes_file.read_text(encoding="utf-8"))

    assert len(restaurants) == 120, f"Expected 120 restaurants, got {len(restaurants)}"
    assert len(dishes) == 3000, f"Expected 3000 dishes, got {len(dishes)}"

    for dish in dishes:
        veg_type = dish.get("veg_type")
        if veg_type not in ALLOWED_VEG_TYPES:
            raise ValueError(f"Unknown veg_type {veg_type!r} on dish {dish.get('id')}")
        for allergen in dish.get("allergens", []):
            if allergen not in ALLOWED_ALLERGENS:
                raise ValueError(
                    f"Unknown allergen {allergen!r} on dish {dish.get('id')}"
                )

    return restaurants, dishes


async def seed(data_dir: Path, force: bool = False) -> None:
    restaurants, dishes = load_data(data_dir)
    engine = get_engine()

    async with engine.begin() as conn:
        if not force:
            counts = (
                await conn.execute(
                    text(
                        "select (select count(*) from app.restaurants), "
                        "(select count(*) from app.dishes)"
                    )
                )
            ).one()
            if int(counts[0]) == len(restaurants) and int(counts[1]) == len(dishes):
                await engine.dispose()
                print(
                    f"Already seeded ({counts[0]} restaurants, {counts[1]} dishes); skipping."
                )
                return
        await conn.execute(
            text(
                """
                insert into app.restaurants
                  (id, name, city, cuisine, description, lat, lng,
                   rating, open_hours, is_open, price_band)
                values
                  (:id, :name, :city, :cuisine, :description, :lat, :lng,
                   :rating, :open_hours, :is_open, :price_band)
                on conflict (id) do update set
                  name = excluded.name,
                  city = excluded.city,
                  cuisine = excluded.cuisine,
                  description = excluded.description,
                  lat = excluded.lat,
                  lng = excluded.lng,
                  rating = excluded.rating,
                  open_hours = excluded.open_hours,
                  is_open = excluded.is_open,
                  price_band = excluded.price_band
                """
            ),
            restaurants,
        )

        await conn.execute(
            text(
                """
                insert into app.dishes
                  (id, restaurant_id, name, veg_type, jain_friendly,
                   spice_level, allergens, price, prep_minutes, rating)
                values
                  (:id, :restaurant_id, :name, :veg_type, :jain_friendly,
                   :spice_level, :allergens, :price, :prep_minutes, :rating)
                on conflict (id) do update set
                  restaurant_id = excluded.restaurant_id,
                  name = excluded.name,
                  veg_type = excluded.veg_type,
                  jain_friendly = excluded.jain_friendly,
                  spice_level = excluded.spice_level,
                  allergens = excluded.allergens,
                  price = excluded.price,
                  prep_minutes = excluded.prep_minutes,
                  rating = excluded.rating
                """
            ),
            dishes,
        )

    await engine.dispose()
    print(f"Seeded {len(restaurants)} restaurants and {len(dishes)} dishes.")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--force"]
    force_flag = "--force" in sys.argv[1:]
    if args:
        target = Path(args[0])
    elif (API_ROOT.parent.parent / "data").exists():
        target = API_ROOT.parent.parent / "data"
    else:
        target = API_ROOT.parent.parent / "twiggy_genie_v1"
    asyncio.run(seed(target, force=force_flag))
