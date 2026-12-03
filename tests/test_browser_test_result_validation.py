"""A malformed agent report must not open the production verification gate."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.browser_test_service import BrowserTestResultError, BrowserTestService
from app.services.browser_test_report import parse_report


def report(payload):
    return f"<<<BUGS_JSON>>>\n{payload}\n<<<END_BUGS_JSON>>>"


def completed_payload():
    return {
        "schema_version": 1, "status": "completed", "bugs": [],
        "checks": [{"id": name, "outcome": "passed", "page_url": "https://example.test/page",
                    "actions": "Performed the check", "expected": "Expected behavior",
                    "observed": "Observed expected behavior", "reason": ""}
                   for name in ("access", "interaction", "layout", "scope:unmapped", "console")],
    }


def execution_report(status="completed", bugs=None):
    payload = completed_payload()
    payload["status"] = status
    payload["bugs"] = bugs or []
    return report(json.dumps(payload))


def report_with_check_gap(kind, bugs=None):
    payload = completed_payload()
    if kind == "missing":
        payload["checks"].pop()
    else:
        payload["checks"][0]["outcome"] = "failed"
    payload["bugs"] = bugs or []
    return report(json.dumps(payload))


@pytest.mark.parametrize("response", [
    report("[]"),
    "Tests finished.\n" + report("[]") + "\nDone.",
    " [] \n",
    "```json\n[]\n```",
    "```\n[]\n```",
    "```json\n[]```",
    report("```json\n[]```"),
    report("``` [] ```"),
    "형식대로 <<<BUGS_JSON>>> 블록을 출력합니다.\n" + report("[]"),
])
def test_explicit_empty_reports_are_valid(response):
    assert BrowserTestService._parse_bugs_from_result(response) == []


@pytest.mark.parametrize("wrapper", [
    report, lambda payload: payload,
    lambda payload: report(f"```json\n{payload}\n```"),
    lambda payload: report(f"```json {payload}```"),
    lambda payload: "<<<BUGS_JSON>>> 블록을 출력합니다.\n" + report(payload),
])
def test_valid_bug_reports_preserve_observations_and_legacy_fields(wrapper):
    bugs = [
        {"title": "Save fails", "observed": {"what_you_saw": "Error"}, "expected": "Saved"},
        {"title": "Broken layout", "description": "Legacy report"},
    ]
    assert BrowserTestService._parse_bugs_from_result(wrapper(json.dumps(bugs))) == bugs


@pytest.mark.parametrize("response", [
    "", "   ", None,
    "No bugs found", "E2E login blocked: external OAuth only",
    "Login failed; pending checks: []",
    "```json\n[]\n```\nLogin failed",
    report("["),
    report("[invalid]") + "\n[]",
    "<<<BUGS_JSON>>>\n[]",
    "[]\n<<<END_BUGS_JSON>>>",
    "<<<END_BUGS_JSON>>>\n[]\n<<<BUGS_JSON>>>",
    report("[]") + "\n" + report('[{"title": "Failure"}]'),
    report('[{"title": "Failure"}]') + "\n" + report("[]"),
    report("[]") + "\n<<<BUGS_JSON>>>",
    '<<<BUGS_JSON>>>[{"title":"Failure"}]\n' + report("[]"),
    "<<<BUGS_JSON>>>\n" + report("[]"),
    report('```json [{"title": "Failure"}]'),
    report("{}"), report("null"), report('""'),
    report("[null]"), report("[[]]"), report('["failure"]'),
    report("[{}]"), report('[{"title": ""}]'),
    report('[{"title": "   "}]'), report('[{"title": 1}]'),
    report('[{"title": "Valid bug"}, null]'),
])
def test_invalid_or_ambiguous_reports_raise_instead_of_returning_no_bugs(response):
    with pytest.raises(BrowserTestResultError):
        BrowserTestService._parse_bugs_from_result(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("deduped", [False, True])
@pytest.mark.parametrize("response, outcome", [
    ("Login failed; pending checks: []", "parse_error"),
    (report("{}"), "parse_error"),
    (report("[invalid]"), "parse_error"),
    (report("[]"), "incomplete_report"),
    (execution_report(), "verified"),
    (execution_report("blocked"), "incomplete_report"),
    # a report WITH bugs goes to the bug flow — never verified while a check is unmet, but
    # never a strike against the retry budget either (an ordinary fix loop is not a failure)
    (execution_report("partial", [{"title": "Save fails"}]), "bugs_unverified"),
    (report_with_check_gap("failed", [{"title": "Save fails"}]), "bugs_unverified"),
    (report('[{"title": "Save fails", "description": "Error"}]'), "bugs_unverified"),
    (report('```json [{"title": "Save fails"}]```'), "bugs_unverified"),
    (report_with_check_gap("missing"), "incomplete_report"),
    (report_with_check_gap("failed"), "incomplete_report"),        # failed, but no bug filed
    (execution_report(bugs=[{"title": "Save fails"}]), "bugs_found"),
    ("", "no_result"),
])
async def test_project_verification_retries_invalid_reports_and_cleans_up(
    monkeypatch, tmp_path, response, outcome, deduped,
):
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    service._allow_parse_retry = AsyncMock(return_value=True)
    service._record_parse_failure = AsyncMock()
    service._clear_parse_failures = AsyncMock()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(run_dir))
    service._update_test_time = AsyncMock()
    service._reset_test_time = AsyncMock()
    service._mark_verified = AsyncMock()
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._build_test_prompt = Mock(return_value="Test prompt")
    snapshot = {"records": 1}
    service._snapshot_table_ids = AsyncMock(return_value=snapshot)
    service._cleanup_test_data = AsyncMock()
    service._create_bug_tickets = AsyncMock(return_value={
        "created": 0 if deduped else 1, "recurred": 0, "parked": 0, "suppressed": 0,
    })
    service._get_remote_head_commit = AsyncMock(return_value="a" * 40)
    service._build_diff_context = AsyncMock(return_value={"production_files": ["src/app/page.tsx"]})
    service._finish_artifact_dir = Mock()
    service._cleanup_artifacts = Mock()
    config_paths = []

    async def run_phase(**kwargs):
        config_paths.append(kwargs["mcp_config_path"])
        (run_dir / "console.log").write_text("Browser evidence")
        return response

    service._run_browser_test_phase = AsyncMock(side_effect=run_phase)
    await service._test_project(70, "Example", "https://example.test", "Example app")

    expected_verified = outcome == "verified" or (outcome == "bugs_found" and deduped)
    if expected_verified:
        service._mark_verified.assert_awaited_once_with(70, "a" * 40)
        service._reset_test_time.assert_not_awaited()
    else:
        service._mark_verified.assert_not_awaited()
    if outcome in {"parse_error", "no_result", "incomplete_report"}:
        service._reset_test_time.assert_awaited_once_with(70)
        service._clear_parse_failures.assert_not_awaited()
    else:
        service._reset_test_time.assert_not_awaited()
        service._clear_parse_failures.assert_awaited_once_with(70)
    if outcome in {"parse_error", "incomplete_report"}:
        service._record_parse_failure.assert_awaited_once_with(70)
    else:
        service._record_parse_failure.assert_not_awaited()
    if outcome in {"bugs_found", "bugs_unverified"}:
        service._create_bug_tickets.assert_awaited_once()
    else:
        service._create_bug_tickets.assert_not_awaited()

    reason = None if outcome == "verified" else ("bugs_found" if outcome == "bugs_unverified" else outcome)
    service._finish_artifact_dir.assert_called_once_with(run_dir, 70, reason)
    service._cleanup_test_data.assert_awaited_once_with(70, snapshot)
    service._cleanup_artifacts.assert_called_once()
    assert 70 not in service._testing_project_ids
    assert config_paths and all(not Path(path).exists() for path in config_paths)
    saved = json.loads((service._REPORT_ROOT / "p70.json").read_text())
    assert saved["project_id"] == 70
    assert saved["target_commit"] == "a" * 40
    assert saved["environment"] == "dev"
    assert saved["mode"] == "diff"
    assert saved["verification_gate"] == ("passed" if expected_verified else "blocked")
    assert json.loads((run_dir / "verification_report.json").read_text()) == saved


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("schema_version", 2), ("status", "pass"),
    ("checks", {}), ("bugs", {}),
])
def test_rejects_invalid_report_envelope(field, value):
    payload = completed_payload()
    payload[field] = value
    with pytest.raises(BrowserTestResultError):
        parse_report(report(json.dumps(payload)))


@pytest.mark.parametrize("field,value", [
    ("outcome", "complete"), ("observed", ""), ("expected", None),
    ("actions", []), ("page_url", ""), ("id", ""),
])
def test_performed_check_requires_observation_and_execution_details(field, value):
    payload = completed_payload()
    payload["checks"][0][field] = value
    with pytest.raises(BrowserTestResultError):
        parse_report(report(json.dumps(payload)))


def test_duplicate_fields_or_check_ids_cannot_replace_failure_with_pass():
    with pytest.raises(BrowserTestResultError):
        parse_report('{"status":"blocked", "status":"completed"}')
    payload = completed_payload()
    payload["checks"].append(payload["checks"][0])
    with pytest.raises(BrowserTestResultError):
        parse_report(json.dumps(payload))


@pytest.mark.parametrize("outcome", ["blocked", "not_run"])
def test_unperformed_checks_require_a_reason_but_no_invented_observation(outcome):
    payload = completed_payload()
    payload["checks"][0] = {"id": "access", "outcome": outcome,
                             "expected": "Login succeeds", "reason": "No account configured"}
    parsed = parse_report(json.dumps(payload))
    assert f"check:access:{outcome}" in parsed.unmet_requirements("diff")
    del payload["checks"][0]["reason"]
    with pytest.raises(BrowserTestResultError):
        parse_report(json.dumps(payload))


def test_mode_specific_coverage_and_missing_check_gate():
    payload = completed_payload()
    parsed = parse_report(json.dumps(payload))
    assert parsed.unmet_requirements("diff") == []
    assert parsed.unmet_requirements("full") == ["missing_check:mobile_layout", "missing_check:flicker"]
    payload["checks"].pop()
    assert "missing_check:console" in parse_report(json.dumps(payload)).unmet_requirements("diff")


def test_failed_or_extra_unrun_check_blocks_even_when_status_claims_completed():
    payload = completed_payload()
    payload["checks"][0]["outcome"] = "failed"
    assert "check:access:failed" in parse_report(json.dumps(payload)).unmet_requirements("diff")
    payload = completed_payload()
    payload["checks"].append({"id": "save-and-reload", "outcome": "not_run",
                               "expected": "Record remains saved", "reason": "Timeout"})
    assert "check:save-and-reload:not_run" in parse_report(json.dumps(payload)).unmet_requirements("diff")



# ------------------------------------------------------------------ not_applicable ----

def _payload_with(outcomes, mode_checks=("access", "interaction", "layout", "console")):
    from app.services.browser_test_report import parse_report

    checks = []
    for name in mode_checks:
        outcome = outcomes.get(name, "passed")
        performed = outcome in ("passed", "failed")
        checks.append({"id": name, "outcome": outcome,
                       "page_url": "https://e.test" if performed else "",
                       "actions": "did it" if performed else "", "expected": "works",
                       "observed": "worked" if performed else "",
                       "reason": "" if performed else "copy-text change, no user flow"})
    return parse_report(report(json.dumps({"schema_version": 1, "status": "completed",
                                           "checks": checks, "bugs": []})))


def test_interaction_may_honestly_not_apply():
    assert _payload_with({"interaction": "not_applicable"}).unmet_requirements("diff") == []


@pytest.mark.parametrize("name", ["access", "layout", "console"])
def test_the_always_applicable_checks_cannot_be_waved_off(name):
    unmet = _payload_with({name: "not_applicable"}).unmet_requirements("diff")
    assert unmet == [f"check:{name}:not_applicable"]


def test_not_applicable_needs_a_reason():
    from app.services.browser_test_report import BrowserTestResultError, parse_report

    bad = {"schema_version": 1, "status": "completed", "bugs": [], "checks": [
        {"id": "interaction", "outcome": "not_applicable", "expected": "works", "reason": ""}]}
    with pytest.raises(BrowserTestResultError):
        parse_report(report(json.dumps(bad)))


def test_the_prompt_example_is_a_complete_passing_report():
    """Models copy the example: it must not be a partial / not_run report."""
    import re as _re

    from app.services.browser_test_report import REPORT_INSTRUCTIONS, parse_report

    example = parse_report(_re.search(r"<<<BUGS_JSON>>>.*?<<<END_BUGS_JSON>>>", REPORT_INSTRUCTIONS,
                                      _re.DOTALL).group(0))
    assert example.status == "completed"
    assert {c["outcome"] for c in example.checks} == {"passed"}


def test_not_applicable_needs_no_expected_value():
    """Live report (#206, docs-only diff): interaction n/a with a reason and empty fields."""
    from app.services.browser_test_report import BrowserTestResultError, parse_report

    checks = [{"id": name, "outcome": "passed", "page_url": "http://localhost:4000/",
               "actions": "did it", "expected": "works", "observed": "worked", "reason": ""}
              for name in ("access", "layout", "console")]
    checks.insert(1, {"id": "interaction", "outcome": "not_applicable", "page_url": "http://localhost:4000/",
                      "actions": "", "expected": "", "observed": "",
                      "reason": "Changed files are documents/*.md — no user-facing flow"})
    parsed = parse_report(report(json.dumps({"schema_version": 1, "status": "completed",
                                             "checks": checks, "bugs": []})))
    assert parsed.unmet_requirements("diff") == []
    # blocked / not_run still owe an expected value
    checks[1].update(outcome="blocked")
    with pytest.raises(BrowserTestResultError):
        parse_report(report(json.dumps({"schema_version": 1, "status": "partial", "checks": checks, "bugs": []})))
