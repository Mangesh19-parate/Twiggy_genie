import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class AuthRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select id, email, password_hash, is_eval "
                    "from app.users where lower(email) = lower(:email)"
                ),
                {"email": email},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def get_user_by_id(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text("select id, email, is_eval from app.users where id = :id"),
                {"id": user_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def create_user(
        self,
        email: str,
        password_hash: str | None,
        is_eval: bool = False,
    ) -> uuid.UUID:
        row = (
            await self.session.execute(
                text(
                    "insert into app.users (email, password_hash, is_eval) "
                    "values (:email, :password_hash, :is_eval) returning id"
                ),
                {
                    "email": email.strip().lower(),
                    "password_hash": password_hash,
                    "is_eval": is_eval,
                },
            )
        ).first()
        assert row is not None
        return row[0]

    async def insert_token(
        self,
        token_hash: bytes,
        user_id: uuid.UUID,
        kind: str,
        expires_at: datetime,
    ) -> None:
        await self.session.execute(
            text(
                "insert into app.tokens (token_hash, user_id, kind, expires_at) "
                "values (:token_hash, :user_id, :kind, :expires_at)"
            ),
            {
                "token_hash": token_hash,
                "user_id": user_id,
                "kind": kind,
                "expires_at": expires_at,
            },
        )

    async def lookup_token(
        self, token_hash: bytes, allowed_kinds: tuple[str, ...]
    ) -> uuid.UUID | None:
        row = (
            await self.session.execute(
                text(
                    "select user_id from app.tokens "
                    "where token_hash = :token_hash "
                    "  and kind = any(:kinds) "
                    "  and revoked_at is null "
                    "  and expires_at > :now"
                ),
                {
                    "token_hash": token_hash,
                    "kinds": list(allowed_kinds),
                    "now": datetime.now(UTC),
                },
            )
        ).first()
        return row[0] if row else None

    async def revoke_token(self, token_hash: bytes) -> None:
        await self.session.execute(
            text(
                "update app.tokens set revoked_at = :now "
                "where token_hash = :token_hash and revoked_at is null"
            ),
            {"token_hash": token_hash, "now": datetime.now(UTC)},
        )

    async def revoke_user_tokens(self, user_id: uuid.UUID, kind: str) -> int:
        res = await self.session.execute(
            text(
                "update app.tokens set revoked_at = :now "
                "where user_id = :user_id and kind = :kind and revoked_at is null "
                "returning 1"
            ),
            {"user_id": user_id, "kind": kind, "now": datetime.now(UTC)},
        )
        return len(res.all())

    async def trim_eval_users(self, cap: int) -> None:
        await self.session.execute(
            text(
                """
                delete from app.users u
                where u.id in (
                  select id from app.users
                  where is_eval = true
                  order by created_at desc
                  offset :keep
                )
                and not exists (select 1 from app.orders o where o.user_id = u.id)
                and not exists (select 1 from app.confirmations c where c.user_id = u.id)
                """
            ),
            {"keep": max(0, cap - 1)},
        )

    async def commit(self) -> None:
        await self.session.commit()
