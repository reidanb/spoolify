import json
from pathlib import Path
import subprocess
import sys


def test_validation_report_replays_fixture_without_desktop_or_api(tmp_path):
    validation = Path(__file__).resolve().parents[1] / "scripts" / "spotify-validation"
    fixtures = validation / "fixtures"
    output = tmp_path / "report.json"
    subprocess.run(
        [sys.executable, str(validation / "compare.py"), str(fixtures / "native.jsonl"),
         "--snapshot", str(fixtures / "snapshot.json"), "--output", str(output)],
        check=True,
    )
    scenario = json.loads(output.read_text(encoding="utf-8"))["scenarios"]["synthetic-continuous"]
    assert scenario["reference_known_ms"] == 30_000
    assert scenario["reference_uncertain_ms"] == 0
    assert scenario["estimated_ms"] == 30_000
    assert scenario["api_requests"] == 3
    assert scenario["absolute_error_outside_reference_ms"] == 0

def test_revision_report_keeps_original_replay_and_reports_bounds(tmp_path):
    validation = Path(__file__).resolve().parents[1] / "scripts" / "spotify-validation"
    fixtures = validation / "fixtures"
    output = tmp_path / "revision.json"
    subprocess.run(
        [sys.executable, str(validation / "revision_compare.py"), str(fixtures / "native.jsonl"),
         str(fixtures / "snapshot.json"), str(output), "--high-resolution"],
        check=True,
    )
    scenario = json.loads(output.read_text(encoding="utf-8"))["synthetic-continuous"]
    assert scenario["baseline"]["estimated_ms"] == scenario["revised"]["estimated_ms"] == 30_000
    bounds = scenario["revised_interval_evidence"]
    assert bounds["lower_ms"] <= bounds["best_ms"] <= bounds["upper_ms"]
    assert bounds["unobserved_ms"] == 0
    assert scenario["revised"]["same_uri_events_within_one_second"] == 0
