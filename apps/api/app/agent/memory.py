import json
import uuid
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class ChatRepoProto(Protocol):
    async def get_or_create_session(
        self, user_id: uuid.UUID, session_id: uuid.UUID | None
    ) -> dict[str, Any]: ...
    async def set_pending_confirmation(
        self, session_id: uuid.UUID, confirmation_id: uuid.UUID | None
    ) -> None: ...
    async def set_confirmation_state(
        self,
        session_id: uuid.UUID,
        confirmation_id: uuid.UUID | None,
        stage: str | None,
        cart_version: int | None,
    ) -> None: ...
    async def claim_confirmation_transition(
        self,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        expected_cid: uuid.UUID,
        expected_stage: str,
        expected_cart_version: int | None,
        next_cid: uuid.UUID | None,
        next_stage: str | None,
        next_cart_version: int | None,
    ) -> bool: ...
    async def set_request_max_total(
        self, session_id: uuid.UUID, max_total: int | None
    ) -> None: ...
    async def set_extra_allergens(
        self, session_id: uuid.UUID, allergens: list[str]
    ) -> None: ...
    async def append_message(
        self, session_id: uuid.UUID, role: str, content: dict[str, Any]
    ) -> None: ...
    async def list_recent_messages(
        self, session_id: uuid.UUID, limit: int = 12
    ) -> list[dict[str, Any]]: ...
    async def update_summary(self, session_id: uuid.UUID, summary: str) -> None: ...
    async def insert_trace(
        self,
        session_id: uuid.UUID,
        request_id: str,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        tool_calls: list[dict[str, Any]],
        outcome: str,
    ) -> None: ...
    async def get_trace_by_request_id(
        self, request_id: str, user_id: uuid.UUID
    ) -> dict[str, Any] | None: ...
    async def commit(self) -> None: ...


class ChatRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_or_create_session(
        self, user_id: uuid.UUID, session_id: uuid.UUID | None
    ) -> dict[str, Any]:
        if session_id is not None:
            row = (
                await self.session.execute(
                    text(
                        "select id, user_id, pending_confirmation_id, confirmation_stage, "
                        "pending_cart_version, summary, request_max_total, extra_allergens, "
                        "created_at from app.chat_sessions where id = :id and user_id = :uid"
                    ),
                    {"id": session_id, "uid": user_id},
                )
            ).mappings().first()
            if row:
                return dict(row)

        created = (
            await self.session.execute(
                text(
                    "insert into app.chat_sessions (user_id) values (:uid) "
                    "returning id, user_id, pending_confirmation_id, confirmation_stage, "
                    "pending_cart_version, summary, request_max_total, extra_allergens, "
                    "created_at"
                ),
                {"uid": user_id},
            )
        ).mappings().one()
        return dict(created)

    async def set_pending_confirmation(
        self, session_id: uuid.UUID, confirmation_id: uuid.UUID | None
    ) -> None:
        await self.set_confirmation_state(
            session_id,
            confirmation_id,
            "PREVIEW_READY" if confirmation_id is not None else None,
            None,
        )

    async def set_confirmation_state(
        self,
        session_id: uuid.UUID,
        confirmation_id: uuid.UUID | None,
        stage: str | None,
        cart_version: int | None,
    ) -> None:
        await self.session.execute(
            text(
                "update app.chat_sessions "
                "set pending_confirmation_id = :cid, "
                "    confirmation_stage = :stage, "
                "    pending_cart_version = :ver "
                "where id = :sid"
            ),
            {"sid": session_id, "cid": confirmation_id, "stage": stage, "ver": cart_version},
        )

    async def claim_confirmation_transition(
        self,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        expected_cid: uuid.UUID,
        expected_stage: str,
        expected_cart_version: int | None,
        next_cid: uuid.UUID | None,
        next_stage: str | None,
        next_cart_version: int | None,
    ) -> bool:
        row = (
            await self.session.execute(
                text(
                    "update app.chat_sessions "
                    "set pending_confirmation_id = :next_cid, "
                    "    confirmation_stage = :next_stage, "
                    "    pending_cart_version = :next_ver "
                    "where id = :sid "
                    "  and user_id = :uid "
                    "  and pending_confirmation_id = :exp_cid "
                    "  and coalesce(confirmation_stage, 'PREVIEW_READY') = :exp_stage "
                    "  and (cast(:exp_ver as int) is null "
                    "       or pending_cart_version is null "
                    "       or pending_cart_version = cast(:exp_ver as int)) "
                    "returning id"
                ),
                {
                    "sid": session_id,
                    "uid": user_id,
                    "exp_cid": expected_cid,
                    "exp_stage": expected_stage,
                    "exp_ver": expected_cart_version,
                    "next_cid": next_cid,
                    "next_stage": next_stage,
                    "next_ver": next_cart_version,
                },
            )
        ).first()
        return row is not None

    async def set_request_max_total(
        self, session_id: uuid.UUID, max_total: int | None
    ) -> None:
        await self.session.execute(
            text("update app.chat_sessions set request_max_total = :mt where id = :sid"),
            {"sid": session_id, "mt": max_total},
        )

    async def set_extra_allergens(
        self, session_id: uuid.UUID, allergens: list[str]
    ) -> None:
        await self.session.execute(
            text("update app.chat_sessions set extra_allergens = :allergens where id = :sid"),
            {"sid": session_id, "allergens": allergens},
        )

    async def append_message(
        self, session_id: uuid.UUID, role: str, content: dict[str, Any]
    ) -> None:
        await self.session.execute(
            text(
                "insert into app.chat_messages (session_id, role, content) "
                "values (:sid, :role, cast(:content as jsonb))"
            ),
            {"sid": session_id, "role": role, "content": json.dumps(content)},
        )

    async def list_recent_messages(
        self, session_id: uuid.UUID, limit: int = 12
    ) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                text(
                    "select role, content from ("
                    "  select id, role, content from app.chat_messages "
                    "  where session_id = :sid order by id desc limit :limit"
                    ") sub order by id asc"
                ),
                {"sid": session_id, "limit": limit},
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    async def update_summary(self, session_id: uuid.UUID, summary: str) -> None:
        await self.session.execute(
            text("update app.chat_sessions set summary = :summary where id = :sid"),
            {"sid": session_id, "summary": summary},
        )

    async def insert_trace(
        self,
        session_id: uuid.UUID,
        request_id: str,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        tool_calls: list[dict[str, Any]],
        outcome: str,
    ) -> None:
        await self.session.execute(
            text(
                """
                insert into app.agent_traces
                  (session_id, request_id, model, input_tokens, output_tokens,
                   latency_ms, tool_calls, outcome)
                values
                  (:sid, :rid, :model, :in_tok, :out_tok, :lat, cast(:tc as jsonb), :outcome)
                """
            ),
            {
                "sid": session_id,
                "rid": request_id,
                "model": model,
                "in_tok": input_tokens,
                "out_tok": output_tokens,
                "lat": latency_ms,
                "tc": json.dumps(tool_calls),
                "outcome": outcome,
            },
        )

    async def get_trace_by_request_id(
        self, request_id: str, user_id: uuid.UUID
    ) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                text(
                    "select t.id, t.session_id, t.request_id, t.model, t.input_tokens, "
                    "t.output_tokens, t.latency_ms, t.tool_calls, t.outcome, t.created_at "
                    "from app.agent_traces t "
                    "join app.chat_sessions s on s.id = t.session_id "
                    "where t.request_id = :rid and s.user_id = :uid "
                    "order by t.id desc limit 1"
                ),
                {"rid": request_id, "uid": user_id},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def commit(self) -> None:
        await self.session.commit()
