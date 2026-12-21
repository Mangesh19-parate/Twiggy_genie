import math
from datetime import datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
EARTH_RADIUS_KM = 6371.0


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
