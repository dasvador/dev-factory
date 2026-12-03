"""티켓 커밋의 규칙 대조 리뷰 (모델·DB 없이).

diff 는 실제 임시 저장소에서 뽑고, 리뷰어는 JSON 블록을 돌려주는 가짜이고, metrics 조인은 기록된
리뷰 파일로 확인한다.

⚠️ 판정 본체는 `app/services/rule_review.py` 에 있고 `scripts/sdk_ticket_review.py` 는 그 CLI 다
(파이프라인 단계와 계측이 **같은 판정**을 쓰도록 한 모듈로 모았다). 그래서 몽키패치는 **서비스
모듈**에 걸어야 한다 — 스크립트가 재수출한 이름에 걸면 서비스 내부 호출은 원본을 그대로 쓴다
(PR #6 의 싱글턴 재수출과 같은 함정).
"""
import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


review = _load("sdk_ticket_review")        # the CLI
metrics = _load("sdk_ticket_metrics")

from app.services import rule_review as rr  # noqa: E402 — where the judgement actually lives


@pytest.fixture
def repo(tmp_path):
    """A clone with one commit that touches a source file AND the noise files."""
    r = tmp_path / "repo"
    r.mkdir()
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=r, check=True)
    (r / "a.ts").write_text("export const a = 1;\n")
    subprocess.run(["git", "add", "."], cwd=r, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=r, check=True, env=env)
    (r / "a.ts").write_text("export const a = 2;\nconst today = new Date().toISOString().slice(0, 10);\n")
    (r / "project_structure.md").write_text("# structure\n")
    (r / "package-lock.json").write_text("{}")
    subprocess.run(["git", "add", "."], cwd=r, check=True)
    subprocess.run(["git", "commit", "-qm", "ticket work"], cwd=r, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=r, capture_output=True, text=True, check=True).stdout.strip()
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(r), str(bare)], check=True)
    return r, bare, sha


def test_diff_drops_noise_files_and_works_on_bare_and_clone(repo):
    r, bare, sha = repo
    for path in (r, bare):
        d = review.ticket_diff(str(path), sha)
        assert d["files"] == ["a.ts"] and set(d["dropped"]) == {"project_structure.md", "package-lock.json"}
        assert "toISOString" in d["diff"] and "package-lock" not in d["diff"] and not d["truncated"]
    d = review.ticket_diff(str(bare), sha, max_chars=40)
    assert d["truncated"] and d["diff"].endswith("…[diff truncated]")


def test_prompt_carries_digest_files_and_diff(repo):
    _, bare, sha = repo
    d = review.ticket_diff(str(bare), sha)
    prompt = review.build_review_prompt({"id": 7, "title": "오늘 날짜 표시"}, d, "DIGEST-TITLES")
    assert "Ticket #7: 오늘 날짜 표시" in prompt and "DIGEST-TITLES" in prompt and "- a.ts" in prompt and "```diff" in prompt


def test_parse_verdicts_takes_the_last_json_block_and_filters_statuses():
    text = ('thinking…\n```json\n{"verdicts": [{"rule": "x", "status": "ok"}]}\n```\n'
            'final:\n```json\n{"verdicts": [{"rule": "Today via toISOString", "status": "violated", "evidence": "line 2"},'
            ' {"rule": "GA4", "status": "na", "evidence": ""}, {"rule": "bogus", "status": "maybe"}], "summary": "one violation"}\n```')
    p = review.parse_verdicts(text)
    assert p["parsed"] and p["summary"] == "one violation"
    assert [v["status"] for v in p["verdicts"]] == ["violated", "na"]
    bad = review.parse_verdicts("no json here")
    assert bad["parsed"] is False and bad["verdicts"] == []


def test_review_record_counts_and_metrics_join(repo, tmp_path, monkeypatch):
    _, bare, sha = repo
    d = review.ticket_diff(str(bare), sha)
    parsed = review.parse_verdicts('```json\n{"verdicts": [{"rule": "A", "status": "violated", "evidence": "e"}, '
                                   '{"rule": "B", "status": "ok", "evidence": ""}, {"rule": "C", "status": "na", "evidence": ""}], "summary": "s"}\n```')
    rec = review.review_record(99, sha, d, parsed, model="sonnet", cost=0.12, searched=2, turns=5)
    assert (rec["violations"], rec["ok"], rec["na"]) == (1, 1, 1) and rec["reviewer_search_guide_calls"] == 2
    out = tmp_path / "reviews"
    path = review.save_review(rec, out)
    assert path.name == "ticket_99.json"

    # metrics joins it: a ticket that never searched AND violated a rule is the number we want
    sessions = tmp_path / "sessions"
    d99 = sessions / "ticket_99" / "execute_ticket_x"
    d99.mkdir(parents=True)
    (d99 / "events.jsonl").write_text(json.dumps({"event": "tool_use", "data": {"name": "mcp__sandbox__run", "input": {}}}) + "\n"
                                      + json.dumps({"event": "session_finished", "data": {"status": "success", "cli_result": {}}}) + "\n")
    monkeypatch.setattr(metrics, "SESSIONS", sessions)
    monkeypatch.setattr(metrics, "REVIEWS", out)
    row = metrics.load_ticket(99)
    assert row["review"]["violations"] == 1 and row["review"]["violated_rules"] == ["A"]
    s = metrics.summarise([row])
    assert s["reviewed"] == 1 and s["with_violations"] == [99] and s["skipped_and_violated"] == [99] and s["searched_and_violated"] == []


def test_review_ticket_dry_run_and_fake_reviewer(repo, monkeypatch):
    _, bare, sha = repo
    monkeypatch.setattr(rr, "core_digest_text", lambda guide="web_dev_guide": "DIGEST")
    ticket = {"id": 5, "title": "t", "commit_hash": sha}
    dry = asyncio.run(review.review_ticket(ticket, str(bare), model="sonnet", dry_run=True))
    assert dry["files"] == ["a.ts"] and dry["prompt_chars"] > 0 and "DIGEST" in dry["prompt"]

    async def fake_reviewer(prompt, *, model, max_turns=20, **_):
        assert "toISOString" in prompt
        return {"text": '```json\n{"verdicts": [{"rule": "Today", "status": "violated", "evidence": "slice(0, 10)"}], "summary": "x"}\n```',
                "cost": 0.05, "turns": 3, "searched": 1}

    monkeypatch.setattr(rr, "run_reviewer", fake_reviewer)
    rec = asyncio.run(review.review_ticket(ticket, str(bare), model="sonnet"))
    assert rec["violations"] == 1 and rec["reviewer_cost_usd"] == 0.05 and rec["parsed"]


def test_cli_pins_commits_without_the_db(repo, tmp_path, monkeypatch, capsys):
    _, bare, sha = repo
    monkeypatch.setattr(rr, "core_digest_text", lambda guide="web_dev_guide": "DIGEST")

    async def fake_reviewer(prompt, *, model, max_turns=20, **_):
        return {"text": '```json\n{"verdicts": [], "summary": "clean"}\n```', "cost": 0.01, "turns": 1, "searched": 0}

    monkeypatch.setattr(rr, "run_reviewer", fake_reviewer)
    rc = review.main(["--repo", str(bare), "--commit", f"5={sha}", "--out-dir", str(tmp_path / "r"), "5"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "violations=0" in out and (tmp_path / "r" / "ticket_5.json").exists()
