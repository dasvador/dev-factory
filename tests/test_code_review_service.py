"""Tests for Code Review Service (post-E2E [CODE REVIEW] ticket registration)."""

import inspect
import json
import logging
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import code_review_service as crs
from app.services.code_review_service import (
    CodeReviewService,
    _ISSUE_START,
    _ISSUE_END,
)


# ----------------------------- _parse_issues -----------------------------

class TestParseIssues:
    def test_marker_parse_filters_non_critical(self):
        issues = [
            {"title": "SQL injection", "severity": "critical", "file": "a.ts:10", "description": "x"},
            {"title": "naming nit", "severity": "low", "file": "b.ts:5", "description": "y"},
            {"title": "conn leak", "severity": "high", "file": "c.ts:1", "description": "z"},
        ]
        text = "preamble\n{}\n{}\n{}\ntrailer".format(_ISSUE_START, json.dumps(issues), _ISSUE_END)
        out = CodeReviewService._parse_issues(text)
        titles = [i["title"] for i in out]
        assert titles == ["SQL injection", "conn leak"]

    def test_empty_array(self):
        text = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
        assert CodeReviewService._parse_issues(text) == []

    def test_fallback_without_markers(self):
        issues = [{"title": "auth bypass", "severity": "critical", "file": "x", "description": "d"}]
        text = "blah blah " + json.dumps(issues) + " end"
        out = CodeReviewService._parse_issues(text)
        assert len(out) == 1 and out[0]["title"] == "auth bypass"

    def test_bad_json_returns_empty(self):
        text = "{}\nnot json at all\n{}".format(_ISSUE_START, _ISSUE_END)
        assert CodeReviewService._parse_issues(text) == []

    def test_missing_title_dropped(self):
        issues = [{"severity": "critical", "file": "x", "description": "d"}]
        text = "{}\n{}\n{}".format(_ISSUE_START, json.dumps(issues), _ISSUE_END)
        assert CodeReviewService._parse_issues(text) == []


# ----------------------------- review_and_register orchestration -----------------------------

def _svc():
    return CodeReviewService()


@pytest.mark.asyncio
async def test_skip_when_no_production_files():
    svc = _svc()
    with patch.object(svc, "_extract_diff", new=AsyncMock()) as extract, \
         patch.object(svc, "_already_reviewed", new=AsyncMock()) as reviewed:
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=[],
        )
    assert created == 0
    reviewed.assert_not_called()
    extract.assert_not_called()


@pytest.mark.asyncio
async def test_skip_when_missing_repo_fields():
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock()) as reviewed:
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    reviewed.assert_not_called()


@pytest.mark.asyncio
async def test_skip_when_already_reviewed():
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=True)), \
         patch.object(svc, "_extract_diff", new=AsyncMock()) as extract:
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    extract.assert_not_called()


@pytest.mark.asyncio
async def test_diff_extract_failure_does_not_record(tmp_path):
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_extract_diff", new=AsyncMock(return_value=(None, False, [], []))), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    record.assert_not_called()  # extract failed → retry next cycle


@pytest.mark.asyncio
async def test_clone_failure_does_not_record(tmp_path):
    """클론 실패도 last_reviewed 를 전진시키면 안 된다 — 그 커밋이 영영 리뷰되지 않는다."""
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo", new=AsyncMock(return_value=(tmp_path, None))), \
         patch.object(svc, "_extract_diff", new=AsyncMock()) as extract, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    extract.assert_not_called()
    record.assert_not_called()


@pytest.mark.asyncio
async def test_empty_diff_records_and_skips_review(tmp_path):
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_extract_diff", new=AsyncMock(return_value=("   ", False, [], []))), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record, \
         patch.object(svc, "_register_tickets", new=AsyncMock()) as register:
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    record.assert_awaited_once_with(1, "b")
    register.assert_not_called()


@pytest.mark.asyncio
async def test_happy_path_registers_and_records(tmp_path):
    svc = _svc()
    from app.services.claude_service import claude_service as real_cs
    # 게이트가 실제 파일과 대조하므로, 인용이 실재하는 최소 저장소를 만들어 준다.
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.ts").write_text("const q = `SELECT * FROM t WHERE id=${id}`;", encoding="utf-8")
    issues = [{
        "title": "SQLi", "severity": "critical", "file": "src/a.ts:1",
        "evidence": "SELECT * FROM t WHERE id=${id}",
        "claim_type": "present", "description": "d",
    }]
    claude_out = "{}\n{}\n{}".format(_ISSUE_START, json.dumps(issues), _ISSUE_END)
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo", new=AsyncMock(return_value=(tmp_path, repo))), \
         patch.object(svc, "_extract_diff", new=AsyncMock(return_value=("diff --git ...", False, [], []))), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record, \
         patch.object(svc, "_register_tickets", new=AsyncMock(return_value=1)) as register, \
         patch.object(real_cs, "_run_claude", new=AsyncMock(return_value=claude_out)):
        created = await svc.review_and_register(
            project_id=7, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="head1", production_files=["a.ts"],
        )
    assert created == 1
    register.assert_awaited_once()
    record.assert_awaited_once_with(7, "head1")


@pytest.mark.asyncio
async def test_exceptions_are_swallowed():
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(side_effect=RuntimeError("boom"))):
        created = await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0


# ----------------------------- _register_tickets dedup -----------------------------

class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    """`_register_tickets` 가 보는 세션.

    ⚠️ 행은 `(id, title, description)` 이다 — dedup 이 제목 유사도와 근거 키 **두 축**을
    쓰고, 억제 로그가 어느 티켓에 걸렸는지를 남기기 때문이다. 제목만 돌려주면 근거 축이
    통째로 죽은 채 초록이 된다.
    """

    def __init__(self, existing_titles, existing_descriptions=None, existing_ids=None):
        descs = existing_descriptions or [""] * len(existing_titles)
        ids = existing_ids or list(range(1, len(existing_titles) + 1))
        self._existing = list(zip(ids, existing_titles, descs))
        self.added = []
        self.committed = False
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, *a, **k):
        self.statements.append(a[0] if a else None)
        return _FakeResult(list(self._existing))

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_register_tickets_dedup_skips_existing():
    svc = _svc()
    session = _FakeSession(existing_titles=["[CODE REVIEW] SQL injection in login"])
    issues = [
        {"title": "SQL injection in login", "severity": "critical", "file": "a", "description": "d"},
        {"title": "Path traversal in upload", "severity": "high", "file": "b", "description": "d2"},
    ]

    def maker():
        return session

    # First issue is a near-duplicate of an existing title; second is new.
    async def fake_dup(db, project_id, new_title, existing_titles):
        return "SQL injection" in new_title

    with patch("app.models.async_session_maker", maker), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(side_effect=fake_dup)):
        created = await svc._register_tickets(project_id=3, issues=issues)

    assert created == 1
    assert len(session.added) == 1
    assert session.added[0].title == "[CODE REVIEW] Path traversal in upload"
    assert session.committed is True


@pytest.mark.asyncio
async def test_register_tickets_created_registered():
    """[CODE REVIEW] tickets are REGISTERED (the review runs off-peak, so the fix runs
    right away on current code)."""
    from app.models.ticket import TicketStatus
    svc = _svc()
    session = _FakeSession(existing_titles=[])
    issues = [{"title": "hardcoded secret", "severity": "critical", "file": "a", "description": "d"}]
    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        created = await svc._register_tickets(project_id=3, issues=issues)
    assert created == 1
    assert session.added[0].status == TicketStatus.REGISTERED


# ----------------------------- helpers for scheduled-review tests -----------------------------

class _CountResult:
    def __init__(self, n):
        self._n = n

    def scalar(self):
        return self._n


class _BusySession:
    """Session used only for run_scheduled_review's busy-slot count query."""
    def __init__(self, busy=0):
        self.busy = busy

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, *a, **k):
        return _CountResult(self.busy)


def _patch_slots(n=3):
    from app.core.config import settings
    return patch.object(settings, "max_concurrent_executors", n)


@pytest.mark.asyncio
async def test_register_tickets_empty_noop():
    svc = _svc()
    assert await svc._register_tickets(project_id=3, issues=[]) == 0


@pytest.mark.asyncio
async def test_register_tickets_dedup_against_browser_test_titles():
    """Cross-layer dedup: an issue E2E already filed as a [Browser Test] ticket
    must not be re-filed by the code reviewer."""
    svc = _svc()
    session = _FakeSession(existing_titles=["[Browser Test] SQL Injection in /api/memos/search"])
    issues = [{"title": "SQL Injection in search route", "severity": "critical", "file": "a", "description": "d"}]
    seen = {}

    async def fake_dup(db, project_id, new_title, existing_titles):
        seen["existing"] = list(existing_titles)
        return any("SQL Injection" in t for t in existing_titles)

    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(side_effect=fake_dup)):
        created = await svc._register_tickets(project_id=3, issues=issues)

    assert created == 0  # deduped against the [Browser Test] ticket
    assert any(t.startswith("[Browser Test]") for t in seen["existing"])  # browser-test titles are candidates
    assert session.added == []


# ------------------- 근거 키 dedup (2026-08-31 #3807/#3808 재발 방지) -------------------
#
# 실제 사고의 두 티켓 원문. **지어낸 문자열을 쓰지 않는다** — 이 파일이 막으려는 실패는
# "제목이 산문이라 매번 달라진다"이고, 손으로 쓴 그럴듯한 제목 쌍은 그 성질을 재현하지
# 못한다(배포 실패 분류의 `tests/fixtures/coolify_deploy_logs/` 와 같은 이유).
_T3807 = ("[CODE REVIEW] 문의 상세: 외부 수신 메일 본문을 정화 없이 "
          "dangerouslySetInnerHTML 로 렌더 — 어드민 세션 탈취 가능한 저장형 XSS")
_T3808 = ("[CODE REVIEW] 문의 메시지 본문(외부 메일 원문)을 어드민 문서에 그대로 주입 — "
          "저장형 XSS (#3779 와 동일 유형이 여기만 남음)")
# 리뷰어가 내는 `title` 에는 접두사가 없다 — `_register_tickets` 가 붙인다.
_PREFIX = "[CODE REVIEW] "
_S3807 = _T3807[len(_PREFIX):]
_S3808 = _T3808[len(_PREFIX):]
_FILE_545 = "src/app/leads/InquiriesClient.tsx:545"
_EVIDENCE_545 = ("dangerouslySetInnerHTML={{ __html: m.body_text || "
                 "t('inquiries.messages.noBody') }}")
# 여러 줄 인용 표본 — #3298 원문 그대로. 등록본 21건 중 18건이 이 모양이다.
_EVIDENCE_MULTILINE = """      body: JSON.stringify({
        model: body.model || 'gpt-4o-mini',
        messages: body.messages,
        temperature: body.temperature ?? 0.7,
        max_tokens: body.max_tokens ?? 2000,
      }),"""


def _issue_545(title):
    return {
        "title": title, "severity": "critical", "file": _FILE_545,
        "evidence": _EVIDENCE_545, "claim_type": "present", "description": "설명",
    }


def test_the_incident_titles_do_not_match_so_the_title_rule_cannot_do_this_job():
    """근거 키가 왜 필요한지를 고정한다.

    두 티켓은 같은 파일·같은 줄·같은 근거를 든 **같은 지적**인데 제목 겹침은 0.40 이라
    임계 0.6 에 못 미친다. 이 단언이 깨진다면(= 제목 규칙이 이걸 잡게 됐다면) 누군가
    임계값을 낮춘 것이고, 그건 실측으로 금지된 방향이다
    (`browser_test_service._title_matches` 주석 — 보안 신고를 삼킨다).
    """
    from app.services.browser_test_service import BrowserTestService
    assert BrowserTestService._title_matches(_T3807, _T3808) is False


def test_evidence_key_binds_the_two_incident_reports():
    from app.services.code_review_service import issue_dedup_key
    assert issue_dedup_key(_issue_545(_S3807)) == issue_dedup_key(_issue_545(_S3808)) != ""


def test_bodies_already_in_the_db_still_yield_the_same_key():
    """⚠️ **이게 「한 쌍」을 지키는 본체다. 아래 왕복 테스트는 절반만 지킨다.**

    왕복 테스트는 *현재* compose ↔ *현재* parse 만 잠근다. 그래서 한쪽만 고치는 변경은
    잡지만 **양쪽을 함께** 고치는 변경(= 정상적인 리팩터링 모양)은 초록으로 통과시키고,
    그때 **이미 DB 에 등록된 티켓의 키가 전부 사라진다**. 재현(PR #255 리뷰): compose
    헤딩과 `_EVIDENCE_BLOCK_RE` 를 함께 바꾸면 이 파일은 135 passed 그대로인데 실제
    등록본은 4/4 키를 잃었다.

    그래서 fixture 는 `compose()` 로 만들지 않는다 — 라이브 DB 의 원문이다. 문구 변경은
    **허용하되**(되읽기가 옛 형식도 받도록 넓히면 초록) 조용히 죽는 경로만 막는다.
    모집단·선정 근거는 `tests/fixtures/code_review_bodies/README.md`.

    ⚠️ **「키가 있나」가 아니라 「맞는 키인가」를 본다.** 처음엔 `assert lost == []` 였는데,
    그러면 되읽기가 인용을 **잘라서** 읽어도 초록이다. 재현(2차 리뷰): 되읽기를 첫 줄로
    자르는 변이가 140 passed 를 유지하면서 #3198 의 키를 **905자 → 78자**, #3298 을
    **162자 → 22자** 로 만들었다. 운영에서는 그 잘린 키가 상대와 안 맞아 근거 축이 조용히
    죽는다 — 실측상 등록본 21건 중 **18건이 여러 줄 인용**이라 주된 모양이 그쪽이다.
    그래서 기대 키를 `expected_keys.json` 에 golden 으로 동결한다.
    """
    import json
    from pathlib import Path
    from app.services.code_review_service import description_dedup_key
    root = Path(__file__).parent / "fixtures" / "code_review_bodies"
    expected = json.loads((root / "expected_keys.json").read_text(encoding="utf-8"))
    bodies = [p for p in sorted(root.glob("*.md")) if p.stem.isdigit()]
    assert len(bodies) >= 4, "동결된 실제 본문이 사라졌다"
    assert {p.stem for p in bodies} == set(expected), "본문과 golden 키의 집합이 어긋난다"
    got = {p.stem: description_dedup_key(p.read_text(encoding="utf-8")) for p in bodies}
    assert got == expected, "이미 등록된 본문의 키가 달라졌다(근거 축 dedup 이 조용히 죽는다)"


