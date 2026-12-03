"""Structured browser observations and deterministic verification prerequisites.

This validates what the agent reports, not whether browser actions really occurred.
Feature selection is supplied by the server; independent tool receipts remain a separate contract.
"""

import json
import re
from dataclasses import dataclass


class BrowserTestResultError(ValueError):
    """The agent did not return an unambiguous, valid report."""


def required_checks(mode: str) -> tuple:
    common = ("access", "interaction", "layout", "console")
    return common + (("mobile_layout", "flicker") if mode == "full" else ())


# A required check that may honestly not apply — a change with no user flow to exercise (copy
# text, a static page). It still needs a reason, and it can never stand in for `access`,
# `layout` or `console`: those apply to every page that exists.
NOT_APPLICABLE_ALLOWED = frozenset({"interaction"})


@dataclass
class BrowserTestReport:
    status: str
    checks: list
    bugs: list
    legacy: bool = False

    def unmet_requirements(self, mode: str, *, extra_required=(), allow_not_applicable=()) -> list:
        reasons = []
        if self.status != "completed":
            reasons.append(f"execution_status:{self.status}")
        by_id = {check["id"]: check for check in self.checks}
        for name in (*required_checks(mode), *extra_required):
            if name not in by_id:
                reasons.append(f"missing_check:{name}")
        required = set(required_checks(mode)) | set(extra_required)
        optional_outcomes = NOT_APPLICABLE_ALLOWED | set(allow_not_applicable)
        for check in self.checks:
            outcome = check["outcome"]
            if outcome == "passed":
                continue
            if outcome == "not_applicable" and (check["id"] not in required
                                                or check["id"] in optional_outcomes):
                continue
            reasons.append(f"check:{check['id']}:{outcome}")
        return reasons


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BrowserTestResultError("duplicate JSON field")
        result[key] = value
    return result


