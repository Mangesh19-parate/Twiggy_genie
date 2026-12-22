import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from groq import AsyncGroq, BadRequestError, RateLimitError

from app.core.config import get_settings
from app.core.errors import AppError


@dataclass
class LLMToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    rate_limit_wait_ms: int = 0


class LLMClientProto(Protocol):
    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_override: str | None = None,
    ) -> LLMResponse: ...


def _retry_after_seconds(err: RateLimitError) -> float:
    resp = getattr(err, "response", None)
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 1.0


class GroqLLMClient:
    """Rate-limit-aware Groq client with retry-after wait and fallback model."""

    def __init__(self, api_key: str | None = None) -> None:
        settings = get_settings()
        key = api_key if api_key is not None else settings.groq_api_key
        self._client = AsyncGroq(api_key=key) if key else None
        self.primary_model = settings.groq_model
        self.fallback_model = settings.groq_fallback_model

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_override: str | None = None,
    ) -> LLMResponse:
        if self._client is None:
            raise AppError(
                "LLM_UNCONFIGURED",
                "GROQ_API_KEY is not configured.",
                status_code=503,
            )

        primary = model_override or self.primary_model
        candidates = [primary]
        if self.fallback_model and self.fallback_model != primary:
            candidates.append(self.fallback_model)

        waited_ms = 0
        last_retry_after = 5
        for idx, model in enumerate(candidates):
            for attempt in range(2):
                try:
                    resp = await self._client.chat.completions.create(
                        model=model,
                        messages=cast(Any, messages),
                        tools=cast(Any, tools),
                        tool_choice="auto",
                        parallel_tool_calls=False,
                        temperature=0.2,
                    )
                    choice = resp.choices[0].message
                    parsed_calls: list[LLMToolCall] = []
                    for tc in choice.tool_calls or []:
                        try:
                            args = json.loads(tc.function.arguments or "{}")
                        except json.JSONDecodeError:
                            args = {"__invalid_json__": tc.function.arguments}
                        parsed_calls.append(
                            LLMToolCall(
                                id=tc.id,
                                name=tc.function.name,
                                arguments=args if isinstance(args, dict) else {},
                            )
                        )
                    usage = getattr(resp, "usage", None)
                    return LLMResponse(
                        content=choice.content or "",
                        tool_calls=parsed_calls,
                        model=model,
                        input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
                        output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
                        rate_limit_wait_ms=waited_ms,
                    )
                except RateLimitError as err:
                    delay = _retry_after_seconds(err)
                    last_retry_after = max(1, round(delay))
                    if attempt == 0 and delay <= 5.0:
                        await asyncio.sleep(delay)
                        waited_ms += int(delay * 1000)
                        continue
                    if idx + 1 < len(candidates):
                        break
                    raise AppError(
                        "RATE_LIMITED",
                        f"Genie is busy. Retry in {last_retry_after} seconds.",
                        status_code=429,
                        details={"retry_after": last_retry_after},
                    ) from err
                except BadRequestError as err:
                    if attempt == 0:
                        continue
                    if idx + 1 < len(candidates):
                        break
                    raise AppError(
                        "LLM_ERROR",
                        "Model tool call failed validation; please rephrase.",
                        status_code=502,
                    ) from err

        raise AppError(
            "RATE_LIMITED",
            f"Genie is busy. Retry in {last_retry_after} seconds.",
            status_code=429,
            details={"retry_after": last_retry_after},
        )
