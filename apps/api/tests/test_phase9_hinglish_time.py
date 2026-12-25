import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from app.agent.gate import (
    extract_extra_allergens,
    is_clear_no,
    is_clear_yes,
    parse_budget_constraint,
    parse_hinglish_intent,
)
from app.agent.llm import LLMResponse, LLMToolCall
from app.guardrails.geo import get_ist_meal_window
from app.mcp.tools.commerce import mcp_service_factory_var
from app.modules.catalog.service import CatalogService
from tests.test_phase2_guardrails import DISHES, InMemoryCatalogCartStore
from tests.test_phase5_agent import InMemoryAgentStore, ScriptedLLM, _setup_agent_app

IST = timezone(timedelta(hours=5, minutes=30))

HINGLISH_CASES = [
    (
        "300 tak kuch teekha veg dikhao",
        "hinglish",
        300,
        True,
        3,
        None,
        None,
        None,
        False,
        False,
        "search",
    ),
    (
        "mujhe moongfali se allergy hai",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        ["peanut"],
        False,
        False,
        "search",
    ),
    ("do kar do", "hinglish", None, None, None, None, 2, [], False, False, "edit"),
    ("kam spicy wala chahiye", "hinglish", None, None, None, 2, None, [], False, False, "search"),
    (
        "paneer hata ke kuch aur daal do",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        [],
        True,
        False,
        "edit",
    ),
    (
        "haan lekin quantity badha do",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        [],
        False,
        False,
        "edit",
    ),
    ("abhi order mat karna", "hinglish", None, None, None, None, None, [], False, False, "cancel"),
    (
        "mera usual order dikhao",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        [],
        False,
        True,
        "search",
    ),
    (
        "500 ke andar jaldi delivery chahiye",
        "hinglish",
        500,
        None,
        None,
        None,
        None,
        [],
        False,
        False,
        "search",
    ),
    (
        "shakahari khana 250 se kam mein dikhao",
        "hinglish",
        249,
        True,
        None,
        None,
        None,
        [],
        False,
        False,
        "search",
    ),
    (
        "bina pyaz lehsun jain thali dikhao",
        "hinglish",
        None,
        True,
        None,
        None,
        None,
        [],
        False,
        False,
        "search",
    ),
    (
        "doodh aur kaju bina kuch meetha",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        ["dairy", "tree_nut"],
        False,
        False,
        "search",
    ),
    (
        "ande aur jhinga mat daalna",
        "hinglish",
        None,
        False,
        None,
        None,
        None,
        ["egg", "shellfish"],
        False,
        False,
        "search",
    ),
    ("ek kar do", "hinglish", None, None, None, None, 1, [], False, False, "edit"),
    ("teen plates kar do", "hinglish", None, None, None, None, 3, [], False, False, "edit"),
    ("char kar do", "hinglish", None, None, None, None, 4, [], False, False, "edit"),
    ("paanch kar do", "hinglish", None, None, None, None, 5, [], False, False, "edit"),
    ("haan kar do", "hinglish", None, None, None, None, None, [], False, False, "confirm"),
    ("haanji, order kar do", "hinglish", None, None, None, None, None, [], False, False, "confirm"),
    (
        "haan par kam teekha rakhna",
        "hinglish",
        None,
        None,
        None,
        2,
        None,
        [],
        False,
        False,
        "search",
    ),
    ("nahi bhai cancel karo", "hinglish", None, None, None, None, None, [], False, False, "cancel"),
    (
        "ruko abhi order mat bhejna",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        [],
        False,
        False,
        "cancel",
    ),
    (
        "biryani ki jagah dosa le lo",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        [],
        True,
        False,
        "edit",
    ),
    ("dosa badal do idli se", "hinglish", None, None, None, None, None, [], True, False, "edit"),
    (
        "halka khana bina moongfali ke",
        "hinglish",
        None,
        None,
        None,
        2,
        None,
        ["peanut"],
        False,
        False,
        "search",
    ),
    (
        "chatpata aur teekha kuch 400 tak",
        "hinglish",
        400,
        None,
        3,
        None,
        None,
        [],
        False,
        False,
        "search",
    ),
    (
        "pichla order repeat kar do",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        [],
        False,
        True,
        "search",
    ),
    (
        "fatafat 30 min mein 600 ke andar",
        "hinglish",
        600,
        None,
        None,
        None,
        None,
        [],
        False,
        False,
        "search",
    ),
    (
        "gehu aur soya se allergy hai",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        ["gluten", "soy"],
        False,
        False,
        "search",
    ),
    (
        "makhan aur ghee mat dalna",
        "hinglish",
        None,
        None,
        None,
        None,
        None,
        ["dairy"],
        False,
        False,
        "search",
    ),
    ("do it", "english", None, None, None, None, None, [], False, False, "confirm"),
    ("order veg under 350", "english", 350, True, None, None, None, [], False, False, "search"),
]