def _payload(result: str):
    start_marker, end_marker = "<<<BUGS_JSON>>>", "<<<END_BUGS_JSON>>>"
    if not isinstance(result, str) or not result.strip():
        raise BrowserTestResultError("empty or non-text response")
    if len(result) > 500_000:
        raise BrowserTestResultError("report exceeds size limit")
    if start_marker in result or end_marker in result:
        if result.count(end_marker) != 1 or start_marker not in result:
            raise BrowserTestResultError("missing or repeated report markers")
        start_idx = result.rindex(start_marker) + len(start_marker)
        end_idx = result.index(end_marker)
        if end_idx < start_idx:
            raise BrowserTestResultError("report markers are out of order")
        for earlier in result[:start_idx - len(start_marker)].split(start_marker)[1:]:
            candidate = earlier.strip()
            if not candidate or candidate.startswith(("[", "{", "```")):
                raise BrowserTestResultError("multiple or incomplete report blocks")
        payload = result[start_idx:end_idx].strip()
    else:
        payload = result.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", payload, re.DOTALL)
    if fenced:
        payload = fenced.group(1).strip()
    try:
        return json.loads(payload, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as e:
        raise BrowserTestResultError("invalid report JSON") from e


def _text(value, field, *, optional=False):
    if not isinstance(value, str) or (not optional and not value.strip()) or len(value) > 4000:
        raise BrowserTestResultError(f"invalid check field: {field}")
    return value.strip()


def parse_report(result: str) -> BrowserTestReport:
    data = _payload(result)
    legacy = isinstance(data, list)
    if not legacy and not isinstance(data, dict):
        raise BrowserTestResultError("report must be an object or legacy bug array")
    bugs = data if legacy else data.get("bugs")
    if not isinstance(bugs, list) or len(bugs) > 100:
        raise BrowserTestResultError("bugs must be an array with at most 100 entries")
    for bug in bugs:
        if not isinstance(bug, dict) or not isinstance(bug.get("title"), str) or not bug["title"].strip():
            raise BrowserTestResultError("each bug must have a nonempty title")
    if legacy:
        return BrowserTestReport("unknown", [], bugs, legacy=True)
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise BrowserTestResultError("unsupported schema_version")
    status = data.get("status")
    if status not in ("completed", "partial", "blocked"):
        raise BrowserTestResultError("invalid execution status")
    checks = data.get("checks")
    if not isinstance(checks, list) or len(checks) > 100:
        raise BrowserTestResultError("checks must be an array with at most 100 entries")
    cleaned, seen = [], set()
    for check in checks:
        if not isinstance(check, dict):
            raise BrowserTestResultError("each check must be an object")
        name = _text(check.get("id"), "id")
        if name in seen:
            raise BrowserTestResultError("duplicate check id")
        seen.add(name)
        outcome = check.get("outcome")
        if outcome not in ("passed", "failed", "blocked", "not_run", "not_applicable"):
            raise BrowserTestResultError("invalid check outcome")
        performed = outcome in ("passed", "failed")
        cleaned.append({
            "id": name, "outcome": outcome,
            "page_url": _text(check.get("page_url", ""), "page_url", optional=not performed),
            "actions": _text(check.get("actions", ""), "actions", optional=not performed),
            # not_applicable = nothing to run, so nothing is expected — only the reason is.
            # Live (#206, 2026-10-04): a docs-only diff got a correct `interaction` n/a with
            # `expected: ""`, and requiring it rejected the whole report as unparseable.
            "expected": _text(check.get("expected", ""), "expected",
                              optional=outcome == "not_applicable"),
            "observed": _text(check.get("observed", ""), "observed", optional=not performed),
            "reason": _text(check.get("reason", ""), "reason", optional=performed),
        })
    return BrowserTestReport(status, cleaned, bugs)


REPORT_INSTRUCTIONS = """Return ONE versioned execution report between the markers below.
Do not return a bare bug array. No bugs found does NOT mean testing was completed.

Before testing, list the target pages and planned interactions. Record every required
check and any additional planned scenario; do not omit checks you could not run.
Outcomes: passed | failed | blocked | not_run | not_applicable.
- failed: you ran it and the app misbehaved. Report the bug in "bugs" as well.
- blocked / not_run: you could not run it. Give the reason; never invent observations.
- not_applicable: only for "interaction" (or your own extra checks) when the change has no
  user flow to exercise, e.g. a copy-text edit. Give the reason. access, layout and console
  always apply.
- access: reach target pages and complete login if needed (public pages count as passed).
- interaction: execute the key user flows affected by the changes (all discovered flows in full mode).
- layout: inspect the target pages for obvious breakage at desktop size.
- console: inspect browser console/network errors after the interactions.
- Full mode additionally requires mobile_layout (375x812) and flicker (two observations).
These fixed IDs are required. Add uniquely named checks for other planned scenarios.

For every performed check, provide page_url, actions, expected, and observed.
For blocked/not_run checks, provide expected and reason; never invent observations.
status is completed only when the entire planned scope was executed; otherwise use
partial or blocked. A failed check stays failed even if its bug is already known.
If login fails or access is unavailable, return blocked with reasons for unrun checks.
Return bugs you actually observed even when execution is partial/blocked.
Do not include credentials, session tokens, or personal data in this report.

<<<BUGS_JSON>>>
{
  "schema_version": 1,
  "status": "completed",
  "checks": [
    {
      "id": "access",
      "outcome": "passed",
      "page_url": "https://app.example/target",
      "actions": "Opened the target page and signed in through the app UI",
      "expected": "Target page is accessible",
      "observed": "Target page is visible",
      "reason": ""
    },
    {
      "id": "interaction",
      "outcome": "passed",
      "page_url": "https://app.example/target",
      "actions": "Created an item, edited it, deleted it",
      "expected": "Each step succeeds and the list updates",
      "observed": "The item appeared, changed, and disappeared as expected",
      "reason": ""
    }
  ],
  "bugs": []
}
<<<END_BUGS_JSON>>>
(The example shows two checks; your report must contain every required check.)

Use [] for bugs when none were observed; keep status and checks truthful.
Each bug uses the existing format:
{"title": "Short bug title", "observed": {"url": "URL", "what_you_saw": "Actual symptom",
"console": "Verbatim error or empty string", "steps": "Steps actually performed"},
"expected": "Expected behavior", "suspected_cause": "Optional unverified hypothesis"}.
**Only `observed` is treated as fact.** Never present suspected_cause as an observation.
"""
