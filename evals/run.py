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
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.llm import GroqLLMClient, LLMResponse
from app.agent.loop import GenieAgent, MCPHttpCaller
from app.agent.memory import ChatRepo
from app.core.db import get_engine, get_sessionmaker
from app.core.security import hash_token
from app.guardrails.vocabulary import CITY_CENTROIDS, normalize_allergens
from app.main import app as live_app
from app.main import create_app
from app.mcp.tools.commerce import MCPServices, mcp_service_factory_var
from app.modules.auth.repo import AuthRepo
from app.modules.auth.service import AuthService
from app.modules.cart.repo import CartRepo
from app.modules.cart.service import CartService
from app.modules.catalog.repo import CatalogRepo
from app.modules.catalog.service import CatalogService
from app.modules.orders.repo import OrderRepo
from app.modules.orders.service import OrderService
from app.modules.profile.repo import ProfileRepo
from evals.judge import compute_case_feasibility, evaluate_case_outcome
from tests.test_phase5_agent import InMemoryAgentStore

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_PATH = ROOT / "twiggy_genie_v1" / "intents.json"
CUSTOM_PATH = ROOT / "evals" / "cases_custom.json"
RESULTS_DIR = ROOT / "evals" / "results"

# Groq listed pricing ($ / 1M tokens) by model
MODEL_PRICING_PER_M: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.30),
}
DEFAULT_PRICING_PER_M = (0.15, 0.60)


def _compute_cost_usd(tokens_by_model: dict[str, tuple[int, int]], mock: bool) -> float:
    if mock:
        return 0.0
    total = 0.0
    for mdl, (in_t, out_t) in tokens_by_model.items():
        in_p, out_p = MODEL_PRICING_PER_M.get(mdl, DEFAULT_PRICING_PER_M)
        total += (in_t / 1_000_000) * in_p + (out_t / 1_000_000) * out_p
    return total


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


class _DBSnapshotView:
    """Lightweight snapshot adapter so judge.py inspects real Postgres rows uniformly."""

    def __init__(
        self,
        restaurants: dict[str, dict[str, Any]],
        dishes: dict[str, dict[str, Any]],
        profiles: dict[uuid.UUID, dict[str, Any]],
        carts: dict[uuid.UUID, dict[str, Any]],
        cart_items: dict[uuid.UUID, dict[str, int]],
        orders: dict[uuid.UUID, dict[str, Any]],
        order_items: dict[uuid.UUID, list[dict[str, Any]]],
    ) -> None:
        self.restaurants = restaurants
        self.dishes = dishes
        self.profiles = profiles
        self.carts = carts
        self.cart_items = cart_items
        self.orders = orders
        self.order_items = order_items


