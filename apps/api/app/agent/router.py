import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.loop import GenieAgent
from app.agent.memory import ChatRepo
from app.core.db import get_db
from app.core.errors import AppError
from app.modules.auth.deps import get_genie_agent, require_session_user

router = APIRouter(prefix="/api", tags=["agent"])


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: uuid.UUID | None = None


@router.post("/chat")
async def chat(
    body: ChatRequest,
    user_id: uuid.UUID = Depends(require_session_user),
    agent: GenieAgent = Depends(get_genie_agent),
) -> StreamingResponse:
    async def event_stream() -> AsyncIterator[str]:
        async for event_name, data in agent.stream_turn(
            user_id=user_id,
            message=body.message,
            session_id=body.session_id,
        ):
            payload = {"event": event_name, "data": data}
            yield f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def get_chat_repo(db=Depends(get_db)) -> ChatRepo:
    return ChatRepo(db)


@router.get("/traces/{request_id}")
async def get_trace(
    request_id: str,
    user_id: uuid.UUID = Depends(require_session_user),
    chat_repo: ChatRepo = Depends(get_chat_repo),
) -> dict[str, Any]:
    trace = await chat_repo.get_trace_by_request_id(request_id, user_id)
    if trace is None:
        raise AppError("NOT_FOUND", "Trace not found.", status_code=404)
    return trace