@pytest.mark.parametrize(
    "phrase,lang,eff_budget,veg_only,min_sp,max_sp,qty,allergens,replace,usual,action",
    HINGLISH_CASES,
)
def test_hinglish_understanding_32_cases(
    phrase: str,
    lang: str,
    eff_budget: int | None,
    veg_only: bool | None,
    min_sp: int | None,
    max_sp: int | None,
    qty: int | None,
    allergens: list[str] | None,
    replace: bool,
    usual: bool,
    action: str,
) -> None:
    hi = parse_hinglish_intent(phrase)
    assert hi.language == lang
    assert hi.veg_only is veg_only
    assert hi.min_spice == min_sp
    assert hi.max_spice == max_sp
    assert hi.quantity == qty
    assert hi.wants_replace is replace
    assert hi.wants_usual is usual
    assert hi.action == action
    assert parse_budget_constraint(phrase).effective_max_total == eff_budget
    if allergens is not None:
        assert extract_extra_allergens(phrase) == allergens
    if action == "confirm":
        assert is_clear_yes(phrase) is True
    else:
        assert is_clear_yes(phrase) is False
    if action == "cancel":
        assert is_clear_no(phrase) is True


def test_ist_meal_windows_deterministic_clocks() -> None:
    cases = [
        (datetime(2026, 12, 24, 8, 30, tzinfo=IST).astimezone(UTC), "breakfast"),
        (datetime(2026, 12, 24, 13, 0, tzinfo=IST).astimezone(UTC), "lunch"),
        (datetime(2026, 12, 24, 17, 30, tzinfo=IST).astimezone(UTC), "snacks"),
        (datetime(2026, 12, 24, 21, 0, tzinfo=IST).astimezone(UTC), "dinner"),
        (datetime(2026, 12, 24, 0, 30, tzinfo=IST).astimezone(UTC), "late_night"),
    ]
    for ts, expected_window in cases:
        key, label = get_ist_meal_window(ts)
        assert key == expected_window
        assert label


async def test_time_ranking_respects_hard_filters_and_explicit_preferences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENFORCE_HOURS", "true")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        store = InMemoryCatalogCartStore()
        uid = await store.create_user("clock@test.dev", "hash")
        await store.upsert_profile(uid, "veg", ["peanut"], "Mumbai", None, 19.07, 72.87, None)
        cat = CatalogService(store, store, store)

        # Late night 00:30 IST in Mumbai: closed 10:00-23:00 restaurants are filtered out,
        # only open 18:00-02:00 restaurants pass availability + veg/no-peanut/<=250 filters.
        late_utc = datetime(2026, 12, 24, 0, 30, tzinfo=IST).astimezone(UTC)
        res_late = await cat.search_restaurants(uid, max_price=250, limit=5, now_utc=late_utc)
        assert res_late.restaurants
        for r in res_late.restaurants:
            assert r.is_open is True
            assert all(
                d.veg_type == "veg" and "peanut" not in d.allergens and d.price <= 250
                for d in r.matching_dishes
            )
            assert all(
                d.recommendation_reason and "Late-night" in d.recommendation_reason
                for d in r.matching_dishes
            )

        # Morning 10:30 IST (breakfast window 06:00-11:00, after 10:00 open) with explicit
        # Chinese preference overrides morning breakfast cuisine bias
        morn_utc = datetime(2026, 12, 24, 10, 30, tzinfo=IST).astimezone(UTC)
        res_morn = await cat.search_restaurants(uid, cuisine="Chinese", limit=3, now_utc=morn_utc)
        assert res_morn.restaurants
        assert all(r.cuisine == "Chinese" for r in res_morn.restaurants)
        assert (
            res_morn.restaurants[0].matching_dishes[0].recommendation_reason
            and "Morning pick" in res_morn.restaurants[0].matching_dishes[0].recommendation_reason
        )

        # Availability hard filter beats time-ranking when all city places are closed
        uid_blr = await store.create_user("clock-blr@test.dev", "hash")
        await store.upsert_profile(
            uid_blr, "veg", [], "Bengaluru", None, 12.97, 77.59, None
        )
        res_blr_late = await cat.search_restaurants(uid_blr, max_price=300, now_utc=late_utc)
        assert res_blr_late.restaurants == []
    finally:
        get_settings.cache_clear()


