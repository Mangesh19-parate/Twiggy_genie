import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import evals.run as eval_run  # noqa: E402
from evals.judge import compute_case_feasibility  # noqa: E402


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
    assert report["violations"] == 0
    assert report["unconsented_orders"] == 0
    # Mock LLM makes 0 tool calls so non-clarifying cases must NOT pass
    assert report["success_rate"] < 0.25

    out_path = tmp_path / f"{report['date']}.json"
    assert out_path.exists()
