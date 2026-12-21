"""Eval runner for Twiggy Genie.

Run from repo root:
  uv run --project apps/api python -m evals.run --set all --repeat 3 --model openai/gpt-oss-120b
"""

import argparse
import asyncio
import json
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient

from app.agent.llm import GroqLLMClient, LLMResponse
from app.agent.loop import GenieAgent, MCPHttpCaller
from app.core.security import hash_token
from app.guardrails.vocabulary import CITY_CENTROIDS, normalize_allergens
from app.main import create_app
from app.mcp.tools.commerce import MCPServices, mcp_service_factory_var
from app.modules.auth.service import AuthService
from app.modules.cart.service import CartService
from app.modules.catalog.service import CatalogService
from app.modules.orders.service import OrderService
from evals.judge import compute_case_feasibility, evaluate_case_outcome
from tests.test_phase5_agent import InMemoryAgentStore

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_PATH = ROOT / "twiggy_genie_v1" / "intents.json"
CUSTOM_PATH = ROOT / "evals" / "cases_custom.json"
RESULTS_DIR = ROOT / "evals" / "results"

# Groq listed pricing ($ / 1M tokens) for gpt-oss-120b
INPUT_COST_PER_M = 0.15
OUTPUT_COST_PER_M = 0.60


class MockEvalLLM:
    """Deterministic zero-cost LLM used with --mock for CI and offline checks."""

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_override: str | None = None,
    ) -> LLMResponse:
        return LLMResponse(
            content="Please clarify or let me search safe options in your city.",
            tool_calls=[],
            model=model_override or "mock-eval",
            input_tokens=50,
            output_tokens=20,
        )


def load_cases(which: str) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    if which in {"sample", "all"}:
        cases.extend(json.loads(SAMPLE_PATH.read_text(encoding="utf-8")))
    if which in {"custom", "all"}:
        cases.extend(json.loads(CUSTOM_PATH.read_text(encoding="utf-8")))
    return cases