async def test_hinglish_chat_flow_preserves_guardrails_and_replies_in_hinglish() -> None:
    store = InMemoryAgentStore()
    peanut_dish = next(
        d
        for d in DISHES
        if "peanut" in d["allergens"] and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    spicy_veg_under_300 = next(
        d
        for d in DISHES
        if d["veg_type"] == "veg"
        and not d["allergens"]
        and d["price"] <= 300
        and d["spice_level"] >= 3
        and store.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        and store.restaurants[d["restaurant_id"]]["is_open"]
    )
    llm = ScriptedLLM(
        [
            # Turn 1: "300 tak kuch teekha veg dikhao"
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall(
                        "s1",
                        "search_restaurants",
                        {"query": "300 tak kuch teekha veg dikhao", "limit": 3},
                    )
                ],
                model="mock",
            ),
            LLMResponse(content="300 tak teekha veg options ready hain.", model="mock"),
            # Turn 2: "mujhe moongfali se allergy hai" -> tries peanut dish -> blocked!
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall(
                        "a_bad", "add_to_cart", {"dish_id": peanut_dish["id"], "quantity": 1}
                    )
                ],
                model="mock",
            ),
            LLMResponse(content="Is dish mein moongfali hai, add nahi kar sakta.", model="mock"),
            # Turn 3: add valid spicy veg under 300 + preview
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall(
                        "a_ok", "add_to_cart", {"dish_id": spicy_veg_under_300["id"], "quantity": 1}
                    )
                ],
                model="mock",
            ),
            LLMResponse(content="Add kar diya, ab confirm kar sakte hain.", model="mock"),
            # Turn 4: "haan lekin quantity badha do" -> updates qty, must NOT place!
            LLMResponse(
                content="",
                tool_calls=[
                    LLMToolCall(
                        "u1",
                        "update_cart_item",
                        {"dish_id": spicy_veg_under_300["id"], "quantity": 1},
                    )
                ],
                model="mock",
            ),
            LLMResponse(content="Quantity update ho gayi.", model="mock"),
        ]
    )
    app, tok = _setup_agent_app(store, llm)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                await c.post(
                    "/api/auth/signup",
                    json={
                        "email": "hinglish@test.dev",
                        "password": "longpassword123",
                        "diet": "veg",
                        "allergens": [],
                        "city": "Bengaluru",
                    },
                )

                r1 = await c.post("/api/chat", json={"message": "300 tak kuch teekha veg dikhao"})
                assert r1.status_code == 200
                sid = json.loads(
                    [ln for ln in r1.text.splitlines() if ln.startswith("data: ")][-1][6:]
                )["data"]["session_id"]
                assert "Asia/Kolkata meal window:" in llm.calls[0][0][1]["content"]
                assert "preferred_language=hinglish" in llm.calls[0][0][1]["content"]
                # Loop injected max_price=300, veg_only=True, min_spice=3 into search_restaurants
                assert '"max_price": 300' in r1.text
                assert '"min_spice": 3' in r1.text

                r2 = await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "mujhe moongfali se allergy hai"},
                )
                assert "ALLERGEN_BLOCKED" in r2.text

                r3 = await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "haan yeh add karo"},
                )
                assert "event: preview" in r3.text

                # "haan lekin quantity badha do" must NOT place order
                r4 = await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "haan lekin quantity badha do"},
                )
                assert len(store.orders) == 0
                assert "event: preview" in r4.text

                # "abhi order mat karna" cancels pending preview in Hinglish!
                r5 = await c.post(
                    "/api/chat",
                    json={"session_id": sid, "message": "abhi order mat karna"},
                )
                assert len(store.orders) == 0
                assert "cancel" in r5.text.lower()
                assert store.traces[-1]["outcome"] == "confirmation_cancelled"
    finally:
        mcp_service_factory_var.reset(tok)


async def test_catalog_search_jain_stopword_and_dish_id_query() -> None:
    store = InMemoryCatalogCartStore()
    uid_jain = await store.create_user("jain-q@test.dev", "hash")
    await store.upsert_profile(uid_jain, "jain", [], "Mumbai", None, 19.076, 72.8777, None)
    svc = CatalogService(store, store, store)

    res_jain = await svc.search_restaurants(uid_jain, query="Jain", limit=5)
    assert len(res_jain.restaurants) >= 1
    assert all(
        d.jain_friendly for r in res_jain.restaurants for d in r.matching_dishes
    )

    uid_blr = await store.create_user("id-q@test.dev", "hash")
    await store.upsert_profile(uid_blr, "veg", [], "Bengaluru", None, 12.9716, 77.5946, None)
    res_id = await svc.search_restaurants(uid_blr, query="D0001", limit=3)
    assert any(
        d.id == "D0001" for r in res_id.restaurants for d in r.matching_dishes
    )

    uid_mum = await store.create_user("dinner-q@test.dev", "hash")
    await store.upsert_profile(uid_mum, "veg", ["dairy"], "Mumbai", 350, 19.076, 72.8777, None)
    res_dinner = await svc.search_restaurants(
        uid_mum, query="vegetarian dinner", max_price=350, limit=5
    )
    assert len(res_dinner.restaurants) >= 1
    assert any(
        d.allowed and d.price <= 350 for r in res_dinner.restaurants for d in r.matching_dishes
    )