def test_the_only_real_absent_claim_carries_its_discriminator():
    """부재 주장의 키에는 `absent_pattern` 이 함께 들어간다.

    #3198 은 근거 블록을 가진 21건 중 **유일한 부재 주장**이다(실측). 지어낸 입력이 아니라
    이 표본으로 고정한다 — 되읽기 문장이 바뀌면 여기서 걸린다.
    """
    from pathlib import Path
    from app.services.code_review_service import description_dedup_key
    body = (Path(__file__).parent / "fixtures" / "code_review_bodies" / "3198.md").read_text(
        encoding="utf-8")
    assert "\n#absent:" in description_dedup_key(body)


def test_two_absent_claims_on_the_same_line_are_not_the_same_bug():
    """부재 주장의 인용은 결함이 아니라 **위치**다(게이트가 부재 주장에도 evidence 를
    요구하므로). 같은 핸들러의 「권한 검사 없음」과 「CSRF 검사 없음」은 같은 줄을 인용하는
    **서로 다른 결함**이고, 그 변별자는 `absent_pattern` 이다. 여기서 잘못 묶이면 보안
    지적이 조용히 삼켜지는 방향이라 갈라 둔다."""
    from app.services.code_review_service import issue_dedup_key
    base = {
        "file": "src/app/api/inquiries/route.ts:12",
        "evidence": "export async function POST(req: Request) { const body = await req.json();",
        "claim_type": "absent",
    }
    a = dict(base, title="권한 검사 없음", absent_pattern="assertAdminRole")
    b = dict(base, title="CSRF 검사 없음", absent_pattern="assertSameOrigin")
    assert issue_dedup_key(a) != issue_dedup_key(b)
    # 같은 부재 주장끼리는 여전히 묶인다.
    assert issue_dedup_key(a) == issue_dedup_key(dict(a, title="관리자 권한 확인 누락"))


def test_evidence_key_survives_the_ticket_body_roundtrip():
    """`compose_issue_description` 이 쓰고 `description_dedup_key` 가 읽는다.

    이 왕복이 깨지면 dedup 은 **예외 없이 조용히** 무력화된다(모든 기존 티켓의 키가
    빈 문자열이 되어 제목 규칙으로만 떨어진다).
    """
    from app.services.code_review_service import (
        compose_issue_description, description_dedup_key, issue_dedup_key,
    )
    issue = _issue_545(_S3807)
    body = compose_issue_description(issue)
    assert description_dedup_key(body) == issue_dedup_key(issue) != ""

    # ⚠️ **한 줄 인용만으로 왕복을 잠그면 주된 모양을 안 지킨다.** 등록본 21건 중
    # **18건이 여러 줄**이고(한 줄은 3건뿐), 되읽기가 인용을 잘라 읽는 변이는 한 줄
    # 표본에서는 아무 차이도 만들지 않는다. 아래 인용은 #3298 원문 그대로다.
    multi = dict(issue, evidence=_EVIDENCE_MULTILINE)
    assert description_dedup_key(compose_issue_description(multi)) == issue_dedup_key(multi)
    assert len(issue_dedup_key(multi).split("\n", 1)[1]) > 150, "인용이 잘려 들어갔다"

    # 부재 주장은 변별자(`absent_pattern`)까지 왕복해야 한다 — 한쪽만 붙으면 키가 어긋나
    # 중복이 하나 더 생긴다(방향은 안전하지만 그러면 이 축을 넣은 의미가 없다).
    absent = dict(issue, claim_type="absent", absent_pattern="assertAdminRole")
    assert description_dedup_key(compose_issue_description(absent)) == issue_dedup_key(absent)
    assert issue_dedup_key(absent) != issue_dedup_key(issue)


def test_evidence_key_ignores_line_numbers_and_indentation():
    """같은 줄을 `:545` 와 `:542-548` 로 달리 적고 들여쓰기를 재정렬해 인용하는 것은
    흔하다. 인용 원문이 같으면 같은 코드다."""
    from app.services.code_review_service import evidence_dedup_key
    a = evidence_dedup_key(_FILE_545, _EVIDENCE_545)
    b = evidence_dedup_key("src/app/leads/InquiriesClient.tsx:542-548",
                           "   " + _EVIDENCE_545.replace(" || ", "  ||  ") + "\n")
    assert a == b != ""


def test_evidence_key_refuses_a_quote_too_short_to_discriminate():
    """`}` 하나짜리 인용으로 같은 파일의 서로 다른 지적을 묶으면 안 된다."""
    from app.services.code_review_service import evidence_dedup_key
    assert evidence_dedup_key("src/lib/db.ts", "}") == ""
    assert evidence_dedup_key("", _EVIDENCE_545) == ""


def test_a_body_without_an_evidence_block_has_no_key():
    """사람이 손으로 쓴 티켓·[Browser Test] 티켓·근거 블록 이전(~2026-08-03)의 옛 티켓은
    키가 없다. 그때는 **제목 규칙으로 되돌아갈 뿐** 아무것도 막지 않는다."""
    from app.services.code_review_service import description_dedup_key
    assert description_dedup_key("사람이 손으로 쓴 본문") == ""
    assert description_dedup_key("") == ""


@pytest.mark.asyncio
async def test_register_tickets_skips_a_same_evidence_issue_with_a_different_title():
    """행동 테스트 — 이게 본체다.

    순수 함수만 잠그면 `_register_tickets` 가 그 함수를 **쓰는지**는 아무것도 안 잠긴다
    (이 저장소가 배포 게이트 스냅샷에서 이미 겪은 함정이다: 헬퍼만 테스트해 옛 코드로
    되돌려도 초록이었다).
    """
    from app.services.code_review_service import compose_issue_description
    svc = _svc()
    session = _FakeSession(
        existing_titles=[_T3807],
        existing_descriptions=[compose_issue_description(_issue_545(_S3807))],
    )
    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):  # 제목 축은 못 잡는다(실측 0.40)
        created = await svc._register_tickets(project_id=71, issues=[_issue_545(_S3808)])

    assert created == 0
    assert session.added == []


@pytest.mark.asyncio
async def test_a_later_pass_cannot_refile_what_an_earlier_pass_already_filed():
    """패스 간 공유 집합(`seen_keys`).

    DB 조회는 `REGISTERED/PROCESSING/COMPLETED` 만 보므로, 앞 패스의 티켓이 그 사이
    실패·취소되면 목록에서 **사라진다**. 실측 사고에서 앞 티켓이 COMPLETED 로 넘어간
    시각과 뒤 티켓 등록 시각의 간격은 3초였다 — 상태에 기대는 판정은 이 폭에서 못 믿는다.
    그래서 여기서는 DB 가 **아무것도** 돌려주지 않는 상황을 재현한다.
    """
    svc = _svc()
    seen = set()
    with patch("app.models.async_session_maker", lambda: _FakeSession([])), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        first = await svc._register_tickets(
            project_id=71, issues=[_issue_545(_S3807)], seen_keys=seen)
        second = await svc._register_tickets(
            project_id=71, issues=[_issue_545(_S3808)], seen_keys=seen)

    assert (first, second) == (1, 0)


@pytest.mark.asyncio
async def test_an_issue_without_evidence_still_reaches_the_title_rule():
    """키를 못 만드는 지적이 와도 등록이 막히지 않고 제목 규칙이 그대로 판정해야 한다.

    ⚠️ **이건 실파이프라인에서 오는 모양이 아니다** — 게이트가 인용 없는 지적을 100%
    기각하므로(`_reject_reason` 의 "코드 인용(evidence) 없음") `_register_tickets` 에
    도달하는 지적은 전부 키를 갖는다. 그래도 잠가 두는 이유는 `_register_tickets` 가
    게이트를 거치지 않는 호출부에서도 안전해야 하기 때문이고, 키가 없을 때 **조용히
    막히는** 것이 이 코드에서 가장 나쁜 실패이기 때문이다.

    ⚠️ 그래서 「126건 중 21건만 키 보유」를 이 기능의 적용률로 읽으면 안 된다. 그건
    **비교 대상**(이미 등록된 옛 티켓) 쪽 숫자다.
    """
    svc = _svc()
    session = _FakeSession([])
    calls = []

    async def fake_dup(db, project_id, new_title, existing_titles):
        calls.append(new_title)
        return False

    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(side_effect=fake_dup)):
        created = await svc._register_tickets(
            project_id=71,
            issues=[{"title": "권한 검사 누락", "severity": "critical",
                     "file": "src/lib/auth.ts", "claim_type": "absent",
                     "absent_pattern": "assertRole", "description": "d"}],
        )

    assert created == 1 and len(calls) == 1


@pytest.mark.asyncio
async def test_one_response_reporting_the_same_line_twice_files_one_ticket():
    """한 응답이 같은 결함을 두 번 내는 경우(패스 간이 아니라 **패스 안**).

    동작은 원래 맞았지만 테스트가 없었다 — 그리고 이 자리를 지키는 것은 `run_keys` 다
    (`seen_keys` 를 안 받아도 지역 집합으로 살아 있다). 그래서 `existing_keys` 쪽에도
    같은 키를 넣던 줄은 하는 일이 없었고, 지워도 아무 테스트가 안 깨졌다.
    """
    svc = _svc()
    session = _FakeSession([])
    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        created = await svc._register_tickets(
            project_id=71, issues=[_issue_545(_S3807), _issue_545(_S3808)])

    assert created == 1
    assert [t.title for t in session.added] == [_T3807]


@pytest.mark.asyncio
async def test_the_suppression_log_names_the_ticket_it_matched(caplog):
    """억제만 하고 무엇에 걸렸는지 안 남기면 나중에 되살릴 수 없다. DB 히트는 티켓
    번호를, 같은 범위 앞 패스 히트는 그 사실을 남긴다(원인도 후속 조치도 다르다)."""
    import logging
    from app.services.code_review_service import compose_issue_description
    svc = _svc()
    session = _FakeSession(
        existing_titles=[_T3807],
        existing_descriptions=[compose_issue_description(_issue_545(_S3807))],
        existing_ids=[3807],
    )
    with caplog.at_level(logging.INFO, logger="app.services.code_review_service"), \
         patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        await svc._register_tickets(project_id=71, issues=[_issue_545(_S3808)])

    line = "\n".join(r.getMessage() for r in caplog.records if "DEDUP_EVIDENCE" in r.getMessage())
    assert "티켓 #3807" in line
    assert "src/app/leads/InquiriesClient.tsx" in line


def test_the_absent_discriminator_comes_from_the_verified_line_not_the_prose():
    """`_ABSENT_LINE_RE` 는 `search` 라 **첫 매치**를 쓴다. 지금 그게 맞는 이유는 compose 가
    부재 문장을 분석 절보다 **먼저** 쓰기 때문이다 — 그 순서 의존을 여기서 잠근다. 절 순서를
    바꾸면 리뷰어의 산문이 담은 문장을 변별자로 읽게 되고, 그때 서로 다른 부재 지적이 다시
    한 키로 묶인다(= 이 축을 넣은 이유가 사라진다)."""
    from app.services.code_review_service import compose_issue_description, description_dedup_key
    issue = dict(
        _issue_545(_S3807), claim_type="absent", absent_pattern="assertAdminRole",
        # 산문이 같은 문장을 흉내 낸다 — 검증된 줄이 아니라 이쪽을 읽으면 안 된다.
        description="예전에는 저장소 전체 검색 결과 `assertSameOrigin` 는 어디에도 없습니다 라고 적혀 있었다.",
    )
    assert description_dedup_key(compose_issue_description(issue)).endswith("assertAdminRole")


@pytest.mark.asyncio
async def test_the_oldest_matching_ticket_is_the_one_named(caplog):
    """같은 키를 가진 티켓이 여럿이면 **가장 오래된 것**을 가리켜야 사람이 원래 신고를
    찾아간다. 두 조각이 한 쌍이라 **둘 다** 본다 — `setdefault`(첫 행을 남긴다)와 쿼리의
    `order_by(Ticket.id)`(그 첫 행이 가장 오래된 것이게 한다). 정렬이 빠지면 선택이 DB
    순서에 맡겨지고, `setdefault` 가 `=` 가 되면 가장 최근 것을 가리킨다."""
    import logging
    from app.services.code_review_service import compose_issue_description
    body = compose_issue_description(_issue_545(_S3807))
    svc = _svc()
    session = _FakeSession(
        existing_titles=[_T3807, _T3808],
        existing_descriptions=[body, body],
        existing_ids=[3807, 3808],
    )
    with caplog.at_level(logging.INFO, logger="app.services.code_review_service"), \
         patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        await svc._register_tickets(project_id=71, issues=[_issue_545(_S3808)])

    line = "\n".join(r.getMessage() for r in caplog.records if "DEDUP_EVIDENCE" in r.getMessage())
    assert "티켓 #3807" in line and "#3808" not in line
    # ⚠️ **방향까지 본다.** `"ORDER BY" in stmt` 만 보면 `.desc()` 로 뒤집어도 초록이고
    # (`_FakeSession` 은 정렬을 적용하지 않으므로 위 단언도 안 깨진다), 운영에서는
    # `setdefault` 가 **가장 최근** 티켓을 가리켜 주석과 정반대가 된다.
    tail = str(session.statements[0]).upper().split("ORDER BY", 1)
    assert len(tail) == 2, "정렬이 없으면 '가장 오래된 것'이 DB 순서에 맡겨진다"
    assert "DESC" not in tail[1], "내림차순이면 가장 최근 티켓을 가리킨다"


@pytest.mark.asyncio
async def test_the_suppression_log_separates_the_three_sources(caplog):
    """`티켓 #N`(이미 등록) / `같은 범위 앞 패스` / `같은 응답 내 중복` 은 원인도 후속도
    다르다. 뭉치면 이 키가 무엇을 막고 있는지 사후에 셀 수 없다."""
    import logging
    svc = _svc()
    seen = set()
    with caplog.at_level(logging.INFO, logger="app.services.code_review_service"), \
         patch("app.models.async_session_maker", lambda: _FakeSession([])), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        # 같은 응답 안에서 두 번
        await svc._register_tickets(
            project_id=71, issues=[_issue_545(_S3807), _issue_545(_S3808)], seen_keys=seen)
        # 다음 패스에서 또 한 번
        await svc._register_tickets(
            project_id=71, issues=[_issue_545(_S3808)], seen_keys=seen)

    sources = [r.getMessage() for r in caplog.records if "DEDUP_EVIDENCE" in r.getMessage()]
    assert len(sources) == 2
    assert "같은 응답 내 중복" in sources[0]
    assert "같은 범위 앞 패스" in sources[1]


