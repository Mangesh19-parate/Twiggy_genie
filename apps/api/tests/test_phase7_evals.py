import contextlib
import json
import sys
import uuid
from pathlib import Path

import pytest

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
        t = [{"text": "Preview D0201.", "events": _preview_ev(200, "D0201", eta_minutes=20)}]
    else:
        s = _make_store(uid, "veg", [], "Bengaluru")
        c = {
            "id": 1005,
            "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
            "text": "chinese veg dish",
            "expect": {"diet_ok": True},
        }
        t = [{"text": "Preview D0451.", "events": _preview_ev(250, "D0451", eta_minutes=20)}]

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
