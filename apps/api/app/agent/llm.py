import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import httpx
from groq import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncGroq,
    BadRequestError,
    RateLimitError,
)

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
                                arguments=(
                                    args
                                    if isinstance(args, dict)
                                    else {"__invalid_json__": tc.function.arguments}
                                ),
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
                except (APITimeoutError, httpx.TimeoutException, TimeoutError) as err:
                    if attempt == 0:
                        continue
                    if idx + 1 < len(candidates):
                        break
                    raise AppError(
                        "LLM_TIMEOUT",
                        "AI provider timed out; please try again.",
                        status_code=504,
                    ) from err
                except (APIConnectionError, APIStatusError) as err:
                    if attempt == 0:
                        continue
                    if idx + 1 < len(candidates):
                        break
                    raise AppError(
                        "LLM_UNAVAILABLE",
                        "AI provider is temporarily unavailable; please try again.",
                        status_code=503,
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

    async def stream_complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_override: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream real incremental text deltas, falling back safely before output starts."""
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
                emitted_text = False
                try:
                    stream = await self._client.chat.completions.create(
                        model=model,
                        messages=cast(Any, messages),
                        tools=cast(Any, tools),
                        tool_choice="auto",
                        parallel_tool_calls=False,
                        temperature=0.2,
                        stream=True,
                    )
                    content_parts: list[str] = []
                    tc_acc: dict[int, dict[str, str]] = {}
                    in_tok = 0
                    out_tok = 0
                    async for chunk in stream:
                        x_groq = getattr(chunk, "x_groq", None)
                        usage = getattr(chunk, "usage", None) or getattr(
                            x_groq, "usage", None
                        )
                        if usage is not None:
                            in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                            out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
                        choices = getattr(chunk, "choices", None) or []
                        if not choices:
                            continue
                        delta = choices[0].delta
                        piece = getattr(delta, "content", None)
                        if piece:
                            emitted_text = True
                            content_parts.append(piece)
                            yield {"type": "text_delta", "delta": piece}
                        for tc_delta in getattr(delta, "tool_calls", None) or []:
                            slot = tc_acc.setdefault(
                                int(getattr(tc_delta, "index", 0) or 0),
                                {"id": "", "name": "", "arguments": ""},
                            )
                            if getattr(tc_delta, "id", None):
                                slot["id"] = str(tc_delta.id)
                            fn = getattr(tc_delta, "function", None)
                            if fn is not None:
                                if getattr(fn, "name", None):
                                    slot["name"] += str(fn.name)
                                if getattr(fn, "arguments", None):
                                    slot["arguments"] += str(fn.arguments)

                    parsed_calls: list[LLMToolCall] = []
                    for tc_idx in sorted(tc_acc):
                        slot = tc_acc[tc_idx]
                        try:
                            args = json.loads(slot["arguments"] or "{}")
                        except json.JSONDecodeError:
                            args = {"__invalid_json__": slot["arguments"]}
                        parsed_calls.append(
                            LLMToolCall(
                                id=slot["id"] or f"call_{tc_idx}",
                                name=slot["name"],
                                arguments=(
                                    args
                                    if isinstance(args, dict)
                                    else {"__invalid_json__": slot["arguments"]}
                                ),
                            )
                        )
                    yield {
                        "type": "complete",
                        "response": LLMResponse(
                            content="".join(content_parts),
                            tool_calls=parsed_calls,
                            model=model,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            rate_limit_wait_ms=waited_ms,
                        ),
                    }
                    return
                except RateLimitError as err:
                    if emitted_text:
                        raise AppError(
                            "RATE_LIMITED",
                            "AI stream interrupted by rate limit.",
                            status_code=429,
                        ) from err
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
                except (APITimeoutError, httpx.TimeoutException, TimeoutError) as err:
                    if not emitted_text and attempt == 0:
                        continue
                    if not emitted_text and idx + 1 < len(candidates):
                        break
                    raise AppError(
                        "LLM_TIMEOUT",
                        "AI provider timed out; please try again.",
                        status_code=504,
                    ) from err
                except (APIConnectionError, APIStatusError) as err:
                    if not emitted_text and attempt == 0:
                        continue
                    if not emitted_text and idx + 1 < len(candidates):
                        break
                    raise AppError(
                        "LLM_UNAVAILABLE",
                        "AI provider is temporarily unavailable; please try again.",
                        status_code=503,
                    ) from err
                except BadRequestError as err:
                    if not emitted_text and attempt == 0:
                        continue
                    if not emitted_text and idx + 1 < len(candidates):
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