@pytest.mark.asyncio
async def test_a_later_pass_is_labelled_by_path_even_when_the_db_already_has_the_ticket(caplog):
    """🔴 **운영형 세션의 모양** — 이게 라벨의 진짜 시험대다.

    `_register_tickets` 는 호출마다 DB 를 다시 읽으므로, 앞 패스가 방금 등록한 티켓은
    다음 패스의 조회에 **이미 들어 있다**(실측 사고 #3807 → #3808 이 정확히 그 모양:
    #3807 은 REGISTERED 였고 5분 뒤 조회에 잡혔다). 그래서 라벨을 「어느 자료구조에서
    먼저 찾았나」로 정하면 다중 패스 재신고가 전부 `이전 등록분` 으로 찍히고, 그 문구를
    세어 이 절의 현상 빈도를 보려 하면 **0 에 가깝게 읽힌다**.

    라벨은 경로로 정하고 티켓 번호는 부가로 붙는다 — 빈도와 추적을 함께 남긴다.
    """
    import logging
    from app.services.code_review_service import compose_issue_description
    svc = _svc()
    seen = set()
    empty = _FakeSession([])
    # 2차 호출 시점의 DB 는 1차가 만든 티켓을 이미 보고 있다.
    with_ticket = _FakeSession(
        existing_titles=[_T3807],
        existing_descriptions=[compose_issue_description(_issue_545(_S3807))],
        existing_ids=[3807],
    )
    sessions = iter([empty, with_ticket])
    with caplog.at_level(logging.INFO, logger="app.services.code_review_service"), \
         patch("app.models.async_session_maker", lambda: next(sessions)), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        await svc._register_tickets(project_id=71, issues=[_issue_545(_S3807)], seen_keys=seen)
        await svc._register_tickets(project_id=71, issues=[_issue_545(_S3808)], seen_keys=seen)

    line = "\n".join(r.getMessage() for r in caplog.records if "DEDUP_EVIDENCE" in r.getMessage())
    assert "같은 범위 앞 패스" in line, "DB 히트가 경로 라벨을 덮어쓰면 빈도가 0 으로 읽힌다"
    assert "티켓 #3807" in line, "추적용 번호는 라벨과 함께 남아야 한다"


@pytest.mark.asyncio
async def test_two_passes_reporting_the_same_line_file_one_ticket(tmp_path):
    """2026-08-31 사고의 재생 — 이게 이 PR 의 헤드라인 케이스다.

    1차는 `InquiriesClient.tsx` 를 **diff 로 받지 못했는데도**(절단되어 2차로 밀린 파일)
    저장소를 직접 읽고 지적했고(#3807), 2차는 그 파일을 정식으로 받아 같은 줄을 다시
    지적했다(#3808). 제목이 산문이라 제목 축은 못 잡는다 — 그래서 여기서는 제목 dedup 을
    **끄고**(실측 0.40 을 재현) 근거 축만으로 두 번째가 막히는지 본다.

    `_register_tickets` 를 mock 하지 않는다. 이 저장소는 헬퍼만 잠근 테스트가 옛 코드에도
    초록이었던 전례가 있다(배포 게이트 스냅샷).
    """
    from app.services.claude_service import claude_service as real_cs
    repo = tmp_path / "repo"
    (repo / "src" / "app" / "leads").mkdir(parents=True)
    (repo / "src" / "app" / "leads" / "InquiriesClient.tsx").write_text(
        "<div {}>".format(_EVIDENCE_545), encoding="utf-8")
    (repo / "src" / "other.ts").write_text("export const x = 1;\n", encoding="utf-8")

    def _out(title):
        return "{}\n{}\n{}".format(
            _ISSUE_START, json.dumps([_issue_545(title)]), _ISSUE_END)

    svc = _svc()
    session = _FakeSession([])
    runner = AsyncMock(side_effect=[_out(_S3807), _out(_S3808)])
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo", new=AsyncMock(return_value=(tmp_path, repo))), \
         patch.object(svc, "_extract_diff", new=AsyncMock(side_effect=[
             # 1차: 잘렸고, 안 읽힌 파일은 그 문의 화면이다.
             ("diff --git a/src/other.ts", True, ["src/app/leads/InquiriesClient.tsx"], []),
             # 2차: 밀린 그 파일만.
             ("diff --git a/src/app/leads/InquiriesClient.tsx", False, [], []),
         ])), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()), \
         patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)), \
         patch.object(real_cs, "_run_claude", new=runner):
        created = await svc.review_and_register(
            project_id=71, project_name="p", repo_url="u", repo_branch="main",
            base_commit="11dd3f60", head_commit="60e3274d",
            production_files=["src/other.ts", "src/app/leads/InquiriesClient.tsx"],
        )

    assert runner.await_count == 2, "2패스가 실제로 돌아야 재생이 성립한다"
    assert created == 1
    assert [t.title for t in session.added] == [_T3807]


# ----------------------------- run_scheduled_review (off-peak, current-diff) -----------------------------

_ELIG = (206, "memo-app", "https://repo", "project_206", "baseSHA", "headSHA")


@pytest.mark.asyncio
async def test_scheduled_review_noop_outside_window():
    svc = _svc()
    with patch.object(svc, "_current_kst_hour", return_value=12), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock()) as elig, \
         patch("app.models.async_session_maker",
               lambda: (_ for _ in ()).throw(AssertionError("should not touch DB"))):
        assert await svc.run_scheduled_review() == 0
    elig.assert_not_called()


@pytest.mark.asyncio
async def test_scheduled_review_noop_no_free_slots():
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=3)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock()) as elig:
        assert await svc.run_scheduled_review() == 0
    elig.assert_not_called()  # free==0 → never scans projects


@pytest.mark.asyncio
async def test_scheduled_review_reviews_current_diff():
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=["src/app/page.tsx"])), \
         patch.object(svc, "review_and_register", new=AsyncMock(return_value=1)) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as rec:
        n = await svc.run_scheduled_review()
    assert n == 1
    rev.assert_awaited_once_with(206, "memo-app", "https://repo", "project_206", "baseSHA", "headSHA",
                                 ["src/app/page.tsx"])
    rec.assert_not_called()  # review_and_register records last_reviewed itself


@pytest.mark.asyncio
async def test_one_project_failing_does_not_kill_the_batch(caplog):
    """⚠️ 이 잡의 계약은 `Never raises` 다 — 프로젝트 하나가 터져도 나머지는 돈다.

    `_record_reviewed`(DB 쓰기)가 이 루프에 두 곳에서 그대로 노출돼 있다. 가드가 없으면
    A 의 포인터 기록이 실패했을 때 B·C 가 통째로 스킵되고 요약 로그도 안 남는다.
    """
    svc = _svc()
    a = (206, "a", "u", "b", "base", "head")
    b = (207, "b", "u", "b", "base", "head")

    async def flaky(pid, *a_, **k):
        if pid == 206:
            raise RuntimeError("DB down")
        return 1

    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[a, b])), \
         patch.object(svc, "_changed_production_files",
                      new=AsyncMock(return_value=["src/app/page.tsx"])), \
         patch.object(svc, "review_and_register", new=AsyncMock(side_effect=flaky)) as rev:
        with caplog.at_level(logging.ERROR):
            n = await svc.run_scheduled_review()

    assert n == 1                                   # B 는 돌았다
    assert rev.await_count == 2                     # A 가 터져도 B 를 시도한다
    assert "Project #206 skipped" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_scheduled_review_first_run_base_fallback():
    """No prior last_reviewed → base falls back to head~1 (review just the latest commit)."""
    svc = _svc()
    elig = (206, "p", "u", "b", None, "headSHA")  # last_reviewed is None
    seen = {}

    async def fake_files(pid, repo, branch, base, head):
        seen["base"] = base
        return ["a.ts"]

    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[elig])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(side_effect=fake_files)), \
         patch.object(svc, "review_and_register", new=AsyncMock(return_value=0)):
        await svc.run_scheduled_review()
    assert seen["base"] == "headSHA~1"


@pytest.mark.asyncio
async def test_scheduled_review_skips_non_production_advances_pointer():
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=[])), \
         patch.object(svc, "review_and_register", new=AsyncMock()) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as rec:
        n = await svc.run_scheduled_review()
    assert n == 1
    rev.assert_not_called()               # nothing production changed → no review
    rec.assert_awaited_once_with(206, "headSHA")  # but pointer advances so it's not re-scanned


@pytest.mark.asyncio
async def test_scheduled_review_clone_failure_no_advance():
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=None)), \
         patch.object(svc, "review_and_register", new=AsyncMock()) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as rec:
        n = await svc.run_scheduled_review()
    assert n == 0
    rev.assert_not_called()
    rec.assert_not_called()  # clone/diff failed → retry next run, don't advance pointer


# ─────────────────── 리뷰 범위 규모 게이트 (2026-08-06) ───────────────────
#
# 사고: #70 에 #80 dev 를 머지(1,286커밋)한 뒤 그날 밤 창에서 **1,310커밋 / 운영파일 429개**
# 를 한 번에 리뷰할 상태가 됐다. 자격조건 4종이 전부 충족돼 있었고, 사람이 우연히 발견해
# `last_reviewed_commit` 을 손으로 전진시켜 막았다. 그 수동 절차를 없애는 것이 목표다.
#
# 임계값 근거는 실측이다. ⚠️ **2026-08-06 의 최초 근거(n=589)는 단위가 틀렸다** — "연속한
# 두 파이프라인 커밋 사이"(티켓 1건당 커밋 간격)를 재고 선을 그었는데, 실제 리뷰 범위는
# 직전 리뷰 이후 밤새 쌓인 전부라 약 5배 크다. 2026-08-19 에 리뷰 로그의 **실제 범위**로
# 다시 쟀다(n=23, #70·#90·#91):
#   commits  median=7 p90=33 **정상최대=50**   사고=1,310  (사이가 26배 비어 있다)
#   files    정상최대=82                        사고=429    → 겹치므로 게이트로 쓰지 않는다

from app.services.code_review_service import (  # noqa: E402
    OVERSIZED_COMMIT_COUNT,
    advances_pointer,
    classify_review_scope,
    compose_issue_description,
)


class TestAdvancesPointer:
    """포인터 전진 규칙 — 예전에 9곳에 흩어져 있던 판정을 한 표로 고정한다.

    질문은 하나다: **다시 하면 결과가 달라질 수 있나?** 달라질 수 있으면 두고, 없으면 전진.
    """

    @pytest.mark.parametrize("outcome", ["reviewed", "oversized", "prompt_too_long"])
    def test_deterministic_outcomes_advance(self, outcome):
        """재시도해도 같은 결과다 — 두면 같은 자리를 영원히 반복한다(2026-08-15·16 실측)."""
        assert advances_pointer(outcome, 0) is True

    @pytest.mark.parametrize("outcome", ["clone_failed", "no_answer", "error"])
    def test_retryable_outcomes_hold_the_pointer(self, outcome):
        """일시적 실패다 — 전진시키면 멀쩡한 범위를 조용히 버린다."""
        assert advances_pointer(outcome, 0) is False

    @pytest.mark.parametrize("outcome", ["clone_failed", "no_answer", "error"])
    def test_but_advance_once_tickets_exist(self, outcome):
        """⚠️ 티켓이 이미 등록됐으면 멈추는 쪽이 더 나쁘다.

        다음 실행이 같은 범위를 다시 리뷰해 같은 지적을 또 만든다 — dedup 은 제목 유사도라
        보장이 아니다.
        """
        assert advances_pointer(outcome, 1) is True

    def test_nothing_to_review_never_advances(self):
        """인자 부족·이미 리뷰됨 — 리뷰를 시작하지도 않았으므로 아무것도 기록하지 않는다."""
        assert advances_pointer("nothing", 0) is False
        assert advances_pointer("nothing", 5) is False

    def test_every_outcome_literal_is_classified(self):
        """⚠️ 이 테스트가 없으면 위의 "판정이 한 곳" 이 말뿐이다.

        `_RETRYABLE_OUTCOMES` 는 블랙리스트라, 새 결말을 추가하며 분류를 빠뜨려도
        `advances_pointer` 는 그냥 전진 쪽으로 떨어뜨린다 — 로그도 안 남는 조합이라
        **정확히 이 리팩터가 없애려던 "조용히 잘못된 분기"** 가 다시 생긴다.
        소스의 `return "…"` 리터럴을 훑어 알려진 집합과 대조한다.
        """
        import inspect
        import re as _re
        from app.services.code_review_service import (
            CodeReviewService, _KNOWN_OUTCOMES,
        )

        src = inspect.getsource(CodeReviewService._run_review)
        found = set(_re.findall(r'return "(\w+)"', src))
        assert found, "결말 리터럴을 하나도 못 찾았다 — 이 테스트가 무력화됐다"
        assert found <= _KNOWN_OUTCOMES, (
            "미분류 결말: {} — _KNOWN_OUTCOMES 와 _RETRYABLE_OUTCOMES 중 "
            "맞는 쪽에 이름을 넣을 것".format(sorted(found - _KNOWN_OUTCOMES))
        )

    def test_an_unknown_outcome_advances(self):
        """⚠️ 분류를 빠뜨린 결말은 **전진 쪽**으로 떨어진다.

        방향이 비대칭이라 일부러 이렇게 둔다: 전진 쪽 실수는 범위 하나를 놓치고 끝나지만,
        보류 쪽 실수는 20분마다 같은 실패를 반복하며 그 프로젝트의 리뷰를 통째로 멈춘다
        (2026-08-15·16 에 실제로 일어난 쪽이 후자다).
        """
        assert advances_pointer("something_new", 0) is True


