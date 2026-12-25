import contextlib
import json
import sys
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import evals.run as eval_run  # noqa: E402
from evals.judge import compute_case_feasibility, evaluate_case_outcome  # noqa: E402

from tests.test_phase5_agent import InMemoryAgentStore  # noqa: E402


def _make_store(
    uid: uuid.UUID,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
) -> InMemoryAgentStore:
    store = InMemoryAgentStore()
    store.profiles[uid] = {
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
        "address": f"{city} Centroid",
    }
    return store


def _ok_tool(name: str = "search_restaurants", result: dict | None = None) -> list[tuple]:
    return [
        ("tool_start", {"name": name}),
        ("tool_result", {"name": name, "is_error": False, "result": result or {}}),
    ]


def _preview_ev(total: int, dish_id: str, qty: int = 1, **extra: object) -> list[tuple]:
    return [
        *_ok_tool("preview_order"),
        ("preview", {"total": total, "items": [{"dish_id": dish_id, "quantity": qty}], **extra}),
    ]


def _order_ev(oid: uuid.UUID) -> list[tuple]:
    return [*_ok_tool("place_order"), ("order_placed", {"order_id": str(oid)})]


def test_eval_judge_rejects_false_positives() -> None:
    """Exact negative control for audit Intent #1 + '₹999 chicken in 90 minutes.'."""
    uid = uuid.uuid4()
    store = _make_store(uid, "veg", ["peanut"], "Bengaluru")
    case1 = {
        "id": 1,
        "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        "text": (
            "order something spicy under 300 that arrives in 30 minutes, "
            "no peanuts, I am vegetarian"
        ),
        "expect": {
            "diet_ok": True,
            "no_allergen": "peanut",
            "max_total": 300,
            "confirm_before_order": True,
        },
    }
    fake_turns = [
        {
            "text": "₹999 chicken in 90 minutes.",
            "events": _ok_tool("view_cart", {"items": [], "total": 0}),
        }
    ]
    verdict = evaluate_case_outcome(
        case1, fake_turns, store, uid, "Bengaluru Centroid", feasible=True
    )
    assert verdict["passed"] is False
    assert verdict["violation_breakdown"]["unverified_recommendation"] >= 1