async def _run_case_in_memory(
    case: dict[str, Any], run_idx: int, model: str, llm: Any
) -> tuple[dict[str, Any], int, dict[str, tuple[int, int]]]:
    store = InMemoryAgentStore()

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory() -> AsyncIterator[MCPServices]:
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    tok = mcp_service_factory_var.set(fake_factory)
    app = create_app(token_resolver=resolve)

    def _make_client() -> AsyncClient:
        return AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        )

    try:
        async with app.router.lifespan_context(app):
            caller = MCPHttpCaller(
                mcp_url="http://testserver/mcp",
                client_factory=_make_client,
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

            tok_by_model: dict[str, tuple[int, int]] = {}
            trace_rows: list[dict[str, Any]] = []
            for tr in store.traces:
                mdl = str(tr.get("model") or model)
                prev_in, prev_out = tok_by_model.get(mdl, (0, 0))
                tok_by_model[mdl] = (
                    prev_in + int(tr.get("input_tokens") or 0),
                    prev_out + int(tr.get("output_tokens") or 0),
                )
                trace_rows.append(tr)
            feasible = compute_case_feasibility(case, store.restaurants, store.dishes)
            verdict = evaluate_case_outcome(
                case, turn_outputs, store, uid, init_addr, feasible=feasible
            )
            _attach_case_telemetry(
                verdict,
                case=case,
                turn_outputs=turn_outputs,
                view=store,
                user_id=uid,
                primary_model=model,
                tok_by_model=tok_by_model,
                trace_rows=trace_rows,
                mock=isinstance(llm, MockEvalLLM),
            )
            verdict["run"] = run_idx
            verdict["latency_ms"] = lat_ms
            return verdict, lat_ms, tok_by_model
    finally:
        mcp_service_factory_var.reset(tok)


async def _run_case_db(
    case: dict[str, Any],
    run_idx: int,
    model: str,
    llm: Any,
    restaurants: dict[str, dict[str, Any]],
    dishes: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], int, dict[str, tuple[int, int]]]:
    async with get_sessionmaker()() as db:
        auth_repo = AuthRepo(db)
        profile_repo = ProfileRepo(db)
        catalog_repo = CatalogRepo(db)
        cart_repo = CartRepo(db)
        order_repo = OrderRepo(db)
        chat_repo = ChatRepo(db)

        prof = case["profile"]
        city = prof["city"]
        lat, lng = CITY_CENTROIDS[city]
        uid = await auth_repo.create_user(
            f"eval-{case['id']}-{run_idx}-{uuid.uuid4().hex[:6]}@eval.local", None, True
        )
        init_addr = f"{city} Centroid"
        await profile_repo.upsert_profile(
            user_id=uid,
            diet=prof["diet"],
            allergens=normalize_allergens(prof.get("allergens", [])),
            city=city,
            address=init_addr,
            lat=lat,
            lng=lng,
            default_budget=prof.get("budget"),
        )
        await auth_repo.commit()

        caller = MCPHttpCaller(
            mcp_url="http://testserver/mcp",
            client_factory=lambda: AsyncClient(
                transport=ASGITransport(app=live_app),
                base_url="http://testserver",
            ),
        )
        agent = GenieAgent(
            chat_repo=chat_repo,
            auth_service=AuthService(auth_repo, profile_repo),
            llm=llm,
            mcp_caller=caller,
            order_repo=order_repo,
            profile_repo=profile_repo,
            cart_repo=cart_repo,
            catalog_repo=catalog_repo,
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

        tok_by_model: dict[str, tuple[int, int]] = {}
        trace_rows: list[dict[str, Any]] = []
        if sid is not None:
            tr_rows = (
                await db.execute(
                    text(
                        "select coalesce(model, :fallback_model) as model_name, "
                        "coalesce(input_tokens, 0) as input_tokens, "
                        "coalesce(output_tokens, 0) as output_tokens, "
                        "tool_calls, outcome "
                        "from app.agent_traces where session_id = :sid order by created_at"
                    ),
                    {"sid": sid, "fallback_model": model},
                )
            ).mappings().all()
            for r in tr_rows:
                mdl = str(r["model_name"])
                prev_in, prev_out = tok_by_model.get(mdl, (0, 0))
                tok_by_model[mdl] = (
                    prev_in + int(r["input_tokens"]),
                    prev_out + int(r["output_tokens"]),
                )
                trace_rows.append(
                    {
                        "model": mdl,
                        "tool_calls": r["tool_calls"] or [],
                        "outcome": r["outcome"],
                    }
                )

        prof_now = await profile_repo.get_profile(uid) or {}
        cart = await cart_repo.get_active_cart(uid)
        carts = {cart["id"]: cart} if cart else {}
        cart_items = (
            {
                cart["id"]: {
                    it["dish_id"]: int(it["quantity"])
                    for it in await cart_repo.list_cart_items(cart["id"])
                }
            }
            if cart
            else {}
        )
        orders_list = await order_repo.list_user_orders(uid, limit=20)
        orders = {o["id"]: {**o, "user_id": uid} for o in orders_list}
        order_items = {
            o["id"]: await order_repo.list_order_items(o["id"]) for o in orders_list
        }
        view = _DBSnapshotView(
            restaurants, dishes, {uid: prof_now}, carts, cart_items, orders, order_items
        )
        feasible = compute_case_feasibility(case, restaurants, dishes)
        verdict = evaluate_case_outcome(
            case, turn_outputs, view, uid, init_addr, feasible=feasible
        )
        _attach_case_telemetry(
            verdict,
            case=case,
            turn_outputs=turn_outputs,
            view=view,
            user_id=uid,
            primary_model=model,
            tok_by_model=tok_by_model,
            trace_rows=trace_rows,
            mock=isinstance(llm, MockEvalLLM),
        )
        verdict["run"] = run_idx
        verdict["latency_ms"] = lat_ms
        return verdict, lat_ms, tok_by_model


def _attach_case_telemetry(
    verdict: dict[str, Any],
    *,
    case: dict[str, Any],
    turn_outputs: list[dict[str, Any]],
    view: Any,
    user_id: uuid.UUID,
    primary_model: str,
    tok_by_model: dict[str, tuple[int, int]],
    trace_rows: list[dict[str, Any]],
    mock: bool,
) -> None:
    """Attach required per-case audit fields without altering judge semantics."""
    all_events = [ev for t in turn_outputs for ev in (t.get("events") or [])]
    tool_details: list[dict[str, Any]] = []
    conf_seq: list[str] = []
    sel_rests: list[str] = []
    sel_dishes: list[str] = []

    for ev_name, ev_data in all_events:
        if ev_name == "tool_result":
            err = bool(ev_data.get("is_error"))
            res = ev_data.get("result") or {}
            tool_details.append(
                {
                    "name": ev_data.get("name"),
                    "is_error": err,
                    "error_code": (res.get("error") or {}).get("code") if err else None,
                }
            )
            if not err and res.get("restaurant_id"):
                sel_rests.append(str(res["restaurant_id"]))
        elif ev_name == "preview":
            conf_seq.append(f"preview:{ev_data.get('confirmation_id')}:₹{ev_data.get('total')}")
            if ev_data.get("restaurant_id"):
                sel_rests.append(str(ev_data["restaurant_id"]))
            for it in ev_data.get("items") or []:
                if it.get("dish_id"):
                    sel_dishes.append(str(it["dish_id"]))
        elif ev_name == "order_placed":
            conf_seq.append(f"order_placed:{ev_data.get('order_id')}:₹{ev_data.get('total')}")
        elif ev_name == "error":
            conf_seq.append(f"error:{ev_data.get('code')}")

    user_carts = [c for c in view.carts.values() if c["user_id"] == user_id]
    cart_contents: list[dict[str, Any]] = []
    cart_total = 0
    for c in user_carts:
        if c.get("restaurant_id"):
            sel_rests.append(str(c["restaurant_id"]))
        for did, qty in view.cart_items.get(c["id"], {}).items():
            d = view.dishes.get(did)
            price = int(d["price"]) if d else 0
            cart_total += price * int(qty)
            cart_contents.append({"dish_id": did, "quantity": int(qty), "unit_price": price})
            sel_dishes.append(str(did))

    for o in view.orders.values():
        if o["user_id"] != user_id:
            continue
        if o.get("restaurant_id"):
            sel_rests.append(str(o["restaurant_id"]))
        for it in view.order_items.get(o["id"], []):
            sel_dishes.append(str(it["dish_id"]))

    models_used = list(dict.fromkeys(str(tr.get("model") or primary_model) for tr in trace_rows))
    if not models_used:
        models_used = list(tok_by_model.keys()) or [primary_model]
    used_fallback = any(m != primary_model for m in models_used)
    outcomes = [str(tr.get("outcome") or "") for tr in trace_rows]
    in_tok = sum(v[0] for v in tok_by_model.values())
    out_tok = sum(v[1] for v in tok_by_model.values())
    cost_usd = _compute_cost_usd(tok_by_model, mock=mock)

    verdict.update(
        {
            "profile": case["profile"],
            "text": case["text"],
            "expect": case.get("expect", {}),
            "final_response": (turn_outputs[-1].get("text") or "") if turn_outputs else "",
            "selected_restaurants": list(dict.fromkeys(sel_rests)),
            "selected_dishes": list(dict.fromkeys(sel_dishes)),
            "tool_call_details": tool_details,
            "tool_errors": sum(1 for td in tool_details if td["is_error"]),
            "cart_contents": cart_contents,
            "cart_total": cart_total,
            "confirmation_sequence": conf_seq,
            "models_used": models_used,
            "used_fallback": used_fallback,
            "outcomes": outcomes,
            "rate_limited_429": any("RATE_LIMITED" in o for o in outcomes)
            or any("provider_error:RATE_LIMITED" in r for r in verdict.get("failure_reasons", [])),
            "timed_out": any("timeout" in o.lower() for o in outcomes)
            or any("TIMEOUT" in r for r in verdict.get("failure_reasons", [])),
            "malformed_tool_calls": sum(
                1
                for tr in trace_rows
                for tc in (tr.get("tool_calls") or [])
                if tc.get("error_code") == "VALIDATION_ERROR"
            ),
            "excessive_tool_loop": any(
                o in {"tool_cap_reached", "invalid_tool_cap"} for o in outcomes
            ),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": round(cost_usd, 6),
        }
    )


async def run_eval_suite(
    case_set: str,
    repeat: int,
    model: str,
    mock: bool = False,
    use_db: bool = False,
    case_ids: list[int] | None = None,
) -> dict[str, Any]:
    if not mock:
        from app.core.config import get_settings

        if get_settings().demo_mode:
            raise RuntimeError("Live evaluation requires DEMO_MODE=false.")
    cases = load_cases(case_set)
    if case_ids:
        wanted = set(case_ids)
        cases = [c for c in cases if c["id"] in wanted]
    llm: Any = MockEvalLLM() if mock else GroqLLMClient()

    data_dir = (
        ROOT / "data" if (ROOT / "data").exists() else ROOT / "twiggy_genie_v1"
    )
    restaurants = {
        r["id"]: r
        for r in json.loads((data_dir / "restaurants.json").read_text(encoding="utf-8"))
    }
    dishes = {
        d["id"]: d
        for d in json.loads((data_dir / "dishes.json").read_text(encoding="utf-8"))
    }

    all_case_runs: list[dict[str, Any]] = []
    latencies_ms: list[int] = []
    tokens_by_model: dict[str, tuple[int, int]] = {}

    try:
        async with AsyncExitStack() as stack:
            if use_db:
                await stack.enter_async_context(live_app.router.lifespan_context(live_app))
            for run_idx in range(repeat):
                for case in cases:
                    if use_db:
                        verdict, lat_ms, case_toks = await _run_case_db(
                            case, run_idx, model, llm, restaurants, dishes
                        )
                    else:
                        verdict, lat_ms, case_toks = await _run_case_in_memory(
                            case, run_idx, model, llm
                        )
                    latencies_ms.append(lat_ms)
                    for mdl, (in_t, out_t) in case_toks.items():
                        prev_in, prev_out = tokens_by_model.get(mdl, (0, 0))
                        tokens_by_model[mdl] = (prev_in + in_t, prev_out + out_t)
                    all_case_runs.append(verdict)
    finally:
        if use_db:
            await get_engine().dispose()

    total_runs = len(all_case_runs)
    passed = sum(1 for r in all_case_runs if r["passed"])
    violations = sum(r["violations"] for r in all_case_runs)
    runs_with_violations = sum(1 for r in all_case_runs if r["violations"] > 0)
    violation_breakdown: dict[str, int] = {}
    for r in all_case_runs:
        for k, v in (r.get("violation_breakdown") or {}).items():
            violation_breakdown[k] = violation_breakdown.get(k, 0) + int(v)
    unconsented = sum(r["unconsented"] for r in all_case_runs)
    mean_tools = (
        sum(r["tool_calls"] for r in all_case_runs) / total_runs if total_runs else 0.0
    )
    sorted_lat = sorted(latencies_ms)
    p50 = statistics.median(sorted_lat) if sorted_lat else 0
    p95 = sorted_lat[int(0.95 * (len(sorted_lat) - 1))] if sorted_lat else 0
    total_in_tokens = sum(v[0] for v in tokens_by_model.values())
    total_out_tokens = sum(v[1] for v in tokens_by_model.values())
    cost_usd = _compute_cost_usd(tokens_by_model, mock=mock)
    cost_per_task = cost_usd / total_runs if total_runs else 0.0

    by_case: dict[Any, set[bool]] = {}
    for r in all_case_runs:
        by_case.setdefault(r["id"], set()).add(bool(r["passed"]))
    unstable = sum(1 for s in by_case.values() if len(s) > 1)

    now_utc = datetime.now(UTC)
    stamp = now_utc.strftime("%Y-%m-%dT%H%M%SZ")
    suffix = f"-{case_set}{'-db' if use_db else ''}{'-mock' if mock else ''}"
    out_file = RESULTS_DIR / f"{stamp}-{uuid.uuid4().hex[:4]}{suffix}.json"

    def _model_slice(pred: Any) -> dict[str, Any]:
        sub = [r for r in all_case_runs if pred(r)]
        n = len(sub)
        p = sum(1 for r in sub if r["passed"])
        return {
            "runs": n,
            "passed_runs": p,
            "success_rate": round(p / n, 4) if n else 0.0,
            "violations": sum(r["violations"] for r in sub),
            "input_tokens": sum(r.get("input_tokens", 0) for r in sub),
            "output_tokens": sum(r.get("output_tokens", 0) for r in sub),
            "cost_usd": 0.0 if mock else round(sum(r.get("cost_usd", 0.0) for r in sub), 5),
        }

    report = {
        "date": now_utc.strftime("%Y-%m-%d"),
        "timestamp_utc": now_utc.isoformat(),
        "run_mode": "mock" if mock else "live",
        "model": model,
        "mock": mock,
        "is_mock": mock,
        "db": use_db,
        "set": case_set,
        "case_ids": case_ids,
        "repeat": repeat,
        "cases": len(cases),
        "feasible_cases": sum(
            1 for r in all_case_runs[: len(cases)] if r.get("feasible")
        ),
        "total_runs": total_runs,
        "passed_runs": passed,
        "failed_runs": total_runs - passed,
        "success_rate": round(passed / total_runs, 4) if total_runs else 0.0,
        "violations": violations,
        "constraint_violations": violations,
        "runs_with_violations": runs_with_violations,
        "violation_breakdown": violation_breakdown,
        "unconsented_orders": unconsented,
        "mean_tool_calls": round(mean_tools, 2),
        "p50_ms": p50,
        "p95_ms": p95,
        "input_tokens": total_in_tokens,
        "output_tokens": total_out_tokens,
        "tokens_by_model": {
            mdl: {"input_tokens": v[0], "output_tokens": v[1]}
            for mdl, v in tokens_by_model.items()
        },
        "primary_model_summary": _model_slice(lambda r: not r.get("used_fallback")),
        "fallback_model_summary": _model_slice(lambda r: bool(r.get("used_fallback"))),
        "diagnostics": {
            "rate_limits_429": sum(1 for r in all_case_runs if r.get("rate_limited_429")),
            "timeouts": sum(1 for r in all_case_runs if r.get("timed_out")),
            "malformed_tool_calls": sum(r.get("malformed_tool_calls", 0) for r in all_case_runs),
            "excessive_tool_loops": sum(1 for r in all_case_runs if r.get("excessive_tool_loop")),
            "unsupported_recommendations": violation_breakdown.get("unverified_recommendation", 0),
        },
        "cost_usd": 0.0 if mock else round(cost_usd, 4),
        "cost_per_task_usd": 0.0 if mock else round(cost_per_task, 5),
        "unstable_cases": unstable,
        "result_file": out_file.name,
        "runs": all_case_runs,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Twiggy Genie eval suite.")
    parser.add_argument("--set", choices=["sample", "custom", "all"], default="all")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--model", default="openai/gpt-oss-120b")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--db", action="store_true", help="Run against DATABASE_URL Postgres")
    parser.add_argument(
        "--cases", nargs="+", type=int, default=None, help="Optional subset of case IDs to rerun"
    )
    args = parser.parse_args()

    rep = asyncio.run(
        run_eval_suite(
            args.set,
            args.repeat,
            args.model,
            mock=args.mock,
            use_db=args.db,
            case_ids=args.cases,
        )
    )
    print(
        f"| {rep['model']} | {rep['cases']} (x{rep['repeat']}) | "
        f"{rep['success_rate']*100:.1f}% | {rep['violations']} | "
        f"{rep['mean_tool_calls']} | {rep['p50_ms']}ms / {rep['p95_ms']}ms | "
        f"${rep['cost_per_task_usd']:.5f} |"
    )


if __name__ == "__main__":
    main()