class TestClassifyReviewScope:
    def test_the_measured_accident_is_oversized(self):
        """실측 사고값 — rev-list 기준 1,310커밋 / 운영파일 429개."""
        assert classify_review_scope(1310, 429) == "oversized"

    def test_a_normal_ticket_sized_range_is_normal(self):
        """정상 티켓 1건 = 커밋 1~2개 / 파일 수개(실측 p50 = 1커밋 1파일)."""
        assert classify_review_scope(1, 3) == "normal"

    def test_boundary(self):
        assert classify_review_scope(OVERSIZED_COMMIT_COUNT, 5) == "normal"
        assert classify_review_scope(OVERSIZED_COMMIT_COUNT + 1, 5) == "oversized"

    def test_observed_normal_maximum_stays_normal(self):
        """실측 정상 최대는 **50커밋**이다(2026-08-19 재측정). 그 아래로 내려오면 정상 리뷰를 죽인다."""
        assert classify_review_scope(7, 11) == "normal"
        assert classify_review_scope(50, 82) == "normal"

    def test_the_three_ranges_the_old_threshold_cut_stay_normal(self):
        """임계값 30 이 실제로 잘라낸 세 범위(커밋 수 / **운영** 파일 수, 로그 그대로).

        셋 다 #70 의 이틀치 정상 볼륨이고 사람이 손으로 메워야 했다. 08-17·08-19 에서 지적
        3건이 나왔다(#3418 PDF 렌더 자원 고갈, #3419 로그인 오픈리다이렉트, 그 #3419 수정의
        후속 구멍인 safeRedirect 우회) — 이 세 줄이 그 대가의 회귀 방지선이다.

        ⚠️ 08-17 은 오탐인 동시에 `Prompt is too long` 무한루프의 탈출구이기도 했다(상수
        주석 참조). 임계값을 올리면 그 우연한 탈출구가 사라지므로, **종료 보장은
        `REVIEW_PROMPT_TOO_LONG` 이 이어받는다**(같은 PR). #220 의 파일당 상한은 벽에
        부딪힐 **확률**을 낮출 뿐이고 스케줄 경로에서는 아직 미검증이다 — 역할이 다르다.
        """
        assert classify_review_scope(33, 55) == "normal"   # 2026-08-13 0b907893..43611004
        assert classify_review_scope(50, 82) == "normal"   # 2026-08-17 23c3eed9..4fdc714b
        assert classify_review_scope(42, 43) == "normal"   # 2026-08-19 54792ea8..cfdce639

    def test_file_count_alone_never_triggers_the_gate(self):
        """파일 수는 게이트가 아니다 — 실측 정상 범위가 31파일까지 올라간다(#54, 5커밋).

        사고를 잡을 만큼 낮추면 정상 리뷰 1.7%(20 초과) ~ 20%(3 초과)가 함께 죽는다.
        대규모 리팩터링 한 건으로도 파일 수는 커지므로 규모의 신호가 아니다.
        """
        assert classify_review_scope(5, 31) == "normal"
        assert classify_review_scope(1, 429) == "normal"


@pytest.mark.asyncio
async def test_oversized_scope_skips_the_review_and_advances_the_pointer(tmp_path):
    """opus 를 부르지 않고, 포인터는 전진시키고, 경고를 남긴다."""
    svc = _svc()
    from app.services.claude_service import claude_service as real_cs
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=1310)), \
         patch.object(svc, "_extract_diff", new=AsyncMock()) as extract, \
         patch.object(svc, "_register_tickets", new=AsyncMock()) as register, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record, \
         patch.object(real_cs, "_run_claude", new=AsyncMock()) as run_claude:
        created = await svc.review_and_register(
            project_id=70, project_name="minnanocare-jp", repo_url="u", repo_branch="main",
            base_commit="a" * 40, head_commit="b" * 40,
            production_files=["src/app/x.ts"] * 429,
        )

    assert created == 0
    run_claude.assert_not_called()          # opus 비용·rate limit 절약
    extract.assert_not_called()             # diff 도 뽑지 않는다
    register.assert_not_called()
    record.assert_awaited_once()            # 포인터 전진 — 안 하면 매일 밤 반복한다
    assert record.await_args[0][1] == "b" * 40


@pytest.mark.asyncio
async def test_prompt_too_long_advances_the_pointer_so_the_loop_terminates(tmp_path, caplog):
    """`Prompt is too long` 은 **재시도가 정의상 성공할 수 없는** 유일한 실패다.

    같은 base 에 head 만 새로 붙어 범위는 더 커지므로, 포인터를 안 옮기면 20분 주기가 같은
    실패를 반복한다 — 실측 2026-08-15·16 #70 이틀간 18회. 그 루프를 실제로 끊은 것은
    이틀 뒤의 `SCOPE_OVERSIZED` 였고, 임계값을 150 으로 올리면 그 우연한 탈출구가 사라진다.
    그래서 종료를 여기서 보장한다. ⚠️ 진짜 손해는 opus 낭비(1회 12초)가 아니라 **포인터가
    막혀 그 프로젝트의 이후 커밋이 전부 미리뷰로 쌓이는 것**이다.
    """
    from app.services.claude_service import ClaudePromptTooLongError

    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=12)), \
         patch.object(svc, "_review_pass",
                      new=AsyncMock(side_effect=ClaudePromptTooLongError("Prompt is too long"))), \
         patch.object(svc, "_register_tickets", new=AsyncMock()) as register, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        with caplog.at_level(logging.WARNING):
            created = await svc.review_and_register(
                project_id=70, project_name="minnanocare-jp", repo_url="u",
                repo_branch="main", base_commit="a" * 40, head_commit="b" * 40,
                production_files=["src/app/x.ts"],
            )

    assert created == 0
    register.assert_not_called()
    record.assert_awaited_once()                      # ← 이게 종료 보장이다
    assert record.await_args[0][1] == "b" * 40
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "REVIEW_PROMPT_TOO_LONG" in msg            # grep 가능한 고정 접두어
    assert "aaaaaaaa..bbbbbbbb" in msg                # 어느 범위를 버렸는지 남는다


@pytest.mark.asyncio
async def test_tickets_created_before_the_prompt_wall_are_still_reported(tmp_path, caplog):
    """1차가 만든 티켓은 2차가 죽어도 **DB 에 남는다** — 반환값과 로그가 그걸 말해야 한다.

    `_review_pass` 는 패스 안에서 티켓을 등록한다. 예외 경로가 0 을 돌려주고 생성 로그도
    건너뛰면, DB 에는 `[CODE REVIEW]` 티켓이 있는데 로그에는 출처가 없어 운영자가 어느
    리뷰가 만든 것인지 찾지 못한다.
    """
    from app.services.claude_service import ClaudePromptTooLongError
    from app.services.code_review_service import _ReviewPassResult

    svc = _svc()
    passes = [
        _ReviewPassResult(created=2, rejected=1, overflow=["src/app/big.ts"],
                          unreadable=[], truncated=True, empty=False),
        ClaudePromptTooLongError("Prompt is too long"),
    ]

    async def fake_pass(*a, **kw):
        nxt = passes.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=12)), \
         patch.object(svc, "_review_pass", new=AsyncMock(side_effect=fake_pass)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        with caplog.at_level(logging.INFO):
            created = await svc.review_and_register(
                project_id=70, project_name="minnanocare-jp", repo_url="u",
                repo_branch="main", base_commit="a" * 40, head_commit="b" * 40,
                production_files=["src/app/big.ts", "src/app/x.ts"],
            )

    assert created == 2                       # 0 이면 만든 티켓이 없던 일이 된다
    record.assert_awaited_once()              # 종료 보장은 그대로
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "REVIEW_PROMPT_TOO_LONG" in msg
    assert "2 critical issue ticket(s) created" in msg
    assert "1 rejected by gate" in msg


@pytest.mark.asyncio
async def test_other_failures_still_do_not_advance_the_pointer(tmp_path):
    """⚠️ 전진은 `Prompt is too long` **한정**이다.

    일시적 실패(네트워크·타임아웃)까지 전진시키면 정상 범위를 조용히 버린다 — 기존 계약
    (전진 금지 + 다음 실행 재시도)이 그대로 유지되는지 고정한다.
    """
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=12)), \
         patch.object(svc, "_review_pass", new=AsyncMock(side_effect=RuntimeError("boom"))), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=70, project_name="minnanocare-jp", repo_url="u",
            repo_branch="main", base_commit="a" * 40, head_commit="b" * 40,
            production_files=["src/app/x.ts"],
        )

    assert created == 0
    record.assert_not_called()


@pytest.mark.asyncio
async def test_oversized_scope_logs_a_greppable_warning(tmp_path, caplog):
    """조용히 건너뛰면 '리뷰했다'로 읽힌다 — 건너뛴 규모가 로그에 남아야 한다."""
    svc = _svc()
    from app.services.claude_service import claude_service as real_cs
    with caplog.at_level("WARNING"), \
         patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=1310)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()), \
         patch.object(real_cs, "_run_claude", new=AsyncMock()):
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a" * 40, head_commit="b" * 40, production_files=["x.ts"] * 429,
        )

    msg = caplog.text
    assert "SCOPE_OVERSIZED" in msg          # grep 가능한 고정 접두어
    assert "commits=1310" in msg
    assert "files=429" in msg
    assert "will NOT be code-reviewed" in msg


@pytest.mark.asyncio
async def test_normal_scope_still_reviews(tmp_path):
    """회귀 — 정상 규모는 종전대로 리뷰한다. 이게 죽으면 기능이 통째로 꺼진 것이다."""
    svc = _svc()
    from app.services.claude_service import claude_service as real_cs
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=2)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("diff --git ...", False, [], []))), \
         patch.object(svc, "_register_tickets", new=AsyncMock(return_value=0)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()), \
         patch.object(real_cs, "_run_claude", new=AsyncMock(return_value="")) as run_claude:
        await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )

    run_claude.assert_awaited_once()


@pytest.mark.asyncio
async def test_uncountable_scope_does_not_skip_the_review(tmp_path):
    """규모를 못 재면 리뷰를 진행한다 — 건너뛰면 포인터가 전진해 정상 범위를 조용히 버린다."""
    svc = _svc()
    from app.services.claude_service import claude_service as real_cs
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=None)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("diff --git ...", False, [], []))), \
         patch.object(svc, "_register_tickets", new=AsyncMock(return_value=0)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()), \
         patch.object(real_cs, "_run_claude", new=AsyncMock(return_value="")) as run_claude:
        await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )

    run_claude.assert_awaited_once()


# ─────────────────── 절단을 드러낸다 ───────────────────

def test_truncated_diff_is_declared_in_the_prompt():
    svc = _svc()
    prompt = svc._build_prompt("p", ["a.ts", "b.ts"], "diff --git ...", truncated=True)
    assert "전체가 아니라 앞부분만" in prompt
    assert "변경 없음" in prompt


def test_untruncated_prompt_says_nothing_about_truncation():
    svc = _svc()
    prompt = svc._build_prompt("p", ["a.ts"], "diff --git ...")
    assert "앞부분만" not in prompt


def test_truncated_diff_is_declared_in_the_ticket_body():
    """사람이 티켓을 보고 '그 범위 전체를 봤다'로 읽으면 안 된다."""
    issue = {"title": "t", "severity": "critical", "file": "a.ts",
             "evidence": "x", "description": "d"}
    body = compose_issue_description(issue, diff_truncated=True)
    assert "잘린 diff" in body
    assert "여기 없는 문제가 없다는 뜻이 아닙니다" in body


def test_untruncated_ticket_body_is_unchanged():
    """기본값은 종전과 바이트 동일이어야 한다."""
    issue = {"title": "t", "severity": "critical", "file": "a.ts",
             "evidence": "x", "description": "d"}
    assert compose_issue_description(issue) == compose_issue_description(
        issue, diff_truncated=False)
    assert "잘린 diff" not in compose_issue_description(issue)


# ─────────────────── diff 상한과 크기 관측 ───────────────────

def _fake_git_diff(text: str):
    """`_extract_diff` 안의 `git diff` 를 이 출력으로 대체하는 컨텍스트 매니저."""
    proc = MagicMock()
    proc.returncode = 0
    proc.communicate = AsyncMock(return_value=(text.encode(), b""))
    return patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc))


def _diff_of(*files):
    """`(경로, 본문바이트수)` 들로 `git diff` 모양의 출력을 만든다 — 경로 정렬 순서 그대로."""
    out = []
    for path, size in files:
        out.append("diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n".format(p=path))
        out.append("+" + "x" * size + "\n")
    return "".join(out)


# 보유 로그(2026-08-02~08-11)에서 실제로 잘린 3건. 상한은 이 최대치를 덮어야 한다.
MEASURED_TRUNCATIONS = (132979, 87761, 157903)

# 2026-08-14 #70 `43611004..23c3eed9` — 200,000 으로 올린 첫날 밤에 넘긴 실측치.
MEASURED_TRUNCATION_AFTER_RAISE = 260586


def test_cap_covers_every_measured_truncation():
    """상한은 추측이 아니라 실측에서 온다 — 관측된 최대 범위가 통째로 들어가야 한다."""
    assert crs._MAX_DIFF_CHARS >= max(MEASURED_TRUNCATIONS)


@pytest.mark.asyncio
async def test_range_that_used_to_be_truncated_now_fits(tmp_path, caplog):
    """옛 상한(60,000)에 걸리던 실측 범위가 이제 절단 없이 리뷰어에게 간다."""
    text = "x" * max(MEASURED_TRUNCATIONS)
    with _fake_git_diff(text):
        out, truncated, overflow, unreadable = await _svc()._extract_diff(tmp_path, 70, "a", "b", ["x.ts"])
    assert truncated is False
    assert len(out) == len(text)


@pytest.mark.asyncio
async def test_diff_size_is_logged_even_when_not_truncated(tmp_path, caplog):
    """절단된 것만 보이면 분포를 모른 채 다음 상한을 고르게 된다 — 매 리뷰마다 남긴다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    with _fake_git_diff("y" * 1234):
        await _svc()._extract_diff(tmp_path, 70, "aaaaaaaa1", "bbbbbbbb2", ["x.ts"])
    line = [r.getMessage() for r in caplog.records if "DIFF_SIZE" in r.getMessage()]
    assert len(line) == 1
    assert "1234 chars" in line[0] and "project=#70" in line[0]


@pytest.mark.asyncio
async def test_no_answer_from_the_reviewer_does_not_advance_the_pointer(tmp_path, caplog):
    """**답을 못 받은 것과 "지적 없음"은 다르다.**

    `_run_claude` 는 워치독 타임아웃·idle·예외를 전부 "" 로 돌려주고 `_parse_issues("")`
    는 `[]` 를 낸다 — 깨끗한 리뷰와 바이트 단위로 구분되지 않는다. 그대로 흘리면 포인터가
    전진해 그 범위는 영영 리뷰되지 않는다(절단 유실을 타임아웃 유실로 바꾸는 셈이고,
    후자는 경고조차 없었다). 입력 실패(클론·diff)에는 이미 같은 계약이 있다.
    """
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("diff --git a b", False, [], []))), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value="")), \
         patch.object(svc, "_register_tickets", new=AsyncMock(return_value=0)) as reg, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=91, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    record.assert_not_awaited()   # ← 이게 핵심. 포인터가 전진하면 그 범위는 다시 안 온다
    reg.assert_not_awaited()
    assert any("REVIEW_NO_ANSWER" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_real_empty_issue_list_still_advances_the_pointer(tmp_path):
    """반대쪽 계약 — 리뷰어가 실제로 답했고 지적이 없으면 전진해야 한다.
    이걸 같이 박아두지 않으면 위 수정이 '커밋당 1회' 를 조용히 깨뜨릴 수 있다."""
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("diff --git a b", False, [], []))), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=91, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert created == 0
    record.assert_awaited_once()


def test_the_file_list_says_when_it_is_truncated():
    """리뷰어에게 보이는 목록도 50개에서 잘린다 — 이 PR 이 없애려는 바로 그 조용한 절단."""
    svc = _svc()
    prompt = svc._build_prompt("p", ["f{}.ts".format(i) for i in range(51)], "diff")
    assert "외 1개" in prompt
    assert "f49.ts" in prompt and "f50.ts" not in prompt


def test_a_short_file_list_says_nothing_about_truncation():
    # ⚠️ `"외 " not in prompt` 로 쓰면 안 된다 — 경계 없는 부분문자열이라 프롬프트 본문의
    # `예외 ` 같은 단어에도 걸린다. 절단 안내 문구 자체를 지목한다.
    svc = _svc()
    prompt = svc._build_prompt("p", ["a.ts", "b.ts"], "diff")
    assert "이 목록은 50개까지만 표시됩니다" not in prompt


@pytest.mark.asyncio
async def test_diff_size_carries_the_commit_count_too(tmp_path, caplog):
    """커밋 수도 `SCOPE_OVERSIZED` 로그에만 있어서 게이트에 걸릴 때만 보였다 — 같은 사각지대."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    with _fake_git_diff("y" * 10):
        await _svc()._extract_diff(tmp_path, 70, "a", "b", ["x.ts"], commit_count=12)
    line = [r.getMessage() for r in caplog.records if "DIFF_SIZE" in r.getMessage()][0]
    assert "12 commit(s)" in line


