import json
import uuid
from collections.abc import Awaitable, Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.db import get_sessionmaker
from app.core.errors import AppError
from app.core.security import current_user_id_var, hash_token
from app.modules.auth.repo import AuthRepo

TokenResolver = Callable[[str], Awaitable[uuid.UUID | None]]


async def default_token_resolver(raw_token: str) -> uuid.UUID | None:
    async with get_sessionmaker()() as session:
        return await AuthRepo(session).lookup_token(
            hash_token(raw_token), ("mcp", "agent", "eval")
        )


class BearerAuth:
    """ASGI middleware enforcing Bearer tokens on /mcp and setting current_user_id_var."""

    def __init__(
        self, app: ASGIApp, resolver: TokenResolver | None = None
    ) -> None:
        self.app = app
        self.resolver = resolver or default_token_resolver

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        auth_header = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                auth_header = value.decode("latin-1")
                break

        if not auth_header.startswith("Bearer "):
            await self._reject(send, "Missing or invalid Authorization header.")
            return

        raw_token = auth_header[7:].strip()
        if not raw_token:
            await self._reject(send, "Empty bearer token.")
            return

        user_id = await self.resolver(raw_token)
        if user_id is None:
            await self._reject(send, "Invalid or expired token.")
            return

        ctx_token = current_user_id_var.set(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            current_user_id_var.reset(ctx_token)

    async def _reject(self, send: Send, message: str) -> None:
        payload = json.dumps(
            AppError("UNAUTHENTICATED", message, status_code=401).to_dict()
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})
