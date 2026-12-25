import hashlib
import secrets
import time
import uuid
from collections import defaultdict, deque
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from app.core.errors import AppError

SESSION_COOKIE_NAME = "tg_session"

TOKEN_TTL = {
    "session": timedelta(days=7),
    "mcp": timedelta(days=30),
    "agent": timedelta(minutes=15),
    "eval": timedelta(days=30),
}

_hasher = PasswordHasher()
current_user_id_var: ContextVar[uuid.UUID | None] = ContextVar(
    "current_user_id", default=None
)


def hash_password(password: str) -> str:
    if len(password) < 10:
        raise AppError(
            "VALIDATION_ERROR",
            "Password must be at least 10 characters.",
            status_code=422,
        )
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def generate_token() -> tuple[str, bytes]:
    raw = f"tw_{secrets.token_urlsafe(32)}"
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> bytes:
    return hashlib.sha256(raw_token.encode("utf-8")).digest()


def token_expiry(kind: str) -> datetime:
    return datetime.now(UTC) + TOKEN_TTL[kind]


# ponytail: in-memory sliding-window rate limiter; swap for Redis/DB if scaled past 1 process
class SlidingWindowLimiter:
    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        if len(self._hits) > 1000:
            stale = [k for k, dq in self._hits.items() if not dq or dq[-1] < cutoff]
            for k in stale:
                del self._hits[k]
        bucket = self._hits[key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            raise AppError(
                "RATE_LIMITED",
                "Too many requests. Retry later.",
                status_code=429,
            )
        bucket.append(now)

    def reset(self) -> None:
        self._hits.clear()


login_limiter = SlidingWindowLimiter(max_requests=10, window_seconds=60)
eval_limiter = SlidingWindowLimiter(max_requests=120, window_seconds=60)