@pytest.mark.asyncio
async def test_over_cap_still_truncates_and_names_what_was_not_seen(tmp_path, caplog):
    """상한을 올려도 절단 자체는 남는다. 계약이 바뀐 지점 — 예전에는 '나머지는 영영 리뷰
    안 된다'였는데, 이제 넘친 몫은 2차로 다시 리뷰된다. 대신 **무엇이 안 보였는지**를
    이름으로 남겨야 한다(그게 2차의 입력이고, 사람이 손으로 재구성하던 것이다).

    ⚠️ 시나리오가 한 번 바뀌었다. 예전에는 `a.ts` 하나를 전역 상한만큼 키워 `z_cut.ts` 를
    밀어냈는데, **파일당 상한(`_MAX_FILE_DIFF_CHARS`)이 생긴 뒤로 그 모양은 더 이상
    절단되지 않는다** — 큰 파일이 40,000 으로 잘리고 나머지가 전부 들어간다(그게 이
    상한의 목적이다). 전역 절단이 여전히 일어나는 것은 **파일당 상한 아래의 파일이 여럿
    모여 총합이 넘을 때**이므로, 이제 그 모양으로 재현한다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    each = crs._MAX_FILE_DIFF_CHARS - 1000
    big = _diff_of(*([("f{:02d}.ts".format(i), each)
                      for i in range(crs._MAX_DIFF_CHARS // each + 1)] + [("z_cut.ts", 500)]))
    names = [p for p, _ in [("f{:02d}.ts".format(i), each)
                            for i in range(crs._MAX_DIFF_CHARS // each + 1)]] + ["z_cut.ts"]
    with _fake_git_diff(big):
        out, truncated, overflow, unreadable = await _svc()._extract_diff(
            tmp_path, 91, "a", "b", names)
    assert truncated is True
    assert out.endswith("... (diff truncated)")
    assert "z_cut.ts" in overflow
    warn = [r.getMessage() for r in caplog.records if "DIFF_TRUNCATED" in r.getMessage()]
    assert len(warn) == 1
    assert "z_cut.ts" in warn[0]


@pytest.mark.asyncio
async def test_truncation_without_a_parseable_file_list_is_still_loud(tmp_path, caplog):
    """⚠️ 절단됐는데 **무엇이 잘렸는지 못 구한** 경우. 2차를 돌릴 수 없으니 조용해지기
    쉬운데, 조용해지면 이 PR 이전 상태(유실이 안 보임)로 정확히 되돌아간다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    # `diff --git` 헤더가 없는 출력 → 파일 이름을 가를 수 없다.
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("zzz", True, [], []))) as ex, \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value="{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END))), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=91, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert ex.await_count == 1                    # 2차를 돌릴 입력이 없다
    record.assert_awaited_once()                  # 포인터는 전진한다(반복 방지)
    assert any("OVERFLOW_UNKNOWN" in r.getMessage() for r in caplog.records)


# ─────────────────── 절단분 2차 리뷰 (overflow pass) ───────────────────
#
# 2026-08-14 #70: 200,000 상한을 260,586자가 넘겼고, `git diff` 는 **경로 알파벳순**이라
# 하필 `src/lib/auth/validation.ts`·`signup`·`reset-password`·`PasswordChangeModal`·
# `db.ts` 가 잘렸다. 비밀번호 정책을 바꾼 diff 를 보안 리뷰가 한 줄도 안 읽고 prod 로
# 나갔다. **무엇이 잘리는지가 위험도와 무관하다**는 것이 이 절의 존재 이유다.

def test_a_file_starting_past_the_cap_is_reported_as_unseen():
    text = _diff_of(("a.ts", 100), ("z.ts", 100))
    assert crs.files_beyond_cap(text, 150) == ["z.ts"]


def test_the_file_straddling_the_cap_counts_as_unseen():
    """⚠️ 경계에 걸친 파일을 빼면 그 파일의 잘린 뒷부분이 어느 패스에서도 안 읽힌다."""
    text = _diff_of(("a.ts", 1000), ("z.ts", 10))
    cap = text.index("diff --git a/z.ts") - 50     # a.ts 한복판
    assert crs.files_beyond_cap(text, cap) == ["a.ts", "z.ts"]


def test_files_fully_inside_the_cap_are_not_reported():
    text = _diff_of(("a.ts", 10), ("b.ts", 10))
    assert crs.files_beyond_cap(text, len(text)) == []


def test_unparseable_diff_yields_no_file_list_rather_than_a_guess():
    """이름을 확실히 가를 수 없으면 **추측하지 않는다** — 2차 `git diff` 가 엉뚱한 경로를
    받는 것보다 목록 없음이 낫다(그 경우는 호출부가 OVERFLOW_UNKNOWN 으로 운다)."""
    assert crs.files_beyond_cap("zzz no headers here", 1) == []
    assert crs.files_beyond_cap("", 1) == []


def test_measured_incident_would_now_be_caught():
    """실측 재현 — 상한 뒤로 밀린 인증 파일이 '안 읽힘'으로 잡혀야 한다."""
    text = _diff_of(
        ("src/app/page.tsx", crs._MAX_DIFF_CHARS),
        ("src/lib/auth/validation.ts", 500),
        ("src/lib/db.ts", 500),
    )
    cut = crs.files_beyond_cap(text, crs._MAX_DIFF_CHARS)
    assert "src/lib/auth/validation.ts" in cut and "src/lib/db.ts" in cut


@pytest.mark.asyncio
async def test_truncated_first_pass_reviews_the_overflow_in_a_second_pass(tmp_path, caplog):
    """생사 지표 — 잘린 파일들만 모아 2차를 돈다. 이게 없으면 이 PR 은 로그만 늘린 것이다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    extract = AsyncMock(side_effect=[
        ("diff --git a b", True, ["src/lib/auth/validation.ts", "src/lib/db.ts"], []),
        ("diff --git c d", False, [], []),
    ])
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff", new=extract), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)) as run, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts", "y.ts"],
        )
    assert extract.await_count == 2
    # 2차의 입력은 **1차에서 안 읽힌 파일들뿐**이어야 한다(전체 재리뷰가 아니다).
    assert extract.await_args_list[1].args[4] == [
        "src/lib/auth/validation.ts", "src/lib/db.ts"]
    assert run.await_count == 2
    record.assert_awaited_once()
    assert any("OVERFLOW_PASS" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_untruncated_review_does_not_pay_for_a_second_pass(tmp_path):
    """비용 계약 — 절단이 없으면 opus 호출은 1회 그대로다."""
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("diff --git a b", False, [], []))) as ex, \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)) as run, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()):
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    assert ex.await_count == 1 and run.await_count == 1


@pytest.mark.asyncio
async def test_review_stops_at_the_pass_limit_and_says_what_is_left(tmp_path, caplog):
    """상한에서 멈추고 잔여를 이름으로 남긴다 — 이 계약은 `_MAX_REVIEW_PASSES` 값과 무관하다.

    ⚠️ 기대 횟수를 숫자로 박지 않는다. 박아두면 상수를 올릴 때 **이 테스트만 고치면 초록이
    되어**, 정작 확인해야 할 「경계에서 잔여를 남기는가」가 잠기지 않는다(2 → 4 로 올린
    PR 에서 실제로 이 테스트와 아래 테스트 둘 다 숫자 때문에 깨졌다).
    """
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    extract = AsyncMock(side_effect=[
        ("d{}".format(i), True, ["c.ts"], [])
        for i in range(1, crs._MAX_REVIEW_PASSES + 1)
    ] + [("dX", False, [], [])])          # 여기까지 오면 상한이 안 먹은 것
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff", new=extract), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["a.ts", "b.ts", "c.ts"],
        )
    assert extract.await_count == crs._MAX_REVIEW_PASSES
    record.assert_awaited_once()
    left = [r.getMessage() for r in caplog.records if "OVERFLOW_UNREVIEWED" in r.getMessage()]
    assert len(left) == 1 and "c.ts" in left[0]


@pytest.mark.asyncio
async def test_a_failed_second_pass_keeps_the_first_pass_tickets_and_advances(tmp_path, caplog):
    """⚠️ 비대칭이 의도된 자리다. 1차 실패는 전진을 막지만(기존 계약) **2차 실패는 막지
    않는다** — 1차 티켓이 이미 등록됐으므로 멈추면 다음 밤에 1차가 통째로 다시 돌아 같은
    지적을 다시 만든다(dedup 은 제목 유사도라 보장이 아니다). 대신 유실을 이름으로 남긴다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    issues = [{"severity": "critical", "title": "t", "file": "x.ts",
               "evidence": "e", "description": "d", "claim_type": "present"}]
    first = "{}\n{}\n{}".format(_ISSUE_START, json.dumps(issues), _ISSUE_END)
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(side_effect=[("d1", True, ["z.ts"], []), (None, False, [], [])])), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=first)), \
         patch.object(crs, "gate_issues", new=lambda repo, iss: (iss, [])), \
         patch.object(svc, "_register_tickets", new=AsyncMock(return_value=1)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts", "z.ts"],
        )
    assert created == 1
    record.assert_awaited_once()
    left = [r.getMessage() for r in caplog.records if "OVERFLOW_UNREVIEWED" in r.getMessage()]
    assert len(left) == 1 and "z.ts" in left[0]


@pytest.mark.asyncio
async def test_a_failed_first_pass_still_blocks_the_pointer(tmp_path):
    """기존 계약이 2패스 구조에서도 유지되는지 — 1차에서 답이 없으면 전진 금지·2차 없음."""
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("d1", True, ["z.ts"], []))) as ex, \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value="")), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts", "z.ts"],
        )
    assert created == 0
    assert ex.await_count == 1
    record.assert_not_awaited()


# ────────── 2차가 실제로 진행을 만드는가 (리뷰 P1) ──────────
#
# 실측(minnanocare-jp `94a25b4d`, Ticket #1542 PWA) — 운영파일 9개 중 `package-lock.json`
# 이 혼자 401,263자다. 그 파일을 2차에 데려가면 2차 입력이 1차의 **99.9%** 가 되어 같은
# 자리에서 잘리고, 같은 8개가 또 안 읽힌다. opus 2회에 새로 읽은 줄 0, 그 티켓의 실제
# 기능 코드(`PwaInstallBanner.tsx`·`layout.tsx`)는 두 패스 어디에서도 안 읽힌다.

def test_a_file_that_alone_exceeds_the_cap_is_flagged_unreadable():
    text = _diff_of(("lock.json", 500), ("src/a.ts", 10))
    assert crs.files_exceeding_cap_alone(text, 200) == ["lock.json"]


def test_files_that_only_overflow_together_are_not_unreadable():
    """⚠️ 함께라서 넘친 것과 혼자 넘는 것은 다르다 — 전자는 2차로 읽을 수 있다."""
    text = _diff_of(("a.ts", 150), ("b.ts", 150))
    assert crs.files_beyond_cap(text, 200) == ["b.ts"]
    assert crs.files_exceeding_cap_alone(text, 200) == []


def test_the_measured_lockfile_shape_makes_no_progress_without_the_guard():
    """가드가 없으면 2차 입력이 1차와 사실상 같아진다는 것을 수치로 박아둔다.

    ⚠️ `set(overflow) == set(입력)` 집합 동일성 가드로는 **못 잡는다** — 작은 파일 하나가
    1차에 소비돼 집합이 달라지기 때문이다. 재야 하는 것은 동일성이 아니라 진행 여부다.
    """
    cap = crs._MAX_DIFF_CHARS
    text = _diff_of(("next.config.ts", 400), ("package-lock.json", cap + 1000),
                    ("src/components/PwaInstallBanner.tsx", 3500))
    first = crs.files_beyond_cap(text, cap)
    assert set(first) != set(["next.config.ts", "package-lock.json",
                              "src/components/PwaInstallBanner.tsx"])   # ← 집합 가드 무력
    unreadable = crs.files_exceeding_cap_alone(text, cap)
    assert unreadable == ["package-lock.json"]
    # 가드를 적용하면 남는 입력이 상한 안에 들어온다 = 진행이 생긴다.
    assert [f for f in first if f not in unreadable] == [
        "src/components/PwaInstallBanner.tsx"]


@pytest.mark.asyncio
async def test_a_lone_oversized_file_is_dropped_from_the_second_pass(tmp_path, caplog):
    """생사 지표 — 혼자 상한을 넘는 파일을 2차에서 빼고, 못 읽었다고 보고한다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    extract = AsyncMock(side_effect=[
        ("d1", True, ["package-lock.json", "src/app/layout.tsx"], ["package-lock.json"]),
        ("d2", False, [], []),
    ])
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff", new=extract), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b",
            production_files=["next.config.ts", "package-lock.json", "src/app/layout.tsx"],
        )
    # 2차 입력에서 락파일이 빠지고 읽을 수 있는 파일만 남는다
    assert extract.await_args_list[1].args[4] == ["src/app/layout.tsx"]
    record.assert_awaited_once()
    left = [r.getMessage() for r in caplog.records if "OVERFLOW_UNREVIEWED" in r.getMessage()]
    assert len(left) == 1 and "package-lock.json" in left[0]


@pytest.mark.asyncio
async def test_when_only_the_oversized_file_overflows_no_second_pass_is_paid(tmp_path, caplog):
    """뺐더니 2차에 넘길 게 없으면 opus 를 한 번 더 태우지 않는다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("d1", True, ["lock.json"], ["lock.json"]))) as ex, \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)) as run, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["a.ts", "lock.json"],
        )
    assert ex.await_count == 1 and run.await_count == 1
    record.assert_awaited_once()
    assert any("OVERFLOW_UNREVIEWED" in r.getMessage() for r in caplog.records)