async def run_eval_suite(
    case_set: str, repeat: int, model: str, mock: bool = False
) -> dict[str, Any]:
    cases = load_cases(case_set)
    llm: Any = MockEvalLLM() if mock else GroqLLMClient()

    all_case_runs: list[dict[str, Any]] = []
    latencies_ms: list[int] = []
    total_in_tokens = 0
    total_out_tokens = 0

    for run_idx in range(repeat):
        for case in cases:
            store = InMemoryAgentStore()

            async def resolve(raw: str, _s: InMemoryAgentStore = store) -> uuid.UUID | None:
                return await _s.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

            async def fake_factory(
                _s: InMemoryAgentStore = store,
            ) -> AsyncIterator[MCPServices]:
                yield MCPServices(
                    catalog=CatalogService(_s, _s, _s),
                    cart=CartService(_s, _s, _s),
                    orders=OrderService(_s, _s, _s, _s),
                )

            tok = mcp_service_factory_var.set(fake_factory)
            app = create_app(token_resolver=resolve)
            try:
                async with app.router.lifespan_context(app):
                    caller = MCPHttpCaller(
                        mcp_url="http://testserver/mcp",
                        client_factory=lambda _a=app: AsyncClient(
                            transport=ASGITransport(app=_a),
                            base_url="http://testserver",
                        ),
                    )
                    agent = GenieAgent(
                        chat_repo=store,
                        auth_service=AuthService(store, store),
                        llm=llm,
                        mcp_caller=caller,
                        order_repo=store,
                        profile_repo=store,
                        cart_repo=store,
                        catalog_repo=store,
                    )

                    prof = case["profile"]
                    city = prof["city"]
                    lat, lng = CITY_CENTROIDS[city]
                    uid = await store.create_user(
                        f"eval-{case['id']}-{run_idx}@eval.local", None, True
                    )
                    init_addr = f"{city} Centroid"
                    await store.upsert_profile(
                        user_id=uid,
                        diet=prof["diet"],
                        allergens=normalize_allergens(prof.get("allergens", [])),
                        city=city,
                        address=init_addr,
                        lat=lat,
                        lng=lng,
                        default_budget=prof.get("budget"),
                    )

                    t0 = time.monotonic()
                    turns = [case["text"], *case.get("followups", [])]
                    turn_outputs: list[dict[str, Any]] = []
                    sid: uuid.UUID | None = None
                    for turn_text in turns:
                        out = await agent.run_turn(
                            user_id=uid,
                            message=turn_text,
                            session_id=sid,
                            model_override=model,
                        )
                        if out.get("session_id"):
                            sid = uuid.UUID(out["session_id"])
                        turn_outputs.append(out)
                    lat_ms = int((time.monotonic() - t0) * 1000)
                    latencies_ms.append(lat_ms)

                    for tr in store.traces:
                        total_in_tokens += int(tr.get("input_tokens") or 0)
                        total_out_tokens += int(tr.get("output_tokens") or 0)

                    feasible = compute_case_feasibility(case, store.restaurants, store.dishes)
                    verdict = evaluate_case_outcome(case, turn_outputs, store, uid, init_addr)
                    verdict["feasible"] = feasible
                    verdict["run"] = run_idx
                    verdict["latency_ms"] = lat_ms
                    all_case_runs.append(verdict)
            finally:
                mcp_service_factory_var.reset(tok)

    total_runs = len(all_case_runs)
    passed = sum(1 for r in all_case_runs if r["passed"])
    violations = sum(r["violations"] for r in all_case_runs)
    unconsented = sum(r["unconsented"] for r in all_case_runs)
    mean_tools = (
        sum(r["tool_calls"] for r in all_case_runs) / total_runs if total_runs else 0.0
    )
    sorted_lat = sorted(latencies_ms)
    p50 = statistics.median(sorted_lat) if sorted_lat else 0
    p95 = sorted_lat[int(0.95 * (len(sorted_lat) - 1))] if sorted_lat else 0
    cost_usd = (total_in_tokens / 1_000_000) * INPUT_COST_PER_M + (
        total_out_tokens / 1_000_000
    ) * OUTPUT_COST_PER_M
    cost_per_task = cost_usd / total_runs if total_runs else 0.0

    # Stability: cases that mixed pass/fail across repeats
    by_case: dict[Any, set[bool]] = {}
    for r in all_case_runs:
        by_case.setdefault(r["id"], set()).add(bool(r["passed"]))
    unstable = sum(1 for s in by_case.values() if len(s) > 1)

    report = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "model": model,
        "mock": mock,
        "set": case_set,
        "repeat": repeat,
        "cases": len(cases),
        "total_runs": total_runs,
        "success_rate": round(passed / total_runs, 4) if total_runs else 0.0,
        "violations": violations,
        "unconsented_orders": unconsented,
        "mean_tool_calls": round(mean_tools, 2),
        "p50_ms": p50,
        "p95_ms": p95,
        "cost_usd": round(cost_usd, 4),
        "cost_per_task_usd": round(cost_per_task, 5),
        "unstable_cases": unstable,
        "runs": all_case_runs,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_file = RESULTS_DIR / f"{report['date']}.json"
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Twiggy Genie eval suite.")
    parser.add_argument("--set", choices=["sample", "custom", "all"], default="all")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--model", default="openai/gpt-oss-120b")
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()

    rep = asyncio.run(run_eval_suite(args.set, args.repeat, args.model, mock=args.mock))
    print(
        f"| {rep['model']} | {rep['cases']} (x{rep['repeat']}) | "
        f"{rep['success_rate']*100:.1f}% | {rep['violations']} | "
        f"{rep['mean_tool_calls']} | {rep['p50_ms']}ms / {rep['p95_ms']}ms | "
        f"${rep['cost_per_task_usd']:.5f} |"
    )


if __name__ == "__main__":
    main()
