import math
from datetime import datetime, time, timedelta, timezone
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
EARTH_RADIUS_KM = 6371.0

_BREAKFAST_TOKENS = (
    "idli",
    "dosa",
    "upma",
    "vada",
    "poha",
    "paratha",
    "uthappam",
    "pongal",
    "omelette",
    "sandwich",
    "bowl",
    "salad",
)
_SNACK_TOKENS = (
    "vada",
    "chaat",
    "samosa",
    "pakora",
    "roll",
    "momos",
    "sandwich",
    "fries",
    "jamun",
    "halwa",
    "kheer",
    "brownie",
    "ice",
    "sweet",
)
_MEAL_TOKENS = (
    "thali",
    "combo",
    "biryani",
    "rice",
    "curry",
    "dal",
    "roti",
    "naan",
    "masala",
    "tikka",
    "noodles",
    "meal",
)


def get_ist_meal_window(now_utc: datetime | None = None) -> tuple[str, str]:
    """Return (window_key, human_label) for the current Asia/Kolkata time."""
    t = (now_utc or datetime.now(IST)).astimezone(IST).time()
    if time(6, 0) <= t < time(11, 0):
        return "breakfast", "Morning breakfast"
    if time(11, 0) <= t < time(16, 0):
        return "lunch", "Lunch"
    if time(16, 0) <= t < time(19, 0):
        return "snacks", "Evening snacks"
    if time(19, 0) <= t < time(23, 0):
        return "dinner", "Dinner"
    return "late_night", "Late night"


def time_recommendation_score(
    dish: dict[str, Any],
    rest: dict[str, Any],
    eta_minutes: int,
    now_utc: datetime | None = None,
) -> tuple[float, str]:
    """Score an already-eligible dish for the Asia/Kolkata window using dataset fields."""
    window, _ = get_ist_meal_window(now_utc)
    cuisine = str(rest.get("cuisine") or "")
    c_low = cuisine.lower()
    name_low = str(dish.get("name") or "").lower()
    prep = int(dish.get("prep_minutes") or 20)
    spice = int(dish.get("spice_level") or 0)
    price = int(dish.get("price") or 0)
    rating = float(dish.get("rating") or rest.get("rating") or 3.5)
    open_hours = str(rest.get("open_hours") or "")

    bonus = 0.0
    if window == "breakfast":
        if "south indian" in c_low or "healthy" in c_low:
            bonus += 2.0
        if any(tok in name_low for tok in _BREAKFAST_TOKENS):
            bonus += 2.0
        if prep <= 20:
            bonus += 1.0
        if spice <= 2:
            bonus += 0.5
        reason = f"Morning pick ({cuisine} · {prep}m prep)"
    elif window == "lunch":
        if c_low in {"north indian", "south indian", "biryani", "healthy", "chinese"}:
            bonus += 1.5
        if any(tok in name_low for tok in _MEAL_TOKENS):
            bonus += 1.5
        reason = f"Lunch pick ({cuisine} · {eta_minutes}m ETA)"
    elif window == "snacks":
        if c_low in {"street food", "desserts", "south indian"}:
            bonus += 2.0
        if any(tok in name_low for tok in _SNACK_TOKENS):
            bonus += 1.5
        if prep <= 20:
            bonus += 1.0
        if price <= 300:
            bonus += 0.5
        reason = f"Evening snack pick ({cuisine} · ₹{price})"
    elif window == "dinner":
        if c_low in {"north indian", "biryani", "chinese", "seafood"}:
            bonus += 2.0
        if any(tok in name_low for tok in _MEAL_TOKENS) or "special" in name_low:
            bonus += 1.5
        reason = f"Dinner pick ({cuisine} · {rating:.1f}★)"
    else:
        if "-02:00" in open_hours or "-03:00" in open_hours or "-04:00" in open_hours:
            bonus += 3.0
        if c_low in {"street food", "chinese", "biryani", "desserts"}:
            bonus += 1.5
        if prep <= 20:
            bonus += 1.5
        reason = f"Late-night pick ({cuisine} · {eta_minutes}m ETA)"

    score = bonus + (rating * 0.5) - (eta_minutes * 0.02)
    return score, reason


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_eta_minutes(
    prep_minutes: int,
    user_lat: float,
    user_lng: float,
    rest_lat: float,
    rest_lng: float,
    speed_kmph: float = 25.0,
) -> int:
    km = haversine_km(user_lat, user_lng, rest_lat, rest_lng)
    travel_minutes = (km / speed_kmph) * 60.0
    return max(1, round(prep_minutes + travel_minutes))


def _parse_hhmm(val: str) -> time:
    hh, mm = val.strip().split(":")
    return time(int(hh), int(mm))


def is_open_now(
    is_open_flag: bool,
    open_hours: str,
    enforce_hours: bool,
    now_utc: datetime | None = None,
) -> tuple[bool, str | None]:
    if not is_open_flag:
        return False, "Restaurant is currently closed."
    if not enforce_hours:
        return True, None

    try:
        start_s, end_s = open_hours.split("-", 1)
        start, end = _parse_hhmm(start_s), _parse_hhmm(end_s)
    except ValueError:
        return True, None

    now = (now_utc or datetime.now(IST)).astimezone(IST).time()
    if start <= end:
        opened = start <= now < end
    else:
        opened = now >= start or now < end

    if not opened:
        return False, f"Restaurant is closed outside opening hours ({open_hours} IST)."
    return True, None