# ────────── 조용해지는 구멍 (리뷰 P2-a / P2-b / P3) ──────────

@pytest.mark.asyncio
async def test_an_empty_second_pass_diff_is_reported_not_swallowed(tmp_path, caplog):
    """2차 파일 목록은 git 이 준 게 아니라 우리가 파싱한 것이라, pathspec 이 안 맞으면
    diff 가 빈다. 그대로 넘어가면 **넘친 파일이 읽힌 것으로 기록된다.**"""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    extract = AsyncMock(side_effect=[
        ("d1", True, ["z.ts"], []),
        ("   ", False, [], []),        # 2차가 빈 diff
    ])
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff", new=extract), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["a.ts", "z.ts"],
        )
    record.assert_awaited_once()      # 결정적 실패라 재시도는 의미가 없다 → 전진
    left = [r.getMessage() for r in caplog.records if "OVERFLOW_UNREVIEWED" in r.getMessage()]
    assert len(left) == 1 and "z.ts" in left[0]


@pytest.mark.asyncio
async def test_an_empty_first_pass_diff_still_records_without_crying(tmp_path, caplog):
    """반대쪽 — 1차가 빈 diff 인 것은 정상(변경 없음)이라 경고가 붙으면 안 된다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("   ", False, [], []))), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["a.ts"],
        )
    record.assert_awaited_once()
    assert not any("OVERFLOW_UNREVIEWED" in r.getMessage() for r in caplog.records)


def test_partially_parsed_headers_yield_no_list_at_all():
    """일부만 읽히면 못 읽은 파일이 어느 로그에도 안 남는다 — 전부 아니면 포기한다."""
    good = _diff_of(("src/a.ts", 10), ("src/lib/auth/v.ts", 10))
    # 비ASCII 경로는 git 이 인용해서 내보내므로 이 정규식으로 못 읽는다.
    bad = good + 'diff --git "a/\\355\\225\\234.ts" "b/\\355\\225\\234.ts"\n--- a\n+++ b\n+x\n'
    assert bad.count("diff --git ") == 3
    assert crs.files_beyond_cap(bad, 1) == []
    assert crs.files_exceeding_cap_alone(bad, 1) == []
    # 온전히 읽히는 경우와 대조 — 포기가 무조건적인 게 아님을 같이 박는다
    assert crs.files_beyond_cap(good, 1) == ["src/a.ts", "src/lib/auth/v.ts"]


@pytest.mark.asyncio
async def test_a_failed_second_pass_with_zero_findings_does_not_advance(tmp_path, caplog):
    """⚠️ 리뷰 P3 — 「1차 티켓이 이미 등록됐으므로」가 근거인데, 코드리뷰는 **0건이 정상값**
    이다. 0건이면 멈춰서 잃을 게 없고, 전진하면 범위 전체가 「리뷰됨」으로 기록되고 영영
    안 돌아온다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(side_effect=[("d1", True, ["z.ts"], []),
                                                 (None, False, [], [])])), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        created = await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["a.ts", "z.ts"],
        )
    assert created == 0
    record.assert_not_awaited()       # ← 이게 핵심
    assert any("OVERFLOW_RETRY" in r.getMessage() for r in caplog.records)


def test_two_passes_cover_the_shape_that_caused_this_pr():
    """`MEASURED_TRUNCATION_AFTER_RAISE` 모양(260,586자)이 2패스로 전부 덮이는가 —
    이 PR 의 실제 주장이다. 큰 파일 하나 + 뒤쪽 인증 파일들 구성."""
    cap = crs._MAX_DIFF_CHARS
    tail = MEASURED_TRUNCATION_AFTER_RAISE - cap          # 60,586자가 뒤로 밀렸다
    text = _diff_of(("src/app/page.tsx", cap - 200),
                    ("src/lib/auth/validation.ts", tail // 2),
                    ("src/lib/db.ts", tail // 2))
    assert len(text) > MEASURED_TRUNCATION_AFTER_RAISE - 5000
    first = crs.files_beyond_cap(text, cap)
    assert crs.files_exceeding_cap_alone(text, cap) == []   # 혼자 넘는 파일 없음
    # 2차 입력만 다시 diff 하면(= 그 파일들만) 상한 안에 들어온다 ⇒ 2패스로 완주
    second = _diff_of(*[(f, tail // 2) for f in first if f != "src/app/page.tsx"])
    assert len(second) <= cap
    assert crs.files_beyond_cap(second, cap) == []


@pytest.mark.asyncio
async def test_unreadable_files_survive_a_later_exit_path(tmp_path, caplog):
    """⚠️ 회귀 방지 — 1차에서 "어느 패스로도 못 읽는다"고 판정한 파일이
    나중 종료 지점의 보고에서 사라지면 안 된다. 이 PR 이 세운 「유실을 이름으로
    남긴다」가 가장 필요한 자리에서 무너진다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    # 1차에서 `package-lock.json` 이 "어느 패스로도 못 읽음"으로 걸러지고, 나머지는 마지막
    # 패스까지 계속 넘친다 → 두 종류의 잔여가 **함께** 최종 보고에 들어가야 한다.
    # ⚠️ 패스 수를 숫자로 박지 않는다(위 테스트의 같은 이유).
    extract = AsyncMock(side_effect=[
        ("d1", True, ["package-lock.json", "a.ts", "b.ts"], ["package-lock.json"]),
    ] + [
        ("d{}".format(i), True, ["b.ts"], [])
        for i in range(2, crs._MAX_REVIEW_PASSES + 1)
    ])
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff", new=extract), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()):
        await svc.review_and_register(
            project_id=70, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b",
            production_files=["package-lock.json", "a.ts", "b.ts", "c.ts"],
        )
    left = [r.getMessage() for r in caplog.records if "OVERFLOW_UNREVIEWED" in r.getMessage()]
    assert len(left) == 1
    assert "package-lock.json" in left[0]     # 1차 blocked — 덮여 사라지던 것
    assert "b.ts" in left[0]                  # 2차 잔여
    assert "2개 파일" in left[0]


def test_a_diff_body_that_quotes_a_diff_header_is_not_mistaken_for_partial_parsing():
    """⚠️ 기대 개수를 줄머리에 고정하지 않으면 **본문**의 `diff --git ` 까지 세어, 멀쩡한
    diff 가 "부분 파싱"으로 오판된다 → 목록 통째 포기 → 2차 미실행 + 포인터 전진.
    이 함수가 막으려던 유실을 이 함수가 만드는 셈이다. 문서 파일 하나로 충분히 생긴다."""
    text = _diff_of(("docs/how-to-read-a-diff.md", 10), ("src/lib/auth/validation.ts", 10))
    # 문서 파일 본문이 diff 출력을 인용한다(추가된 줄이므로 줄머리는 `+`).
    text = text.replace("+" + "x" * 10, "+diff --git a/example.ts b/example.ts", 1)
    assert text.count("diff --git ") == 3          # 본문 인용 1건 포함
    assert crs.files_beyond_cap(text, 1) == [
        "docs/how-to-read-a-diff.md", "src/lib/auth/validation.ts"]
    assert crs.files_exceeding_cap_alone(text, 5) == [
        "docs/how-to-read-a-diff.md", "src/lib/auth/validation.ts"]


# ───────────── 파일당 상한: 한 파일이 예산을 독식하지 못하게 ─────────────
#
# 2026-08-15·16 #70 이틀 밤 전멸의 재현 방지. `git diff` 는 경로 알파벳순이라
# `public/data/facility_data.js` 가 `src/` 보다 앞선다. 그 생성 데이터가 **삭제**되면서
# 본문 전체가 `-` 줄로 찍혀 diff 가 62MB 가 됐고, 200,000자 예산을 지워진 데이터가 통째로
# 먹었다. 내용이 일본어라 토큰 창까지 넘겨 CLI 가 `Prompt is too long` 으로 거절했고,
# 리뷰어는 실제 소스를 한 줄도 못 봤다. 9회/밤 × 2일 반복 후 SCOPE_OVERSIZED 로 포인터만
# 전진했다(50커밋·운영 82파일이 미리뷰로 남아 사람이 수동 리뷰).

def test_a_giant_file_is_capped_while_the_others_stay_whole():
    text = _diff_of(("public/data/big.js", 300000), ("src/lib/session.ts", 500))
    out, capped = crs.cap_each_file(text, 40000)
    assert capped == ["public/data/big.js"]
    assert "diff --git a/src/lib/session.ts" in out
    assert len(out) < 60000


def test_the_cut_is_visible_so_the_rest_is_not_read_as_unchanged():
    """표시가 없으면 리뷰어도 사람도 전체를 본 줄 안다 — 전역 절단에서 이미 겪은 실패다."""
    text = _diff_of(("a.ts", 300000))
    out, _ = crs.cap_each_file(text, 40000)
    assert "잘렸습니다" in out and "'변경 없음'으로 읽지 마세요" in out


def test_files_under_the_cap_are_returned_byte_identical():
    text = _diff_of(("a.ts", 100), ("b.ts", 100))
    out, capped = crs.cap_each_file(text, 40000)
    assert out == text and capped == []


def test_unparseable_headers_leave_the_diff_untouched():
    """반쯤 자르면 어느 파일이 온전한지 아무도 모르게 된다 — 아무것도 하지 않는다."""
    text = "zzz no headers here" * 100
    out, capped = crs.cap_each_file(text, 10)
    assert out == text and capped == []


@pytest.mark.asyncio
async def test_the_incident_diff_now_reaches_the_real_source(tmp_path, caplog):
    """생사 지표 — 사고 모양 그대로 넣었을 때 인증 소스가 리뷰어에게 도달해야 한다.

    파일당 상한이 없으면 `public/` 이 200,000자를 전부 먹어 `src/lib/session.ts` 는
    한 줄도 프롬프트에 실리지 않는다.
    """
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    text = _diff_of(
        ("public/data/facility_data.js", 3000000),
        ("public/data/facility_data_lite.js", 2000000),
        ("src/lib/session.ts", 4000),
    )
    with _fake_git_diff(text):
        out, truncated, overflow, unreadable = await _svc()._extract_diff(
            tmp_path, 70, "a", "b",
            ["public/data/facility_data.js",
             "public/data/facility_data_lite.js",
             "src/lib/session.ts"])
    assert "diff --git a/src/lib/session.ts" in out
    assert truncated is False
    msgs = [r.getMessage() for r in caplog.records if "PER_FILE_CAPPED" in r.getMessage()]
    assert len(msgs) == 1 and "facility_data.js" in msgs[0]


@pytest.mark.asyncio
async def test_normal_sized_diffs_never_hit_the_per_file_cap(tmp_path, caplog):
    """정상 범위(대부분)는 지금과 동일하게 흐른다 — 전역 상한을 넘을 때만 적용한다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    text = _diff_of(("a.ts", 60000), ("b.ts", 100))          # 한 파일이 상한 초과, 총합은 미만
    with _fake_git_diff(text):
        out, truncated, _, _ = await _svc()._extract_diff(tmp_path, 70, "a", "b", ["a.ts", "b.ts"])
    assert out == text and truncated is False
    assert not [r for r in caplog.records if "PER_FILE_CAPPED" in r.getMessage()]


@pytest.mark.asyncio
async def test_diff_size_reports_the_size_before_the_per_file_cap(tmp_path, caplog):
    """잘린 뒤 크기만 남기면 분포가 상한 아래로 눌려 보여 다음 임계값을 잘못 고른다."""
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    text = _diff_of(("a.ts", 300000), ("b.ts", 100))
    with _fake_git_diff(text):
        await _svc()._extract_diff(tmp_path, 70, "a", "b", ["a.ts", "b.ts"])
    line = [r.getMessage() for r in caplog.records if "DIFF_SIZE" in r.getMessage()][0]
    assert "{} chars".format(len(text)) in line
    assert "after per-file cap" in line


def test_per_file_cap_clears_the_typical_source_diff():
    """상한은 흔한 소스 diff 를 자르지 않아야 한다 — #70 `23c3eed9..4fdc714b` 운영 79파일
    분포에서 정상 소스 최대는 `ElderlyTabs.tsx` 27,938 자였다.

    ⚠️ **이것은 "부수 피해 0" 의 근거가 아니다.** PR #220 리뷰가 4개 저장소 619범위를
    독립 측정해, 40,000 을 넘는 정상 소스가 13개 실재함을 보였다(`AssessmentSection.tsx`
    201,177 등, main file-diff 의 1.1%). 피해를 막는 것은 값이 아니라 **조건** — 전역
    상한을 넘는 diff 에서만 적용한다는 것이고, 그 계약은 아래 테스트가 지킨다.
    """
    MEASURED_TYPICAL_SOURCE_MAX = 27938
    assert crs._MAX_FILE_DIFF_CHARS > MEASURED_TYPICAL_SOURCE_MAX


def test_the_per_file_cap_stays_below_the_global_cap():
    """`review_and_register` 의 `blocked` 분기가 도달 불가라는 서술이 이 관계에 걸려 있다.

    파일당 상한이 전역 상한 이상이 되면 "혼자 전역 상한을 넘는 파일"이 다시 생기고,
    죽은 줄 알았던 분기가 되살아난다. 대소 관계를 코드가 강제하지 않으므로 여기서 고정한다.
    """
    assert crs._MAX_FILE_DIFF_CHARS < crs._MAX_DIFF_CHARS


def test_the_cut_lands_on_a_line_boundary():
    """반쪽 줄을 남기면 리뷰어가 **없는 코드**를 읽는다 (`+  if (user.role ===`).

    ⚠️ hunk 경계로 자르는 안은 반대다 — 200KB 짜리 단일 hunk 가 통째로 0자가 된다.

    ⚠️ **이 테스트는 한 번 아무것도 검증하지 못했다**(PR #220 재리뷰가 잡았다). 원인이
    두 겹이었다. (1) 픽스처 `_diff_of(("a.ts", 300000))` 는 개행 없는 **단일 300,000자
    줄**이라 되감기 거리가 `_MAX_CUT_REWIND` 를 넘어 `cut = cap` 으로 떨어진다 — 이름은
    줄 경계인데 정작 **줄 경계로 자르지 않는 경로**를 돌았다. (2) 단언이 항진명제였다.
    마커가 `"\\n... ("` 로 **선행 개행을 달고** 붙는데 split 을 그 개행 **뒤**에서 해서,
    `body` 는 자른 자리와 무관하게 언제나 `\\n` 으로 끝났다. 그래서 `rfind` 를 통째로
    되돌리는 변이에도 초록이었다. 픽스처를 여러 줄로 바꾸고 split 에 선행 개행을 포함한다.
    """
    body = ("+" + "y" * 79 + "\n") * 2000          # 80자 줄 2,000개 = 160,000자
    text = "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n" + body
    out, capped = crs.cap_each_file(text, 40000)
    kept = out.split("\n... (이 파일의 diff")[0]
    assert kept.endswith("\n")                      # 되돌리면 40,000 에서 줄 한복판
    assert capped == ["a.ts"]


def test_a_file_with_no_newline_inside_the_rewind_window_still_gets_cut():
    """되감기 창(`_MAX_CUT_REWIND`) 안에 개행이 없으면 자를 자리가 없다 — 그래도 상한에서 자르고
    전진해야 한다. `rfind` 가 -1 을 돌려주는 경로이고, 여기서 0 으로 잘리면 그 파일은
    헤더조차 못 실린 채 무한히 같은 자리에 머문다."""
    text = "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n+" + "x" * 300000
    header = text.index("+x")                       # 마지막 개행 = 헤더 끝
    out, capped = crs.cap_each_file(text, header + 5000)   # 상한이 한 줄 한복판
    assert capped == ["a.ts"]
    assert out.startswith("diff --git a/a.ts")
    assert "+" + "x" * 100 in out                   # 잘렸어도 본문 앞부분은 실린다


def test_the_cut_never_collapses_to_zero():
    """상한 안에 개행이 전혀 없는 극단 — `rfind` -1 경로가 cap 으로 떨어져야 한다."""
    text = "diff --git a/a.ts b/a.ts\n" + "x" * 100000
    out, capped = crs.cap_each_file(text, 10)        # 첫 개행(24)보다 앞
    assert capped == ["a.ts"]
    assert out.startswith("diff --git")
    body = out.split("... (이 파일의 diff")[0]
    assert body == "diff --git" + "\n"      # 마커의 선행 개행 1자 포함


# ── 생성 데이터 제외 (split_generated_data) ────────────────────────────────

def test_generated_data_is_split_out_of_the_review_scope():
    """`public/data/` 는 생성물이라 리뷰 예산을 쓰지 않는다. 62MB 사고(2026-08-15·16)의
    두 파일이 정확히 여기다."""
    keep, dropped = crs.split_generated_data([
        "src/lib/auth.ts",
        "public/data/facility_data.js",
        "public/data/facility_data_lite.js",
        "src/app/login/LoginClient.tsx",
    ])
    assert keep == ["src/lib/auth.ts", "src/app/login/LoginClient.tsx"]
    assert dropped == ["public/data/facility_data.js", "public/data/facility_data_lite.js"]


def test_reviewable_public_files_are_kept():
    """⚠️ `public/` 을 통째로 빼면 안 된다. `assessment_tool.html` 은 리뷰가 실제로 인용한
    파일이고(#3299 가 `:1006` 을 짚었다), terms/privacy 는 티켓이 계속 고치는 대상이다."""
    paths = [
        "public/assessment_tool.html",
        "public/terms.html",
        "public/privacy.html",
        "public/assets/img-hero.png",
    ]
    keep, dropped = crs.split_generated_data(paths)
    assert keep == paths
    assert dropped == []


def test_lookalike_paths_are_not_excluded():
    """접두사 매칭이라 `public/database/`·`src/public/data/` 같은 이름이 새면 안 된다.
    (전자는 접두사가 다르고, 후자는 저장소 루트 기준 경로가 아니다.)"""
    paths = ["public/database/schema.ts", "src/public/data/x.ts", "publicdata/x.ts"]
    keep, dropped = crs.split_generated_data(paths)
    assert keep == paths
    assert dropped == []


def test_windows_separators_are_normalized():
    win = "public" + chr(92) + "data" + chr(92) + "facility_01.js"
    keep, dropped = crs.split_generated_data([win])
    assert keep == []
    assert dropped == [win]


def test_empty_input_is_a_no_op():
    assert crs.split_generated_data([]) == ([], [])
    assert crs.split_generated_data(None) == ([], [])


def test_exclusion_does_not_touch_the_evidence_gate():
    """**설계의 핵심**: 제외는 diff 범위 한정이고 `_is_production_file`(게이트의 근거 판정)
    은 건드리지 않는다. 그래야 리뷰어가 그 파일을 인용한 지적이 조용히 기각되지 않는다."""
    from app.services.browser_test_service import _is_production_file
    assert _is_production_file("public/data/facility_data.js") is True


# ── 조용한 종료 없애기 ─────────────────────────────────────────────────────
# ⚠️ 범위는 **「리뷰할 대상이 있었는데 리뷰 없이 끝난 갈래」** 다. 대상이 아예 없는
# 경우(`_eligible_for_review` 빈 목록)와 창 밖 return 은 **여전히 무로그이고 그게 맞다** —
# 20분 주기라 하루 종일 찍히면 로그가 무의미해진다.

@pytest.mark.asyncio
async def test_generated_data_is_dropped_before_the_reviewer_sees_it(caplog):
    """생성 데이터는 리뷰 대상에서 빠지고, 남은 운영 파일로 리뷰는 정상 진행된다."""
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=[
             "public/data/facility_data.js", "src/app/page.tsx"])), \
         patch.object(svc, "review_and_register", new=AsyncMock(return_value=0)) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()):
        with caplog.at_level(logging.INFO):
            await svc.run_scheduled_review()

    assert rev.await_args.args[-1] == ["src/app/page.tsx"]      # 생성 데이터는 안 넘어간다
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "GENERATED_DATA_EXCLUDED" in msg
    assert "facility_data.js" in msg                             # 무엇을 뺐는지 이름이 남는다


@pytest.mark.asyncio
async def test_a_range_of_only_generated_data_is_not_reviewed_but_is_announced(caplog):
    """전부 생성 데이터면 리뷰할 게 없다 → 포인터만 전진. 결정적이라 재시도해도 같다.
    ⚠️ 그래도 **로그는 남아야 한다** — 안 그러면 요약의 'reviewed' 와 구분되지 않는다."""
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files",
                      new=AsyncMock(return_value=["public/data/facility_01.js"])), \
         patch.object(svc, "review_and_register", new=AsyncMock()) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as rec:
        with caplog.at_level(logging.INFO):
            await svc.run_scheduled_review()

    rev.assert_not_called()
    rec.assert_awaited_once()                                    # 포인터는 전진한다
    assert "NOTHING_TO_REVIEW" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_non_production_only_range_says_so(caplog):
    """2026-08-18 밤의 모양 — 이 분기가 로그를 한 줄도 안 남기면서 요약에는 집계돼,
    리뷰가 실제로 돌았는지 알 수 없었다. 요약 문자열이 `processed` 인 것도 같은 이유다."""
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=[])), \
         patch.object(svc, "review_and_register", new=AsyncMock()) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as rec:
        with caplog.at_level(logging.INFO):
            await svc.run_scheduled_review()

    rev.assert_not_called()
    rec.assert_awaited_once()
    assert "NOTHING_TO_REVIEW" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_failed_file_list_is_announced_and_holds_the_pointer(caplog):
    """클론/diff 실패는 **재시도형**이라 포인터를 두는데, 예전에는 그 스킵이 아무 흔적도
    남기지 않았다. 같은 프로젝트가 계속 스킵돼도 알 방법이 없었다."""
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=None)), \
         patch.object(svc, "review_and_register", new=AsyncMock()) as rev, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as rec:
        with caplog.at_level(logging.INFO):
            n = await svc.run_scheduled_review()

    assert n == 0
    rev.assert_not_called()
    rec.assert_not_called()                                      # 포인터 유지 = 다음에 재시도
    assert "NO_FILE_LIST" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_the_summary_counter_does_not_claim_a_review_happened(caplog):
    """요약 카운터는 리뷰 여부와 무관하게 증가한다(oversized 스킵·NOTHING_TO_REVIEW 도 +1).
    보유 로그 9일의 그 줄 9개 중 **4개**(08-13·08-17·08-18·08-19)가 실제 리뷰 0건이었다.
    그래서 문자열이 `reviewed` 면 안 된다 — 대조로 풀게 하지 않고 이름으로 막는다."""
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=0)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock(return_value=[_ELIG])), \
         patch.object(svc, "_changed_production_files", new=AsyncMock(return_value=[])), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()):
        with caplog.at_level(logging.INFO):
            await svc.run_scheduled_review()

    summary = [r.getMessage() for r in caplog.records if "Scheduled review:" in r.getMessage()]
    assert summary, "요약 줄이 아예 없다"
    assert "project(s) processed" in summary[0]
    assert "reviewed" not in summary[0]      # 리뷰가 0건인 판이므로 거짓말이 된다