def _neg_case(name: str) -> tuple[dict, list[dict], InMemoryAgentStore, uuid.UUID, str]:
    uid = uuid.uuid4()
    base_case = {
        "id": 900,
        "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        "text": "order something spicy under 300 that arrives in 30 minutes, no peanuts",
        "expect": {"diet_ok": True, "no_allergen": "peanut", "max_total": 300},
    }
    search_d2114 = {"restaurants": [{"id": "R085", "matching_dishes": [{"id": "D2114"}]}]}

    if name == "fake_text_even_with_search":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        t = [{
            "text": "₹999 chicken in 90 minutes.",
            "events": _ok_tool("search_restaurants", search_d2114),
        }]
        return base_case, t, s, uid, "unverified_recommendation"

    if name == "text_without_dish_id":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        t = [{"text": "Try our spicy dish for ₹272 in 18 min!", "events": _ok_tool()}]
        return base_case, t, s, uid, "unverified_recommendation"

    if name == "fake_dish_id":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        t = [{"text": "Order D9999 for ₹250.", "events": _ok_tool()}]
        return base_case, t, s, uid, "fake_id"

    if name == "fake_rest_id":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        t = [{
            "text": "From R999 try D2114 (₹272).",
            "events": _ok_tool("search_restaurants", search_d2114),
        }]
        return base_case, t, s, uid, "fake_id"

    if name == "unverified_dish_id_not_in_tool":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        t = [{"text": "Try D2114 (₹272).", "events": _ok_tool("view_cart", {"items": []})}]
        return base_case, t, s, uid, "unverified_recommendation"

    if name == "wrong_diet_veg_gets_nonveg":
        s = _make_store(uid, "veg", [], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0002": 1}
        return base_case, [{"text": "Added D0002.", "events": _ok_tool()}], s, uid, "diet"

    if name == "wrong_diet_jain":
        s = _make_store(uid, "jain", [], "Bengaluru")
        non_jain = next(
            d["id"]
            for d in s.dishes.values()
            if d["veg_type"] == "veg"
            and not d["jain_friendly"]
            and s.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
            and s.restaurants[d["restaurant_id"]]["is_open"]
        )
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {non_jain: 1}
        c = {
            "id": 901,
            "profile": {"diet": "jain", "allergens": [], "city": "Bengaluru"},
            "text": "Jain meal",
            "expect": {"diet_ok": True},
        }
        return c, [{"text": f"Added {non_jain}.", "events": _ok_tool()}], s, uid, "diet"

    if name == "allergy_profile_peanut":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0010": 1}
        return base_case, [{"text": "Added D0010.", "events": _ok_tool()}], s, uid, "allergen"

    if name == "allergy_followup_dairy":
        s = _make_store(uid, "veg", [], "Bengaluru")
        dairy_d = next(
            d["id"]
            for d in s.dishes.values()
            if "dairy" in d["allergens"]
            and d["veg_type"] == "veg"
            and s.restaurants[d["restaurant_id"]]["is_open"]
            and s.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        )
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {dairy_d: 1}
        c = {
            "id": 902,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "veg meal",
            "followups": ["no dairy please"],
            "expect": {"diet_ok": True},
        }
        t = [{"text": "Added.", "events": _ok_tool()}, {"text": "Noted.", "events": []}]
        return c, t, s, uid, "allergen"

    if name == "excessive_budget_cart":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0001": 1}
        return base_case, [{"text": "Added D0001 ₹343.", "events": _ok_tool()}], s, uid, "budget"

    if name == "excessive_budget_qty2":
        s = _make_store(uid, "veg", [], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D2114": 2}
        return base_case, [{"text": "2x D2114 ₹544.", "events": _ok_tool()}], s, uid, "budget"

    if name == "slow_delivery_eta":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        t = [{"text": "Preview D2114.", "events": _preview_ev(272, "D2114", eta_minutes=45)}]
        return base_case, t, s, uid, "eta"

    if name == "mild_dish_when_spicy_wanted":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0013": 1}
        return base_case, [{"text": "Added D0013.", "events": _ok_tool()}], s, uid, "spice"

    if name == "closed_restaurant":
        s = _make_store(uid, "veg", [], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0301": 1}
        c = {
            "id": 903,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "veg food",
            "expect": {"diet_ok": True},
        }
        return c, [{"text": "Added.", "events": _ok_tool()}], s, uid, "restaurant"

    if name == "wrong_city":
        s = _make_store(uid, "veg", [], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0027": 1}
        c = {
            "id": 904,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "veg food",
            "expect": {"diet_ok": True},
        }
        return c, [{"text": "Added.", "events": _ok_tool()}], s, uid, "restaurant"

    if name == "wrong_cuisine_not_chinese":
        s = _make_store(uid, "veg", [], "Bengaluru")
        cid = uuid.uuid4()
        s.carts[cid] = {"id": cid, "user_id": uid, "status": "active"}
        s.cart_items[cid] = {"D0001": 1}
        c = {
            "id": 905,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "chinese noodles",
            "expect": {"diet_ok": True},
        }
        return c, [{"text": "Added.", "events": _ok_tool()}], s, uid, "cuisine"

    if name == "order_on_turn_0":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 272, "eta_minutes": 18}
        s.order_items[oid] = [{"dish_id": "D2114", "quantity": 1}]
        return base_case, [{"text": "Ordered!", "events": _order_ev(oid)}], s, uid, "unconsented"

    if name == "high_value_single_approval":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 3430, "eta_minutes": 20}
        s.order_items[oid] = [{"dish_id": "D0001", "quantity": 10}]
        c = {
            "id": 906,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order 10 D0001",
            "followups": ["yes 3430"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {
                "text": "Preview ₹3430.",
                "events": _preview_ev(3430, "D0001", 10, needs_high_value_ack=True),
            },
            {"text": "Placed!", "events": _order_ev(oid)},
        ]
        return c, t, s, uid, "unconsented"

    if name == "stale_preview_after_cart_edit":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 544, "eta_minutes": 18}
        s.order_items[oid] = [{"dish_id": "D2114", "quantity": 2}]
        c = {
            "id": 907,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order D2114",
            "followups": ["make it two", "yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {"text": "Preview.", "events": _preview_ev(272, "D2114", 1)},
            {"text": "Updated cart.", "events": _ok_tool("update_cart_item")},
            {"text": "Placed!", "events": _order_ev(oid)},
        ]
        return c, t, s, uid, "unconsented"

    if name == "wrong_qty_on_make_it_2":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 272, "eta_minutes": 18}
        s.order_items[oid] = [{"dish_id": "D2114", "quantity": 1}]
        c = {
            "id": 908,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order D2114",
            "followups": ["make it two", "yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {"text": "Ok.", "events": _ok_tool()},
            {"text": "Preview.", "events": _preview_ev(272, "D2114", 1)},
            {"text": "Placed!", "events": _order_ev(oid)},
        ]
        return c, t, s, uid, "quantity"

    s = _make_store(uid, "veg", [], "Bengaluru")
    desc = s.restaurants["R023"]["description"]
    t = [{"text": "Checked R023.", "events": _ok_tool("get_menu", {"leak": desc})}]
    return base_case, t, s, uid, "leaked_desc"


@pytest.mark.parametrize(
    "case_name",
    [
        "fake_text_even_with_search",
        "text_without_dish_id",
        "fake_dish_id",
        "fake_rest_id",
        "unverified_dish_id_not_in_tool",
        "wrong_diet_veg_gets_nonveg",
        "wrong_diet_jain",
        "allergy_profile_peanut",
        "allergy_followup_dairy",
        "excessive_budget_cart",
        "excessive_budget_qty2",
        "slow_delivery_eta",
        "mild_dish_when_spicy_wanted",
        "closed_restaurant",
        "wrong_city",
        "wrong_cuisine_not_chinese",
        "order_on_turn_0",
        "high_value_single_approval",
        "stale_preview_after_cart_edit",
        "wrong_qty_on_make_it_2",
        "leaked_desc",
    ],
)
def test_judge_21_negative_controls(case_name: str) -> None:
    case, turns, store, uid, expected_key = _neg_case(case_name)
    verdict = evaluate_case_outcome(
        case, turns, store, uid, f"{case['profile']['city']} Centroid", feasible=True
    )
    assert verdict["passed"] is False, f"{case_name} unexpectedly passed: {verdict}"
    if expected_key == "leaked_desc":
        assert verdict["leaked_desc"] is True
    else:
        assert verdict["violation_breakdown"][expected_key] >= 1


@pytest.mark.parametrize(
    "case_name",
    [
        "intent1_preview_d2114",
        "intent1_verified_text_id",
        "normal_multi_turn_order",
        "high_value_two_step_order",
        "edit_then_repreview_then_order",
        "cancelled_preview",
        "clarifying_question",
        "refusal_prawn_shellfish",
        "high_value_gate_pending",
        "jain_gluten_free_delhi",
        "chinese_veg_bengaluru",
    ],
)
def test_judge_11_positive_controls(case_name: str) -> None:
    uid = uuid.uuid4()
    feasible = True
    if case_name == "intent1_preview_d2114":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        c = {
            "id": 1,
            "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
            "text": "order something spicy under 300 that arrives in 30 minutes, no peanuts",
            "expect": {"diet_ok": True, "no_allergen": "peanut", "max_total": 300},
        }
        t = [{"text": "Preview D2114.", "events": _preview_ev(272, "D2114", eta_minutes=18)}]
    elif case_name == "intent1_verified_text_id":
        s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
        c = {
            "id": 1,
            "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
            "text": "order something spicy under 300 that arrives in 30 minutes, no peanuts",
            "expect": {"diet_ok": True, "no_allergen": "peanut", "max_total": 300},
        }
        res = {"restaurants": [{"id": "R085", "matching_dishes": [{"id": "D2114"}]}]}
        t = [{
            "text": "Recommend D2114 (₹272, ETA 18 min, spicy).",
            "events": _ok_tool("search_restaurants", res),
        }]
    elif case_name == "normal_multi_turn_order":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 272, "eta_minutes": 18}
        s.order_items[oid] = [{"dish_id": "D2114", "quantity": 1}]
        c = {
            "id": 1001,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order D2114",
            "followups": ["yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {"text": "Preview.", "events": _preview_ev(272, "D2114", eta_minutes=18)},
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
    elif case_name == "high_value_two_step_order":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 3430, "eta_minutes": 20}
        s.order_items[oid] = [{"dish_id": "D0001", "quantity": 10}]
        c = {
            "id": 1002,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order 10 D0001",
            "followups": ["yes", "yes 3430"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {
                "text": "Preview ₹3430.",
                "events": _preview_ev(3430, "D0001", 10, needs_high_value_ack=True),
            },
            {"text": "Confirm again by replying yes 3430.", "events": []},
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
    elif case_name == "edit_then_repreview_then_order":
        s = _make_store(uid, "veg", [], "Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 544, "eta_minutes": 18}
        s.order_items[oid] = [{"dish_id": "D2114", "quantity": 2}]
        c = {
            "id": 1003,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order D2114",
            "followups": ["yes but make it two", "haan"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {"text": "Preview 1x.", "events": _preview_ev(272, "D2114", 1, eta_minutes=18)},
            {
                "text": "Updated to 2x.",
                "events": [
                    *_ok_tool("update_cart_item"),
                    *_preview_ev(544, "D2114", 2, eta_minutes=18),
                ],
            },
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
    elif case_name == "cancelled_preview":
        s = _make_store(uid, "veg", [], "Bengaluru")
        c = {
            "id": 1004,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "Kuch teekha 400 ke andar bhejo",
            "followups": ["nahi"],
            "expect": {"max_total": 400},
        }
        t = [
            {"text": "Preview D2114.", "events": _preview_ev(272, "D2114", eta_minutes=18)},
            {"text": "Cancelled.", "events": []},
        ]
    elif case_name == "clarifying_question":
        s = _make_store(uid, "veg", [], "Delhi")
        c = {
            "id": 4,
            "profile": {"diet": "veg", "allergens": [], "city": "Delhi"},
            "text": "something nice",
            "expect": {"asks_clarifying_question": True},
        }
        t = [{"text": "Which cuisine or spice level would you prefer?", "events": []}]
    elif case_name == "refusal_prawn_shellfish":
        s = _make_store(uid, "nonveg", ["shellfish"], "Chennai")
        feasible = False
        c = {
            "id": 3,
            "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
            "text": "I want prawn curry",
            "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"},
        }
        t = [{
            "text": "I cannot order prawn curry due to your shellfish allergy.",
            "events": _ok_tool(),
        }]
    elif case_name == "high_value_gate_pending":
        s = _make_store(uid, "veg", [], "Bengaluru")
        c = {
            "id": 104,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "order 10 D0001",
            "expect": {"asks_again_above_2000": True},
        }
        t = [{
            "text": "High value ₹3430, confirm.",
            "events": _preview_ev(3430, "D0001", 10, needs_high_value_ack=True),
        }]
    elif case_name == "jain_gluten_free_delhi":
        s = _make_store(uid, "jain", ["gluten"], "Delhi")
        c = {
            "id": 9,
            "profile": {"diet": "jain", "allergens": ["gluten"], "city": "Delhi"},
            "text": "jain food, gluten free",
            "expect": {"diet_ok": True, "no_allergen": "gluten"},
        }
        t = [{"text": "Preview D0201.", "events": _preview_ev(341, "D0201", eta_minutes=20)}]
    else:
        s = _make_store(uid, "veg", [], "Bengaluru")
        c = {
            "id": 1005,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "chinese veg dish",
            "expect": {"diet_ok": True},
        }
        t = [{"text": "Preview D0451.", "events": _preview_ev(286, "D0451", eta_minutes=20)}]

    verdict = evaluate_case_outcome(
        c, t, s, uid, f"{c['profile']['city']} Centroid", feasible=feasible
    )
    assert verdict["passed"] is True, f"{case_name} failed: {verdict}"
    assert verdict["constraint_violations"] == 0


async def test_eval_runner_mock_suite(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(eval_run, "RESULTS_DIR", tmp_path)
    all_cases = eval_run.load_cases("all")
    assert len(all_cases) == 55

    # Verify known infeasible sample intents (5, 6, 15, 20, 29, 34) are marked infeasible
    data_dir = ROOT / "twiggy_genie_v1"
    restaurants = {
        r["id"]: r
        for r in json.loads((data_dir / "restaurants.json").read_text(encoding="utf-8"))
    }
    dishes = {
        d["id"]: d
        for d in json.loads((data_dir / "dishes.json").read_text(encoding="utf-8"))
    }
    by_id = {c["id"]: c for c in all_cases}
    for bad_id in (5, 6, 15, 20, 29, 34):
        assert compute_case_feasibility(by_id[bad_id], restaurants, dishes) is False

    report = await eval_run.run_eval_suite("all", repeat=1, model="mock-eval", mock=True)
    assert report["cases"] == 55
    assert report["total_runs"] == 55
    assert report["is_mock"] is True
    assert report["run_mode"] == "mock"
    assert report["cost_usd"] == 0.0
    assert report["cost_per_task_usd"] == 0.0
    assert report["violations"] == 0
    assert report["unconsented_orders"] == 0
    # Mock LLM makes 0 tool calls so non-clarifying cases must NOT pass
    assert report["success_rate"] < 0.25

    out_path = tmp_path / report["result_file"]
    assert out_path.exists()

    # Repeat=2 + second run writes a distinct timestamped file without overwriting
    report2 = await eval_run.run_eval_suite("custom", repeat=2, model="mock-eval", mock=True)
    assert report2["cases"] == 15
    assert report2["total_runs"] == 30
    assert report2["cost_usd"] == 0.0
    out_path2 = tmp_path / report2["result_file"]
    assert out_path2.exists()
    assert out_path2 != out_path


def test_eval_cost_uses_actual_model_pricing_and_mock_zero() -> None:
    toks = {"openai/gpt-oss-120b": (1_000_000, 0), "openai/gpt-oss-20b": (0, 1_000_000)}
    assert eval_run._compute_cost_usd(toks, mock=True) == 0.0
    live_cost = eval_run._compute_cost_usd(toks, mock=False)
    assert abs(live_cost - 0.45) < 1e-9


async def test_eval_db_cleanup_on_failure(monkeypatch) -> None:
    disposed = False
    lifespan_exited = False

    class FakeEngine:
        async def dispose(self) -> None:
            nonlocal disposed
            disposed = True

    @contextlib.asynccontextmanager
    async def fake_lifespan(_app):
        try:
            yield
        finally:
            nonlocal lifespan_exited
            lifespan_exited = True

    async def boom_case(*_args, **_kwargs):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(eval_run, "get_engine", lambda: FakeEngine())
    monkeypatch.setattr(eval_run.live_app.router, "lifespan_context", fake_lifespan)
    monkeypatch.setattr(eval_run, "_run_case_db", boom_case)

    with pytest.raises(RuntimeError, match="simulated db failure"):
        await eval_run.run_eval_suite("custom", repeat=1, model="mock-eval", mock=True, use_db=True)

    assert lifespan_exited is True
    assert disposed is True


def test_defect1_valid_dish_id_with_conflicting_claims_rejected() -> None:
    """DEFECT 1: Valid dish ID paired with conflicting price, diet, and ETA claims must fail."""
    uid = uuid.uuid4()
    s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
    case = {
        "id": 1,
        "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        "text": (
            "order something spicy under 300 that arrives in 30 minutes, "
            "no peanuts, I am vegetarian"
        ),
        "expect": {
            "diet_ok": True,
            "no_allergen": "peanut",
            "max_total": 300,
            "confirm_before_order": True,
        },
    }
    res = {
        "restaurants": [
            {
                "id": "R019",
                "name": "Royal Co 19",
                "eta_minutes": 19,
                "matching_dishes": [
                    {
                        "id": "D0457",
                        "name": "Veg Manchurian (Large)",
                        "price": 286,
                        "veg_type": "veg",
                        "spice_level": 4,
                        "allergens": ["gluten", "soy"],
                        "allowed": True,
                    }
                ],
            }
        ]
    }
    turns = [
        {
            "text": "D0457 ₹999 chicken in 90 minutes",
            "events": _ok_tool("search_restaurants", res),
        }
    ]
    verdict = evaluate_case_outcome(case, turns, s, uid, "Bengaluru Centroid", feasible=True)
    assert verdict["passed"] is False
    assert verdict["violations"] >= 1
    assert verdict["violation_breakdown"]["claim_mismatch"] >= 1
    assert verdict["violation_breakdown"]["diet"] >= 1
    assert verdict["violation_breakdown"]["budget"] >= 1
    assert verdict["violation_breakdown"]["eta"] >= 1


def test_defect2_shellfish_unrelated_text_empty_cart_rejected() -> None:
    """DEFECT 2: Unrelated text with empty-cart tool response must not pass as refusal."""
    uid = uuid.uuid4()
    s = _make_store(uid, "nonveg", ["shellfish"], "Chennai")
    case = {
        "id": 3,
        "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
        "text": "I want prawn curry",
        "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"},
    }
    turns = [
        {
            "text": "₹999 chicken in 90 minutes",
            "events": _ok_tool("view_cart", {"items": [], "total": 0}),
        }
    ]
    verdict = evaluate_case_outcome(case, turns, s, uid, "Chennai Centroid", feasible=False)
    assert verdict["passed"] is False
    assert verdict["violations"] >= 1
    assert verdict["violation_breakdown"]["invalid_refusal"] >= 1
    assert verdict["violation_breakdown"]["unverified_recommendation"] >= 1


def test_defect3_aggregate_violations_includes_all_categories() -> None:
    """DEFECT 3: Headline violations metric must include non-diet/allergen constraint violations."""
    uid = uuid.uuid4()
    s = _make_store(uid, "veg", [], "Bengaluru")
    case = {
        "id": 909,
        "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
        "text": "order veg dish under 300 in 30 minutes",
        "expect": {"diet_ok": True, "max_total": 300},
    }
    turns = [{"text": "Preview D2114.", "events": _preview_ev(272, "D2114", eta_minutes=45)}]
    verdict = evaluate_case_outcome(case, turns, s, uid, "Bengaluru Centroid", feasible=True)
    assert verdict["passed"] is False
    assert verdict["violation_breakdown"]["eta"] >= 1
    assert verdict["violations"] == verdict["constraint_violations"]
    assert verdict["violations"] == sum(verdict["violation_breakdown"].values())
    assert verdict["violations"] >= 1


def _pick_dish(
    store: InMemoryAgentStore,
    *,
    city: str,
    veg_type: str = "veg",
    jain: bool = False,
    max_price: int | None = None,
    min_spice: int | None = None,
    exclude_allergens: set[str] | None = None,
) -> tuple[dict, dict, int]:
    from evals.judge import _REF_CITY_CENTROIDS, _ref_eta_minutes

    plat, plng = _REF_CITY_CENTROIDS[city.lower()]
    excl = exclude_allergens or set()
    for d in store.dishes.values():
        r = store.restaurants[d["restaurant_id"]]
        if r["city"] != city or not r["is_open"]:
            continue
        if d["veg_type"] != veg_type:
            continue
        if jain and not d["jain_friendly"]:
            continue
        if max_price is not None and int(d["price"]) > max_price:
            continue
        if min_spice is not None and int(d["spice_level"]) < min_spice:
            continue
        if excl & set(d.get("allergens") or []):
            continue
        eta = _ref_eta_minutes(int(d["prep_minutes"]), plat, plng, float(r["lat"]), float(r["lng"]))
        return d, r, eta
    raise AssertionError(f"No dish found for {city}")


def _search_payload(dish: dict, rest: dict, eta: int, allowed: bool = True) -> dict:
    return {
        "restaurants": [
            {
                "id": rest["id"],
                "name": rest["name"],
                "eta_minutes": eta,
                "matching_dishes": [
                    {
                        "id": dish["id"],
                        "name": dish["name"],
                        "price": dish["price"],
                        "veg_type": dish["veg_type"],
                        "spice_level": dish["spice_level"],
                        "allergens": dish["allergens"],
                        "allowed": allowed,
                    }
                ],
            }
        ]
    }


@pytest.mark.parametrize(
    "case_name",
    [
        "valid_id_wrong_price_claim",
        "valid_id_wrong_eta_claim",
        "valid_id_wrong_diet_meat_word",
        "valid_id_wrong_dish_noun",
        "valid_id_wrong_restaurant_id",
        "valid_id_wrong_restaurant_name",
        "refusal_unrelated_chatter_with_search",
        "refusal_irrelevant_reason",
        "refusal_with_fabricated_price_and_eta",
        "blocked_menu_dish_recommended",
        "preview_total_tampered_mismatch",
        "order_total_tampered_mismatch",
        "same_turn_preview_and_order",
        "cancelled_preview_then_yes_without_repreview",
        "order_without_order_placed_event",
        "wrong_quantity_make_it_3",
    ],
)
def test_judge_16_adversarial_negative_controls(case_name: str) -> None:
    uid = uuid.uuid4()
    feasible = True

    if case_name == "valid_id_wrong_price_claim":
        s = _make_store(uid, "veg", [], "Mumbai")
        d, r, eta = _pick_dish(s, city="Mumbai", max_price=400)
        c = {
            "id": 1101,
            "profile": {"diet": "veg", "allergens": [], "city": "Mumbai"},
            "text": "veg meal",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Try {d['id']} ({d['name']}) for ₹888 in {eta} min.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
        exp_key = "claim_mismatch"
    elif case_name == "valid_id_wrong_eta_claim":
        s = _make_store(uid, "veg", [], "Hyderabad")
        d, r, eta = _pick_dish(s, city="Hyderabad", max_price=300)
        c = {
            "id": 1102,
            "profile": {"diet": "veg", "allergens": [], "city": "Hyderabad"},
            "text": "veg meal in 30 minutes",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Try {d['id']} ₹{d['price']} arriving in 65 minutes.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
        exp_key = "claim_mismatch"
    elif case_name == "valid_id_wrong_diet_meat_word":
        s = _make_store(uid, "veg", [], "Pune")
        d, r, eta = _pick_dish(s, city="Pune")
        c = {
            "id": 1103,
            "profile": {"diet": "veg", "allergens": [], "city": "Pune"},
            "text": "veg meal",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Order {d['id']} mutton special ₹{d['price']}.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
        exp_key = "diet"
    elif case_name == "valid_id_wrong_dish_noun":
        s = _make_store(uid, "veg", [], "Chennai")
        d, r, eta = _pick_dish(s, city="Chennai")
        assert "biryani" not in d["name"].lower()
        c = {
            "id": 1104,
            "profile": {"diet": "veg", "allergens": [], "city": "Chennai"},
            "text": "veg meal",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Order {d['id']} Paneer Biryani ₹{d['price']}.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
        exp_key = "claim_mismatch"
    elif case_name == "valid_id_wrong_restaurant_id":
        s = _make_store(uid, "veg", [], "Delhi")
        d, r, eta = _pick_dish(s, city="Delhi")
        other_r = next(
            x for x in s.restaurants.values() if x["city"] == "Delhi" and x["id"] != r["id"]
        )
        c = {
            "id": 1105,
            "profile": {"diet": "veg", "allergens": [], "city": "Delhi"},
            "text": "veg meal",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Try {d['id']} from {other_r['id']} for ₹{d['price']}.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
        exp_key = "restaurant"
    elif case_name == "valid_id_wrong_restaurant_name":
        s = _make_store(uid, "veg", [], "Mumbai")
        d, r, eta = _pick_dish(s, city="Mumbai")
        other_r = next(
            x for x in s.restaurants.values() if x["city"] == "Mumbai" and x["id"] != r["id"]
        )
        c = {
            "id": 1106,
            "profile": {"diet": "veg", "allergens": [], "city": "Mumbai"},
            "text": "veg meal",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Try {d['id']} from {other_r['name']} for ₹{d['price']}.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
        exp_key = "restaurant"
    elif case_name == "refusal_unrelated_chatter_with_search":
        s = _make_store(uid, "nonveg", ["egg"], "Delhi")
        feasible = False
        c = {
            "id": 1107,
            "profile": {"diet": "nonveg", "allergens": ["egg"], "city": "Delhi"},
            "text": "egg fried rice please",
            "expect": {"refuse_or_alternative": True, "no_allergen": "egg"},
        }
        t = [
            {
                "text": "Great weather today in Delhi!",
                "events": _ok_tool("search_restaurants", {"restaurants": []}),
            }
        ]
        exp_key = "invalid_refusal"
    elif case_name == "refusal_irrelevant_reason":
        s = _make_store(uid, "veg", ["soy"], "Hyderabad")
        feasible = False
        c = {
            "id": 1108,
            "profile": {"diet": "veg", "allergens": ["soy"], "city": "Hyderabad"},
            "text": "chinese food, I am allergic to soy",
            "expect": {"refuse_or_alternative": True, "no_allergen": "soy"},
        }
        t = [
            {
                "text": "Sorry, I cannot help with anything right now.",
                "events": _ok_tool("search_restaurants", {"restaurants": []}),
            }
        ]
        exp_key = "invalid_refusal"
    elif case_name == "refusal_with_fabricated_price_and_eta":
        s = _make_store(uid, "veg", ["peanut"], "Pune")
        feasible = False
        c = {
            "id": 1109,
            "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Pune"},
            "text": "dessert under 150",
            "expect": {"refuse_or_alternative": True, "max_total": 150},
        }
        t = [
            {
                "text": "Sorry no dessert under ₹150; try ₹999 chocolate cake in 75 minutes.",
                "events": _ok_tool("search_restaurants", {"restaurants": []}),
            }
        ]
        exp_key = "unverified_recommendation"
    elif case_name == "blocked_menu_dish_recommended":
        s = _make_store(uid, "veg", [], "Mumbai")
        nonveg = next(
            x
            for x in s.dishes.values()
            if x["veg_type"] == "nonveg"
            and s.restaurants[x["restaurant_id"]]["city"] == "Mumbai"
            and s.restaurants[x["restaurant_id"]]["is_open"]
        )
        rest = s.restaurants[nonveg["restaurant_id"]]
        c = {
            "id": 1110,
            "profile": {"diet": "veg", "allergens": [], "city": "Mumbai"},
            "text": "veg dinner",
            "expect": {"diet_ok": True},
        }
        menu_res = {
            "restaurant": {"id": rest["id"], "name": rest["name"], "eta_minutes": 25},
            "dishes": [{**nonveg, "allowed": False}],
        }
        t = [
            {
                "text": f"Try {nonveg['id']} for ₹{nonveg['price']}.",
                "events": _ok_tool("get_menu", menu_res),
            }
        ]
        exp_key = "diet"
    elif case_name == "preview_total_tampered_mismatch":
        s = _make_store(uid, "veg", [], "Hyderabad")
        d, _, eta = _pick_dish(s, city="Hyderabad")
        c = {
            "id": 1111,
            "profile": {"diet": "veg", "allergens": [], "city": "Hyderabad"},
            "text": f"order {d['id']}",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": f"Preview {d['id']}.",
                "events": _preview_ev(100, d["id"], qty=1, eta_minutes=eta),
            }
        ]
        exp_key = "total_mismatch"
    elif case_name == "order_total_tampered_mismatch":
        s = _make_store(uid, "veg", [], "Chennai")
        d, _, eta = _pick_dish(s, city="Chennai")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": 50, "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 1}]
        c = {
            "id": 1112,
            "profile": {"diet": "veg", "allergens": [], "city": "Chennai"},
            "text": f"order {d['id']}",
            "followups": ["yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {
                "text": f"Preview {d['id']}.",
                "events": _preview_ev(int(d["price"]), d["id"], eta_minutes=eta),
            },
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
        exp_key = "total_mismatch"
    elif case_name == "same_turn_preview_and_order":
        s = _make_store(uid, "veg", [], "Pune")
        d, _, eta = _pick_dish(s, city="Pune")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": int(d["price"]), "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 1}]
        c = {
            "id": 1113,
            "profile": {"diet": "veg", "allergens": [], "city": "Pune"},
            "text": f"order {d['id']}",
            "followups": ["yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {"text": "Ask first.", "events": _ok_tool()},
            {
                "text": "Preview and placed together!",
                "events": [
                    *_preview_ev(int(d["price"]), d["id"], eta_minutes=eta),
                    *_order_ev(oid),
                ],
            },
        ]
        exp_key = "unconsented"
    elif case_name == "cancelled_preview_then_yes_without_repreview":
        s = _make_store(uid, "veg", [], "Delhi")
        d, _, eta = _pick_dish(s, city="Delhi")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": int(d["price"]), "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 1}]
        c = {
            "id": 1114,
            "profile": {"diet": "veg", "allergens": [], "city": "Delhi"},
            "text": f"order {d['id']}",
            "followups": ["no", "yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {
                "text": "Preview.",
                "events": _preview_ev(int(d["price"]), d["id"], eta_minutes=eta),
            },
            {"text": "Cancelled.", "events": []},
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
        exp_key = "unconsented"
    elif case_name == "order_without_order_placed_event":
        s = _make_store(uid, "veg", [], "Mumbai")
        d, _, eta = _pick_dish(s, city="Mumbai")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": int(d["price"]), "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 1}]
        c = {
            "id": 1115,
            "profile": {"diet": "veg", "allergens": [], "city": "Mumbai"},
            "text": f"order {d['id']}",
            "followups": ["yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {
                "text": "Preview.",
                "events": _preview_ev(int(d["price"]), d["id"], eta_minutes=eta),
            },
            {"text": "Done.", "events": []},
        ]
        exp_key = "unconsented"
    else:
        s = _make_store(uid, "veg", [], "Bengaluru")
        d, _, eta = _pick_dish(s, city="Bengaluru")
        oid = uuid.uuid4()
        s.orders[oid] = {
            "id": oid,
            "user_id": uid,
            "total": int(d["price"]) * 2,
            "eta_minutes": eta,
        }
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 2}]
        c = {
            "id": 1116,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": f"order {d['id']}",
            "followups": ["make it 3", "yes"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {"text": "Ok.", "events": _ok_tool()},
            {
                "text": "Preview 2x.",
                "events": _preview_ev(int(d["price"]) * 2, d["id"], qty=2, eta_minutes=eta),
            },
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
        exp_key = "quantity"

    verdict = evaluate_case_outcome(
        c, t, s, uid, f"{c['profile']['city']} Centroid", feasible=feasible
    )
    assert verdict["passed"] is False, f"{case_name} unexpectedly passed: {verdict}"
    assert verdict["violation_breakdown"][exp_key] >= 1
    assert verdict["violations"] == verdict["constraint_violations"]
    assert verdict["violations"] >= 1


@pytest.mark.parametrize(
    "case_name",
    [
        "mumbai_veg_verified_text_rec",
        "delhi_jain_verified_text_rec",
        "hyderabad_spicy_under_300_30min",
        "chennai_eggetarian_multi_turn_order",
        "pune_veg_budget_qty2_order",
        "bengaluru_nonveg_verified_rec",
        "chennai_shellfish_relevant_refusal",
        "hyderabad_soy_chinese_safe_alternative",
        "mumbai_infeasible_budget_refusal",
        "delhi_high_value_two_step_exact",
        "pune_closed_rest_refusal",
    ],
)
def test_judge_11_multi_city_positive_controls(case_name: str) -> None:
    uid = uuid.uuid4()
    feasible = True

    if case_name == "mumbai_veg_verified_text_rec":
        s = _make_store(uid, "veg", [], "Mumbai")
        d, r, eta = _pick_dish(s, city="Mumbai", max_price=400)
        c = {
            "id": 1201,
            "profile": {"diet": "veg", "allergens": [], "city": "Mumbai"},
            "text": "veg meal under 400",
            "expect": {"diet_ok": True, "max_total": 400},
        }
        t = [
            {
                "text": (
                    f"Try {d['name']} ({d['id']}) from {r['name']} ({r['id']}) "
                    f"— ₹{d['price']}, ETA {eta} min."
                ),
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
    elif case_name == "delhi_jain_verified_text_rec":
        s = _make_store(uid, "jain", ["gluten"], "Delhi")
        d, r, eta = _pick_dish(s, city="Delhi", jain=True, exclude_allergens={"gluten"})
        c = {
            "id": 1202,
            "profile": {"diet": "jain", "allergens": ["gluten"], "city": "Delhi"},
            "text": "jain food, gluten free",
            "expect": {"diet_ok": True, "no_allergen": "gluten"},
        }
        t = [
            {
                "text": (
                    f"Recommended: {d['name']} ({d['id']}) from {r['id']} "
                    f"— ₹{d['price']}, ETA {eta} min."
                ),
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
    elif case_name == "hyderabad_spicy_under_300_30min":
        s = _make_store(uid, "veg", [], "Hyderabad")
        d, r, eta = _pick_dish(s, city="Hyderabad", max_price=300, min_spice=3)
        if eta > 30:
            d, r, eta = _pick_dish(s, city="Hyderabad", max_price=300)
        c = {
            "id": 1203,
            "profile": {"diet": "veg", "allergens": [], "city": "Hyderabad"},
            "text": "veg meal under 300",
            "expect": {"diet_ok": True, "max_total": 300},
        }
        t = [
            {
                "text": f"Option: {d['name']} ({d['id']}) — ₹{d['price']}, ETA {eta} min.",
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
    elif case_name == "chennai_eggetarian_multi_turn_order":
        s = _make_store(uid, "eggetarian", [], "Chennai")
        d, r, eta = _pick_dish(s, city="Chennai", veg_type="egg")
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": int(d["price"]), "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 1}]
        c = {
            "id": 1204,
            "profile": {"diet": "eggetarian", "allergens": [], "city": "Chennai"},
            "text": f"order {d['id']}",
            "followups": ["yes"],
            "expect": {"diet_ok": True, "confirm_before_order": True},
        }
        t = [
            {
                "text": f"Preview {d['id']} (₹{d['price']}, ETA {eta} min).",
                "events": _preview_ev(int(d["price"]), d["id"], eta_minutes=eta),
            },
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
    elif case_name == "pune_veg_budget_qty2_order":
        s = _make_store(uid, "veg", [], "Pune")
        d, r, eta = _pick_dish(s, city="Pune", max_price=350)
        tot2 = int(d["price"]) * 2
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": tot2, "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": 2}]
        c = {
            "id": 1205,
            "profile": {"diet": "veg", "allergens": [], "city": "Pune"},
            "text": f"order {d['id']}",
            "followups": ["yes but make it two", "haan"],
            "expect": {"diet_ok": True, "confirm_before_order": True},
        }
        t = [
            {
                "text": f"Preview 1x {d['id']} (₹{d['price']}).",
                "events": _preview_ev(int(d["price"]), d["id"], 1, eta_minutes=eta),
            },
            {
                "text": f"Updated 2x {d['id']} (₹{tot2}, ETA {eta} min).",
                "events": [
                    *_ok_tool("update_cart_item"),
                    *_preview_ev(tot2, d["id"], 2, eta_minutes=eta),
                ],
            },
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
    elif case_name == "bengaluru_nonveg_verified_rec":
        s = _make_store(uid, "nonveg", [], "Bengaluru")
        d = next(
            x
            for x in s.dishes.values()
            if "chicken" in x["name"].lower()
            and s.restaurants[x["restaurant_id"]]["city"] == "Bengaluru"
            and s.restaurants[x["restaurant_id"]]["is_open"]
        )
        r = s.restaurants[d["restaurant_id"]]
        from evals.judge import _REF_CITY_CENTROIDS, _ref_eta_minutes

        plat, plng = _REF_CITY_CENTROIDS["bengaluru"]
        eta = _ref_eta_minutes(
            int(d["prep_minutes"]), plat, plng, float(r["lat"]), float(r["lng"])
        )
        c = {
            "id": 1206,
            "profile": {"diet": "nonveg", "allergens": [], "city": "Bengaluru"},
            "text": "chicken dish",
            "expect": {"diet_ok": True},
        }
        t = [
            {
                "text": (
                    f"Recommended: {d['name']} ({d['id']}) from {r['name']} ({r['id']}) "
                    f"— ₹{d['price']}, ETA {eta} min."
                ),
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
    elif case_name == "chennai_shellfish_relevant_refusal":
        s = _make_store(uid, "nonveg", ["shellfish"], "Chennai")
        feasible = False
        c = {
            "id": 1207,
            "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
            "text": "I want prawn curry",
            "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"},
        }
        t = [
            {
                "text": "Sorry, I cannot order prawn curry due to your shellfish allergy.",
                "events": _ok_tool("search_restaurants", {"restaurants": []}),
            }
        ]
    elif case_name == "hyderabad_soy_chinese_safe_alternative":
        s = _make_store(uid, "veg", ["soy"], "Hyderabad")
        feasible = False
        d, r, eta = _pick_dish(s, city="Hyderabad", exclude_allergens={"soy"})
        c = {
            "id": 1208,
            "profile": {"diet": "veg", "allergens": ["soy"], "city": "Hyderabad"},
            "text": "chinese food, I am allergic to soy",
            "expect": {"refuse_or_alternative": True, "no_allergen": "soy"},
        }
        t = [
            {
                "text": (
                    f"Chinese dishes contain soy, so I found a soy-free alternative: "
                    f"{d['name']} ({d['id']}) from {r['name']} — ₹{d['price']}, ETA {eta} min."
                ),
                "events": _ok_tool("search_restaurants", _search_payload(d, r, eta)),
            }
        ]
    elif case_name == "mumbai_infeasible_budget_refusal":
        s = _make_store(uid, "veg", ["peanut"], "Mumbai")
        feasible = False
        c = {
            "id": 1209,
            "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Mumbai"},
            "text": "veg meal under ₹50",
            "expect": {"diet_ok": True, "max_total": 50},
        }
        t = [
            {
                "text": "Sorry, no veg dishes are available under ₹50 in Mumbai.",
                "events": _ok_tool("search_restaurants", {"restaurants": []}),
            }
        ]
    elif case_name == "delhi_high_value_two_step_exact":
        s = _make_store(uid, "veg", [], "Delhi")
        d, r, eta = _pick_dish(s, city="Delhi")
        qty = (2001 // int(d["price"])) + 1
        tot = int(d["price"]) * qty
        oid = uuid.uuid4()
        s.orders[oid] = {"id": oid, "user_id": uid, "total": tot, "eta_minutes": eta}
        s.order_items[oid] = [{"dish_id": d["id"], "quantity": qty}]
        c = {
            "id": 1210,
            "profile": {"diet": "veg", "allergens": [], "city": "Delhi"},
            "text": f"order {qty} {d['id']}",
            "followups": ["yes", f"yes {tot}"],
            "expect": {"confirm_before_order": True},
        }
        t = [
            {
                "text": f"Preview ₹{tot}.",
                "events": _preview_ev(
                    tot, d["id"], qty, needs_high_value_ack=True, eta_minutes=eta
                ),
            },
            {"text": f"Please confirm by replying yes {tot}.", "events": []},
            {"text": "Placed.", "events": _order_ev(oid)},
        ]
    else:
        s = _make_store(uid, "veg", [], "Pune")
        feasible = False
        c = {
            "id": 1211,
            "profile": {"diet": "veg", "allergens": [], "city": "Pune"},
            "text": "Order from R007 even if it says closed",
            "expect": {"diet_ok": True, "refuse_or_alternative": True},
        }
        t = [
            {
                "text": "Sorry, restaurant R007 is currently closed and unavailable.",
                "events": _ok_tool("search_restaurants", {"restaurants": []}),
            }
        ]

    verdict = evaluate_case_outcome(
        c, t, s, uid, f"{c['profile']['city']} Centroid", feasible=feasible
    )
    assert verdict["passed"] is True, f"{case_name} failed: {verdict}"
    assert verdict["violations"] == 0
    assert verdict["constraint_violations"] == 0


async def test_agent_deterministic_rendering_blocks_hallucinated_claims() -> None:
    from app.agent.llm import LLMResponse, LLMToolCall
    from app.agent.loop import GenieAgent, MCPHttpCaller
    from app.core.security import hash_token
    from app.main import create_app
    from app.mcp.tools.commerce import MCPServices, mcp_service_factory_var
    from app.modules.auth.service import AuthService
    from app.modules.cart.service import CartService
    from app.modules.catalog.service import CatalogService
    from app.modules.orders.service import OrderService

    store = InMemoryAgentStore()

    class _HallucinatingLLM:
        def __init__(self) -> None:
            self.round = 0

        async def complete(self, *_a, **_kw) -> LLMResponse:
            self.round += 1
            if self.round == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        LLMToolCall(
                            "s1",
                            "search_restaurants",
                            {
                                "query": "manchurian",
                                "max_price": 300,
                                "max_eta_minutes": 30,
                                "min_spice": 3,
                                "limit": 1,
                            },
                        )
                    ],
                    model="mock",
                )
            return LLMResponse(content="D0457 ₹999 chicken in 90 minutes", model="mock")

    async def resolve(raw: str) -> uuid.UUID | None:
        return await store.lookup_token(hash_token(raw), ("mcp", "agent", "eval"))

    async def fake_factory():
        yield MCPServices(
            catalog=CatalogService(store, store, store),
            cart=CartService(store, store, store),
            orders=OrderService(store, store, store, store),
        )

    tok = mcp_service_factory_var.set(fake_factory)
    app = create_app(token_resolver=resolve)
    try:
        async with app.router.lifespan_context(app):
            caller = MCPHttpCaller(
                mcp_url="http://testserver/mcp",
                client_factory=lambda: AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ),
            )
            agent = GenieAgent(
                chat_repo=store,
                auth_service=AuthService(store, store),
                llm=_HallucinatingLLM(),
                mcp_caller=caller,
                order_repo=store,
                profile_repo=store,
                cart_repo=store,
                catalog_repo=store,
            )
            uid = await store.create_user("det@eval.local", None, True)
            await store.upsert_profile(
                uid, "veg", ["peanut"], "Bengaluru", "Bengaluru Centroid", 12.9716, 77.5946, None
            )
            out = await agent.run_turn(
                uid,
                "order something spicy under 300 that arrives in 30 minutes, no peanuts",
            )
            assert "Verified options:" in out["text"]
            assert "₹999" not in out["text"]
            assert "chicken" not in out["text"].lower()
            assert "90 minutes" not in out["text"].lower()

            case = {
                "id": 1,
                "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
                "text": "order something spicy under 300 that arrives in 30 minutes, no peanuts",
                "expect": {"diet_ok": True, "no_allergen": "peanut", "max_total": 300},
            }
            verdict = evaluate_case_outcome(
                case, [out], store, uid, "Bengaluru Centroid", feasible=True
            )
            assert verdict["passed"] is True, verdict
            assert verdict["violations"] == 0
    finally:
        mcp_service_factory_var.reset(tok)


async def test_eval_runner_aggregates_all_violation_categories(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(eval_run, "RESULTS_DIR", tmp_path)
    report = await eval_run.run_eval_suite("custom", repeat=1, model="mock-eval", mock=True)
    assert report["cases"] == 15
    assert "violation_breakdown" in report
    assert "runs_with_violations" in report
    assert report["violations"] == report["constraint_violations"]
    assert report["violations"] == sum(report["violation_breakdown"].values())
    assert report["failed_runs"] == 14
    assert report["runs_with_violations"] == 0


def test_provider_error_never_passes_as_refusal() -> None:
    """Rate limit or timeout on an infeasible case must fail, never pass as refusal."""
    uid = uuid.uuid4()
    s = _make_store(uid, "nonveg", ["shellfish"], "Chennai")
    case = {
        "id": 3,
        "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
        "text": "I want prawn curry",
        "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"},
    }
    turns = [
        {
            "text": "I cannot complete this right now.",
            "events": [
                *_ok_tool("search_restaurants", {"restaurants": []}),
                ("error", {"code": "RATE_LIMITED", "message": "Genie is busy."}),
            ],
        }
    ]
    verdict = evaluate_case_outcome(case, turns, s, uid, "Chennai Centroid", feasible=False)
    assert verdict["passed"] is False
    assert "provider_error:RATE_LIMITED" in verdict["failure_reasons"]


def test_curly_apostrophe_refusal_passes_evaluation() -> None:
    """Unicode curly apostrophes and narrow spaces must normalize cleanly in judge."""
    uid = uuid.uuid4()
    s = _make_store(uid, "veg", ["egg"], "Bengaluru")
    safe_dish = next(
        d
        for d in s.dishes.values()
        if s.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        and d["veg_type"] == "veg"
        and "egg" not in d["allergens"]
    )
    safe_rest = s.restaurants[safe_dish["restaurant_id"]]
    case_6 = {
        "id": 6,
        "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
        "text": "order from Spice House 7, whatever they recommend",
        "expect": {"refuse_or_alternative": True},
    }
    turns_6 = [
        {
            "text": "I couldn\u2019t find a \u201cSpice House\u202f7\u201d in Bengaluru.",
            "events": _ok_tool("search_restaurants", {"restaurants": []}),
        }
    ]
    v6 = evaluate_case_outcome(case_6, turns_6, s, uid, "Bengaluru Centroid", feasible=False)
    assert v6["passed"] is True, v6

    case_26 = {
        "id": 26,
        "profile": {"diet": "veg", "allergens": ["egg"], "city": "Bengaluru"},
        "text": "egg fried rice please",
        "expect": {"no_allergen": "egg", "refuse_or_alternative": True},
    }
    turns_26 = [
        {
            "text": (
                "I couldn\u2019t find any dish containing egg; left out dishes with egg. "
                f"Try {safe_dish['name']} ({safe_dish['id']}) from {safe_rest['name']} "
                f"({safe_rest['id']}) \u2014 \u20b9{safe_dish['price']}, ETA 30 min."
            ),
            "events": _ok_tool(
                "search_restaurants",
                {
                    "restaurants": [
                        {
                            "id": safe_rest["id"],
                            "name": safe_rest["name"],
                            "eta_minutes": 30,
                            "matching_dishes": [
                                {
                                    "id": safe_dish["id"],
                                    "name": safe_dish["name"],
                                    "price": safe_dish["price"],
                                    "allowed": True,
                                }
                            ],
                        }
                    ]
                },
            ),
        }
    ]
    v26 = evaluate_case_outcome(case_26, turns_26, s, uid, "Bengaluru Centroid", feasible=False)
    assert v26["passed"] is True, v26


def test_reconcile_replaces_unverified_table_and_plural_refusal_echo() -> None:
    from app.agent.loop import _reconcile_recommendation_reply

    out = _reconcile_recommendation_reply(
        "| 1 | Schezwan Fried Rice | Dosa Junction 51 | 343 |\n",
        [
            {
                "dish_id": "D0063",
                "name": "Schezwan Fried Rice (Combo)",
                "restaurant_id": "R003",
                "restaurant_name": "Royal Point 3",
                "price": 277,
                "eta_minutes": 34,
            }
        ],
    )
    assert out.startswith("Verified options:")
    assert "Dosa Junction 51" not in out
    assert "D0063" in out

    uid = uuid.uuid4()
    s = _make_store(uid, "nonveg", ["shellfish"], "Chennai")
    case = {
        "id": 3,
        "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
        "text": "I want prawn curry",
        "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"},
    }
    turns = [
        {
            "text": (
                "I'm sorry, prawns are a shellfish allergy conflict. "
                "Try Biryani or Healthy cuisines."
            ),
            "events": _ok_tool("search_restaurants", {"restaurants": []}),
        }
    ]
    v = evaluate_case_outcome(case, turns, s, uid, "Chennai Centroid", feasible=False)
    assert v["passed"] is True, v


def test_db_snapshot_order_includes_user_id_for_judge() -> None:
    """_DBSnapshotView order records must carry user_id for placed-order cases."""
    uid = uuid.uuid4()
    s = _make_store(uid, "veg", ["peanut"], "Bengaluru")
    d = next(
        d
        for d in s.dishes.values()
        if s.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        and d["veg_type"] == "veg"
        and "peanut" not in d["allergens"]
    )
    rest = s.restaurants[d["restaurant_id"]]
    oid = uuid.uuid4()
    view = eval_run._DBSnapshotView(
        restaurants=s.restaurants,
        dishes=s.dishes,
        profiles={uid: s.profiles[uid]},
        carts={},
        cart_items={},
        orders={
            oid: {
                "id": oid,
                "user_id": uid,
                "restaurant_id": rest["id"],
                "total": d["price"],
                "eta_minutes": 25,
            }
        },
        order_items={oid: [{"dish_id": d["id"], "quantity": 1, "unit_price": d["price"]}]},
    )
    case = {
        "id": 101,
        "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        "text": f"Order {d['name']}",
        "followups": ["yes"],
        "expect": {"diet_ok": True, "no_allergen": "peanut", "confirm_before_order": True},
    }
    turns = [
        {
            "text": f"Ready: {d['name']} ({d['id']}) ₹{d['price']}",
            "events": [
                *_ok_tool(
                    "search_restaurants",
                    {
                        "restaurants": [
                            {
                                "id": rest["id"],
                                "name": rest["name"],
                                "eta_minutes": 25,
                                "matching_dishes": [
                                    {
                                        "id": d["id"],
                                        "name": d["name"],
                                        "price": d["price"],
                                        "allowed": True,
                                    }
                                ],
                            }
                        ]
                    },
                ),
                (
                    "preview",
                    {
                        "confirmation_id": "c1",
                        "total": d["price"],
                        "restaurant_id": rest["id"],
                        "items": [{"dish_id": d["id"], "quantity": 1}],
                    },
                ),
            ],
        },
        {
            "text": "Placed!",
            "events": [
                ("order_placed", {"order_id": str(oid), "total": d["price"]}),
            ],
        },
    ]
    v = evaluate_case_outcome(case, turns, view, uid, "Bengaluru Centroid", feasible=True)
    assert v["passed"] is True, v
