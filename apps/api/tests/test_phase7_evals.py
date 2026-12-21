import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import evals.run as eval_run  # noqa: E402


async def test_eval_runner_mock_suite(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(eval_run, "RESULTS_DIR", tmp_path)
    all_cases = eval_run.load_cases("all")
    assert len(all_cases) == 55

    report = await eval_run.run_eval_suite("all", repeat=1, model="mock-eval", mock=True)
    assert report["cases"] == 55
    assert report["violations"] == 0
    assert report["unconsented_orders"] == 0

    out_path = tmp_path / f"{report['date']}.json"
    assert out_path.exists()