@pytest.mark.asyncio
async def test_a_full_queue_says_so_instead_of_skipping_the_night_silently(caplog):
    """`free <= 0` 도 예전에는 흔적 없이 그 밤을 통째로 건너뛰었다. `busy` 는 **전역**
    REGISTERED/PROCESSING 이라 밤에 티켓 몇 건만 남아 있어도 리뷰가 한 판도 못 돈다 —
    그 줄이 있어야 "리뷰가 없었다"와 "리뷰할 게 없었다"가 구분된다."""
    svc = _svc()
    with _patch_slots(3), \
         patch.object(svc, "_current_kst_hour", return_value=1), \
         patch("app.models.async_session_maker", lambda: _BusySession(busy=9)), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock()) as elig:
        with caplog.at_level(logging.INFO):
            n = await svc.run_scheduled_review()

    assert n == 0
    elig.assert_not_called()
    assert "NO_FREE_SLOT" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_off_peak_gate_still_returns_before_touching_the_db(caplog):
    """창 밖에서는 여전히 조용하다 — 20분마다 하루 종일 찍히면 로그가 무의미해진다.
    (`NO_FREE_SLOT` 은 창 안에서만, 밤 최대 9줄이다.)"""
    svc = _svc()
    with patch.object(svc, "_current_kst_hour", return_value=12), \
         patch.object(svc, "_eligible_for_review", new=AsyncMock()) as elig:
        with caplog.at_level(logging.INFO):
            n = await svc.run_scheduled_review()

    assert n == 0
    elig.assert_not_called()
    assert "NO_FREE_SLOT" not in "\n".join(r.getMessage() for r in caplog.records)


# ════════════════════════════════════════════════════════════════════════════
# 「덮을 때까지」 + 위험도 순서 (2026-08-28·29 유실 3밤의 재현 방지)
#
# 2 패스로 고정돼 있던 동안 3밤 연속(08-28·29·30)으로 범위를 다 못 읽었고, 그중 이틀은
# 파일 27개가 끝내 리뷰되지 않았다. 08-28 에 안 읽힌 20개를 사람이 리뷰해 저장형 XSS 를
# 찾았다(티켓 #3779) — 싱크는 1차에서 읽혔고 소스·렌더러가 안 읽힌 쪽에 있어서, **사슬의
# 반쪽만 보면 보이지 않는** 형태였다.
# ════════════════════════════════════════════════════════════════════════════

# 실측 — `DIFF_SIZE`/`REVIEW_DONE` 로그에서 그대로 읽은 값(문자 수).
#   08-28 #71 f77c9d18..11dd3f60  1차 564,300 → 2차 377,588 → (잔여 177,588)
#   08-29 #70 fb958d22..b036da77  1차 433,064 → 2차 234,132 → (잔여  34,132)
MEASURED_THREE_PASS_RANGES = (564300, 433064)


def test_the_three_pass_ranges_fit_within_the_pass_limit():
    """실측 두 범위가 상한 안에서 완주하는가 — 값 4 의 근거 그 자체다.

    패스마다 최소 `_MAX_DIFF_CHARS - _MAX_FILE_DIFF_CHARS` 를 소비하므로 필요한 패스 수는
    `ceil(전체 / 그 값)` 으로 위에서 막힌다. 이 관계가 성립해야 상수가 「희망」이 아니라
    「파생값」이 된다.
    """
    progress = crs._MAX_DIFF_CHARS - crs._MAX_FILE_DIFF_CHARS
    assert progress > 0, "파일당 상한이 전역 상한 이상이면 진행이 0 인 패스가 생긴다"
    for total in MEASURED_THREE_PASS_RANGES:
        needed = -(-total // progress)          # ceil
        assert needed <= crs._MAX_REVIEW_PASSES, (
            "{}자 범위에 {}패스가 필요한데 상한이 {}".format(
                total, needed, crs._MAX_REVIEW_PASSES)
        )


@pytest.mark.asyncio
async def test_a_range_that_needs_three_passes_leaves_nothing_unreviewed(tmp_path, caplog):
    """08-28 모양 — 2 패스로는 20개가 남았다. 이제 3 패스로 완주하고 유실 로그가 없어야 한다.

    ⚠️ `OVERFLOW_UNREVIEWED` 가 **안 찍히는 것**이 이 테스트의 본체다. 상수만 올리고 이
    확인이 없으면 "몇 번 돌았나"만 바뀌고 유실이 그대로여도 초록이 된다.
    """
    caplog.set_level(logging.INFO, logger="app.services.code_review_service")
    svc = _svc()
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    extract = AsyncMock(side_effect=[
        ("d1", True, ["src/lib/crmSend.ts", "src/lib/db.ts"], []),   # 1차 넘침
        ("d2", True, ["src/lib/db.ts"], []),                          # 2차도 넘침
        ("d3", False, [], []),                                        # 3차에서 끝
    ])
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo",
                      new=AsyncMock(return_value=(tmp_path, tmp_path / "repo"))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=25)), \
         patch.object(svc, "_extract_diff", new=extract), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)), \
         patch.object(svc, "_record_reviewed", new=AsyncMock()) as record:
        await svc.review_and_register(
            project_id=71, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b",
            production_files=["src/app/page.tsx", "src/lib/crmSend.ts", "src/lib/db.ts"],
        )
    msgs = "\n".join(r.getMessage() for r in caplog.records)
    assert extract.await_count == 3
    assert "OVERFLOW_UNREVIEWED" not in msgs      # ← 본체
    assert "RANGE_PASSES" in msgs and "passes=3" in msgs and "unreviewed=0" in msgs
    record.assert_awaited_once()


