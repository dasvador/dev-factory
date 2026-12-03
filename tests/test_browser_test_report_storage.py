import json

import pytest

from app.services.browser_test_service import BrowserTestService


def test_latest_summary_survives_success_artifact_cleanup_and_masks_known_secrets(tmp_path, monkeypatch):
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    monkeypatch.setenv("REPORT_TEST_API_KEY", "unique-secret-for-report-test-987654321")
    run = tmp_path / "run"
    run.mkdir()
    record = {"project_id": 999, "verification_gate": "passed", "checks": [
        {"observed": "unique-secret-for-report-test-987654321"},
    ]}
    service._save_verification_report(70, record, run)
    service._finish_artifact_dir(run, 70, None)
    assert not run.exists()
    text = (service._REPORT_ROOT / "p70.json").read_text()
    assert "unique-secret-for-report-test-987654321" not in text
    assert json.loads(text)["project_id"] == 70


def test_atomic_replace_preserves_prior_report_and_removes_temporary_file(tmp_path, monkeypatch):
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    run = tmp_path / "run"
    run.mkdir()
    service._save_verification_report(70, {"run_id": "old"}, run)

    def fail_replace(*args):
        raise OSError("storage unavailable")

    monkeypatch.setattr("os.replace", fail_replace)
    with pytest.raises(OSError):
        service._save_verification_report(70, {"run_id": "new"}, run)
    assert json.loads((service._REPORT_ROOT / "p70.json").read_text())["run_id"] == "old"
    assert list(service._REPORT_ROOT.glob("*.tmp")) == []


def test_one_latest_report_per_project_and_failed_run_keeps_its_own_copy(tmp_path):
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    service._RETAINED_ARTIFACT_ROOT = tmp_path / "artifacts"
    run1, run2 = tmp_path / "run1", tmp_path / "run2"
    run1.mkdir()
    run2.mkdir()
    service._save_verification_report(70, {"run_id": "first"}, run1)
    dest = service._finish_artifact_dir(run1, 70, "incomplete_report")
    service._save_verification_report(70, {"run_id": "second"}, run2)
    assert len(list(service._REPORT_ROOT.glob("*.json"))) == 1
    assert json.loads((service._REPORT_ROOT / "p70.json").read_text())["run_id"] == "second"
    assert json.loads((dest / "verification_report.json").read_text())["run_id"] == "first"