# ───────────────────────── 위험도 순서 ─────────────────────────
#
# `git diff` 는 경로 알파벳순이라 **무엇이 잘릴지가 위험도와 무관하다.** 실측 유실 목록이
# 그걸 그대로 보여준다: 08-28 `src/middleware.ts`·`src/lib/crmWebhook.ts`·`src/lib/db.ts`,
# 08-29 `src/lib/weeklyServicePlanAuth.ts`. 전부 `…/c…`·`…/w…`·`middleware` 라 뒤로 밀렸다.

def test_the_files_actually_lost_on_those_nights_are_tier_zero():
    """앵커는 실제로 유실된 파일이다 — 임의의 예시로 바꾸면 근거가 사라진다."""
    for path in ("src/middleware.ts", "middleware.ts", "src/lib/crmWebhook.ts",
                 "src/lib/db.ts", "src/lib/weeklyServicePlanAuth.ts",
                 "src/lib/auth/csrf.ts", "src/lib/auth/rbac.ts"):
        assert crs._risk_tier(path) == 0, path


# 실측 — 08-28 #71 `f77c9d18..11dd3f60` 과 08-29 #70 `fb958d22..b036da77` 의 티어 0 전량.
# API 라우트를 티어 0 에서 빼고 나면 이만큼만 남는다(각각 24,740자 · 23,964자).
MEASURED_TIER0_0828 = (
    "src/lib/auth/permissions.ts", "src/lib/auth/rbac.ts", "src/lib/crmWebhook.ts",
    "src/lib/db.ts", "src/middleware.ts",
)
MEASURED_TIER0_0829 = (
    "middleware.ts", "src/lib/careConferenceAuth.ts", "src/lib/carePlanAuth.ts",
    "src/lib/db.ts", "src/lib/elderlyEditGuard.ts", "src/lib/weeklyServicePlanAuth.ts",
)


def test_api_routes_are_not_tier_zero():
    """🔴 `/api/` 를 티어 0 에 두면 티어 0 이 통째로 무력화된다.

    실측: 티어 0 바이트의 **72~75% 가 API 라우트**였다(08-28 64,244/88,984 ·
    08-29 71,357/95,321). 티어 안은 안정 정렬이라 `src/app/api/…` 가 `src/lib/…`·
    `src/middleware.ts` 보다 앞서고, 실제로 `src/middleware.ts` 가 티어 0 내부 **30/30**
    이었다 — 티어 0 총량이 상한을 넘는 순간 이 절이 고친 실패가 티어 0 안에서 재현된다.
    """
    assert crs._risk_tier("src/app/api/members/route.ts") == 1
    # ⚠️ **Next.js 라우트는 파일명이 전부 `route.ts` 라 이름 힌트가 발화하지 않는다.**
    # 그래서 웹훅·결제 같은 라우트도 티어 1 이다. 감수할 수 있는 이유는 ① 티어 1 이 두 번째로
    # 읽히고(실측 티어0+1 = 88,984 · 95,321자로 상한 아래) ② 그 라우트가 감싸는 **판정 로직은
    # `src/lib/*` 에 있고 그건 티어 0** 이기 때문이다(`crmWebhook.ts` 가 실제로 그렇다).
    assert crs._risk_tier("src/app/api/crm/webhooks/resend/route.ts") == 1
    assert crs._risk_tier("src/lib/crmWebhook.ts") == 0
    # 경로 세그먼트 `/auth/` 는 예외 — 라우트여도 티어 0 으로 당긴다.
    assert crs._risk_tier("src/app/api/auth/[...nextauth]/route.ts") == 0


def test_the_boundary_files_come_before_api_routes():
    """1번 지적의 본체 — 실측 티어 0 목록이 API 라우트보다 **앞서** 읽혀야 한다."""
    api_routes = ["src/app/api/{}/route.ts".format(n) for n in ("aaa", "bbb", "ccc")]
    for measured in (MEASURED_TIER0_0828, MEASURED_TIER0_0829):
        ordered = crs.order_files_by_risk(sorted(list(measured) + api_routes))
        head = ordered[: len(measured)]
        assert sorted(head) == sorted(measured), (
            "경계·인증 파일이 API 라우트보다 뒤로 밀렸다: {}".format(ordered)
        )


def test_no_dead_prefix_in_the_tier_two_list():
    """⚠️ `src/app/api/` 를 티어 2 접두사에 두면 `/api/` 가 먼저 잡아 **도달 불가능한 죽은
    코드**가 된다(초안에 실제로 그렇게 들어가 있었다). 그 성질을 직접 본다 — 접두사 아래의
    평범한 파일이 실제로 티어 2 가 되는가. (예전엔 "접두사에 `api` 글자 금지"로 대신 봤는데,
    TypeScript 템플릿의 `api/src/lib/` 는 앞에 `/` 가 없어 `/api/` 에 안 걸리는 살아 있는 접두사다.)"""
    for prefix in crs._RISK_TIER_2_PREFIXES:
        assert crs._risk_tier(prefix + "plain.ts") == 2, prefix
    assert crs._risk_tier("src/app/api/" + "plain.ts") == 1     # the trap the old rule guarded


def test_the_auth_file_that_sorts_last_goes_first():
    """08-29 실측 범위의 축소판 — 유실 7개만 넣으면 `weeklyServicePlanAuth.ts` 가 **유일한
    티어 0** 이라 1등이 되는 게 당연해져, 테스트 이름이 증명하는 것보다 강하게 읽힌다.
    실제 범위처럼 API 라우트·컴포넌트를 섞어 놓고 그래도 앞에 오는지를 본다.
    """
    realistic = sorted([
        "src/app/api/care-plans/[planId]/route.ts",
        "src/app/api/weekly-service-plans/[id]/route.ts",
        "src/components/elderly/CarePlanTab.tsx",
        "src/lib/repositories/careConferenceRepo.ts",
        "src/lib/repositories/carePlanRepo.ts",
        "src/lib/repositories/elderlyRepo.ts",
        "src/lib/weeklyServicePlanAuth.ts",
    ])
    # git 이 주던 순서에서는 뒤쪽 1/3 에 있다(= 잘리면 먼저 없어지는 자리).
    assert realistic.index("src/lib/weeklyServicePlanAuth.ts") >= len(realistic) * 2 // 3
    assert crs.order_files_by_risk(realistic)[0] == "src/lib/weeklyServicePlanAuth.ts"


def test_ordering_never_drops_or_duplicates_a_file():
    """🔴 이 PR 의 안전판 — 순서를 바꾸는 것이 **포함**을 바꾸면 안 된다.

    분류가 틀려도 대가는 "위험한 파일이 뒤로 밀린다"(= 지금과 같음) 여야 하고, 절대
    "파일이 사라진다" 가 되어서는 안 된다.
    """
    files = [
        "src/middleware.ts", "src/lib/db.ts", "src/lib/crmSend.ts",
        "src/app/api/x/route.ts", "src/components/Foo.tsx", "public/terms.html",
        "src/types/admin.ts", "src/lib/auth/csrf.ts", "README.md",
    ]
    out = crs.order_files_by_risk(files)
    assert sorted(out) == sorted(files)
    assert len(out) == len(files)


def test_ordering_is_stable_within_a_tier():
    """같은 티어 안에서는 git 이 주던 순서를 그대로 둔다 — 잘리는 자리 말고는 오늘과 같다."""
    same_tier = ["src/lib/aaa.ts", "src/lib/bbb.ts", "src/lib/ccc.ts"]
    assert crs.order_files_by_risk(same_tier) == same_tier


def test_ordering_of_an_empty_list_is_empty():
    assert crs.order_files_by_risk([]) == []
    assert crs.order_files_by_risk(None) == []


@pytest.mark.asyncio
async def test_an_empty_tier_is_never_handed_to_git(tmp_path):
    """🔴 `git diff <range> --` 를 **경로 없이** 부르면 pathspec 이 사라져 저장소 전체가
    diff 된다 — 리뷰 범위가 조용히 통째로 바뀐다. 빈 티어는 호출 자체를 하지 않아야 한다."""
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(list(args))
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    # 티어 0 만 있는 입력 — 나머지 두 티어는 비어 있다.
    with patch("asyncio.create_subprocess_exec", new=fake_exec):
        await _svc()._extract_diff(tmp_path, 70, "a", "b", ["src/middleware.ts"])

    assert len(calls) == 1, "빈 티어까지 부르면 전체 저장소가 diff 된다"
    for args in calls:
        assert args[-1] != "--", "경로 없는 `git diff -- ` 는 pathspec 이 사라진다"
        assert "--" in args and args.index("--") < len(args) - 1


@pytest.mark.asyncio
async def test_every_tier_present_is_diffed_and_ordered(tmp_path):
    """세 티어가 다 있으면 세 번 부르고, **위험한 티어가 먼저** 불린다."""
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(list(args))
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    with patch("asyncio.create_subprocess_exec", new=fake_exec):
        await _svc()._extract_diff(
            tmp_path, 70, "a", "b",
            ["src/components/Foo.tsx", "src/lib/crmSend.ts", "src/middleware.ts"],
        )

    assert len(calls) == 3
    first_paths = calls[0][calls[0].index("--") + 1:]
    assert first_paths == ["src/middleware.ts"]


@pytest.mark.asyncio
async def test_one_failing_tier_fails_the_whole_extract(tmp_path):
    """일부 티어만 들고 진행하면 나머지가 「변경 없음」으로 읽힌다 — 그건 이 파일이 막으려는
    유실 그 자체다. 한 티어라도 실패하면 전체 실패(= 포인터 유지, 다음 실행에서 재시도)."""
    state = {"n": 0}

    async def fake_exec(*args, **kwargs):
        state["n"] += 1
        proc = MagicMock()
        proc.returncode = 0 if state["n"] == 1 else 128
        proc.communicate = AsyncMock(return_value=(b"diff --git a/x b/x\n", b"boom"))
        return proc

    with patch("asyncio.create_subprocess_exec", new=fake_exec):
        out, truncated, overflow, unreadable = await _svc()._extract_diff(
            tmp_path, 70, "a", "b", ["src/middleware.ts", "src/components/Foo.tsx"],
        )
    assert out is None and truncated is False and overflow == [] and unreadable == []


# ───────────────────────── 추정 토큰(계측 전용) ─────────────────────────

def test_estimate_tokens_brackets_the_two_measured_points():
    """실측 두 점 사이에 들어와야 한다 — 순수 ASCII 0.70, 순수 CJK 0.91 tok/char
    (2026-08-15 #70 CLI 트랜스크립트, 같은 203,000자가 밀도에 따라 갈렸다)."""
    ascii_only = "a" * 10000
    cjk_only = "가" * 10000
    assert crs.estimate_tokens(ascii_only) == pytest.approx(7000, rel=0.01)
    assert crs.estimate_tokens(cjk_only) == pytest.approx(9100, rel=0.01)
    mixed = ascii_only + cjk_only
    assert crs.estimate_tokens(ascii_only) < crs.estimate_tokens(mixed)
    assert crs.estimate_tokens(mixed) < crs.estimate_tokens(cjk_only) * 2
    assert crs.estimate_tokens("") == 0


def test_the_char_cap_is_still_the_gate_not_tokens():
    """⚠️ 추정 토큰은 **눈금이지 게이트가 아니다.** 이 PR 은 상한을 문자로 유지한다 —
    토큰으로 바꾸는 것은 분포를 모아본 뒤의 별개 결정이다(CLAUDE.md 에 남은 처방으로 기록)."""
    src = inspect.getsource(crs.CodeReviewService._extract_diff)
    assert "len(text) > _MAX_DIFF_CHARS" in src
    assert "estimate_tokens" in src        # 재기는 한다


# ---------------- 모델 고정 (2026-09-01 프롬프트 벽) ----------------

@pytest.mark.asyncio
async def test_code_review_tickets_pin_the_model():
    """🔴 모델을 비우면 CLI 가 고르고, 그 선택이 티켓을 죽인다.

    비우면 `settings.claude_model`("default") → CLI 가 `claude-sonnet-5` 를 고르는데 그 모델은
    같은 글자를 20~40% 더 비싼 토큰으로 센다. 실측 28건(`prompt.txt` ↔ `events.jsonl` 시간창):
        'sonnet' → sonnet-4-6 0.611~0.725 · 'opus' → opus-5 0.736~0.820 · NULL → sonnet-5 0.823~0.881
    겹침 0이고, sonnet-5 로 돌아간 5건이 **전부** NULL 티켓이었다(예외 0).
    실제 사고: #3860 이 199,062자 → 172,004 토큰으로 벽(약 172,950)에 946 토큰 차로 붙어
    죽었고, opus 로 박아 재등록하니 같은 크기에서 통과했다.
    """
    svc = _svc()
    session = _FakeSession([])
    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(return_value=False)):
        created = await svc._register_tickets(project_id=71, issues=[_issue_545(_S3807)])

    assert created == 1
    assert session.added[0].recommended_model, "모델이 비어 있으면 CLI 추첨에 맡겨진다"
    assert session.added[0].recommended_model == "opus"


def test_no_char_based_token_estimator_creeps_back_in():
    """🔴 **글자→토큰 추정기를 다시 만들지 말 것.** 2026-09-01 에 세 방식을 만들어 전부 기각했다.

        CJK 비율 보간      오차 최대 98% · **사망 건(#3860)을 과소평가**해 예산을 통과시켰다
        모델별 최대 배율    825건 중 146건 과소평가(작은 프롬프트에서 CLI 고정 오버헤드를 못 봄)
        모델별 상계 적합    과소 0건이지만 opus 평균 108,467 토큰 과대 = 전건 경고

    이 저장소가 "크기로 안전선을 그으려다 네 번 틀렸다"고 적어 둔 축의 5~7번째 판이다.
    토큰은 **추정하지 말고 측정한다** — 실제 값은 `~/.claude/projects/<slug>/*.jsonl` 의 첫
    실모델 usage 에 있고, 세션 선택은 `prompt_usage_probe.transcript_in_window`(mtime 아님)로
    한다. 사후 측정이라 티켓을 못 막지만, **틀린 경고보다 낫다.**

    ⚠️ 이 테스트는 그 결정을 코드로 남기는 것이고, 막는 게 아니다 — 다시 만들려면 위 셋과
    다른 근거를 이 docstring 에 적고 이 테스트를 지워라.
    """
    from pathlib import Path
    src = (Path(__file__).parent.parent / "app" / "services" / "claude_service.py").read_text(
        encoding="utf-8")
    assert "def estimate_prompt_tokens" not in src, (
        "글자 기반 토큰 추정기가 되살아났다 — 위 docstring 의 기각 근거를 먼저 읽을 것")
