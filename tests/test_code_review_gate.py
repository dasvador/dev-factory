"""코드 리뷰 지적을 코드로 판정하는 게이트.

## 무슨 일이 있었나 (#3133, 2026-08-04)

자동 코드 리뷰가 "guardian 역할 신설로 'admin이 아니면 nurse' 이분법 권한 검사가 전
병동 접근 우회 경로가 됨"이라는 티켓을 만들었다. 실제로는 `assertNurseRole`
(src/lib/auth.ts:48)이 이미 모든 라우트에 적용돼 있어 고칠 것이 없었고, 수정 티켓은
`no_code_change` 로 실패했다. 그 실패 하나가 프로젝트를 "개발실패"로 만들어 브라우저
테스트·코드 리뷰가 멈추고 prod 배포 게이트가 닫혔다.

## 왜 그런 지적이 나왔나

리뷰어에게 **diff 텍스트만** 주면서 프롬프트는 "권한 검사 **누락**"을 찾으라고 요구했다.
부재는 diff 로 판정할 수 없다 — 방어 코드가 diff 밖에 있으면 없는 것처럼 보인다.
같은 원인의 2번째 사고였다(2026-07-28 p90 카카오 allowlist 자동 추가 → 전원 로그인 불능).

## 조치

리뷰어에게 저장소 클론을 cwd 로 주고(Grep/Read 가능), 지적마다 `file` + `evidence`
(원문 인용)를 요구한 뒤 **코드로 대조**한다. 부재 주장은 `absent_pattern` 이 저장소
어디에도 없어야 성립한다. 통과 못 하면 티켓을 만들지 않는다.
"""

import textwrap

import pytest

from app.services.code_review_service import (
    _issue_file_path,
    _pattern_exists,
    _production_sources,
    _reject_reason,
    gate_issues,
)


@pytest.fixture
def repo(tmp_path):
    """#3133 상황을 재현한 최소 저장소 — 방어 코드가 실재한다."""
    auth = tmp_path / "src" / "lib"
    auth.mkdir(parents=True)
    (auth / "auth.ts").write_text(textwrap.dedent("""
        export function assertNurseRole(user: SessionUser): void {
          if (user.role !== 'nurse') throw new AuthError('간호사 계정만', 403);
        }
    """).strip(), encoding="utf-8")

    route = tmp_path / "src" / "app" / "api" / "wards"
    route.mkdir(parents=True)
    (route / "route.ts").write_text(textwrap.dedent("""
        import { assertNurseRole, requireUser } from '@/lib/auth';
        export async function GET() {
          const user = requireUser();
          if (user.role !== 'admin') assertNurseRole(user);
        }
    """).strip(), encoding="utf-8")

    tests = tmp_path / "src" / "test"
    tests.mkdir(parents=True)
    (tests / "auth.test.ts").write_text("expect(legacyGuard).toBeDefined();", encoding="utf-8")
    return tmp_path


@pytest.fixture
def scan(repo):
    """저장소 스캔 결과 1회분.

    부재 주장 판정은 `_reject_reason(.., scan, cache)` 로 직접 검증한다 — 테스트마다
    `gate_issues` 를 부르면 그때마다 `os.walk` 가 돈다. 전체 스위트 문맥에서 그 워크가
    5회 겹치자 뒤쪽 async 테스트(`test_spec_screen_service`)가 멈췄다(walk 1회면 완주).
    프로덕션 경로는 `gate_issues` 가 이미 1회만 훑고 재사용하므로, 여기서도 같은 모양을
    쓰는 게 실제 동작에 더 가깝다. 실제 walk 는 `test_3133_...` 하나가 끝까지 exercise 한다.
    """
    return _production_sources(repo)


# ---------------------------------------------------------------- 경로 파싱

@pytest.mark.parametrize("raw, expected", [
    ("src/lib/auth.ts:48", "src/lib/auth.ts"),
    ("src/lib/auth.ts:48-50", "src/lib/auth.ts"),
    ("src/lib/auth.ts", "src/lib/auth.ts"),
    ("/src/lib/auth.ts:1", "src/lib/auth.ts"),
    ("src\\lib\\auth.ts:9", "src/lib/auth.ts"),
])
def test_issue_file_path(raw, expected):
    assert _issue_file_path(raw) == expected


# ---------------------------------------------------------------- #3133 재현

def test_3133_absence_claim_is_rejected_because_the_guard_exists(repo):
    """이 PR 이 존재하는 이유 — 이 지적이 티켓이 되면 안 된다."""
    issue = {
        "title": "guardian 역할 신설로 이분법 권한 검사가 우회 경로가 됨",
        "severity": "critical",
        "file": "src/app/api/wards/route.ts:4",
        "evidence": "if (user.role !== 'admin') assertNurseRole(user);",
        "claim_type": "absent",
        "absent_pattern": "assertNurseRole",
        "description": "...",
    }
    accepted, rejected = gate_issues(repo, [issue])
    assert accepted == []
    assert "이미 존재" in rejected[0][1]


def test_absence_claim_survives_when_the_guard_really_is_missing(repo, scan):
    """게이트가 부재 주장을 싸잡아 죽이면 진짜 결함을 놓친다."""
    issue = {
        "title": "레이트 리밋이 없다",
        "severity": "high",
        "file": "src/app/api/wards/route.ts:4",
        "evidence": "export async function GET() {",
        "claim_type": "absent",
        "absent_pattern": "checkRateLimit",
        "description": "...",
    }
    assert _reject_reason(repo, issue, scan, {}) is None


# ---------------------------------------------------------------- 인용 대조

def test_present_claim_with_real_evidence_passes(repo):
    issue = {
        "title": "간호사 라우트가 병동 범위를 확인하지 않는다",
        "severity": "high",
        "file": "src/lib/auth.ts:2",
        "evidence": "if (user.role !== 'nurse') throw new AuthError",
        "claim_type": "present",
        "description": "...",
    }
    accepted, rejected = gate_issues(repo, [issue])
    assert len(accepted) == 1


def test_fabricated_evidence_is_rejected(repo):
    """모델이 기억으로 쓴 인용 — 그 파일에 없다."""
    issue = {
        "title": "x", "severity": "critical",
        "file": "src/lib/auth.ts",
        "evidence": "if (user.role === 'guardian') return allWards();",
        "claim_type": "present", "description": "...",
    }
    accepted, rejected = gate_issues(repo, [issue])
    assert accepted == []
    assert "인용한 코드가" in rejected[0][1]


def test_nonexistent_file_is_rejected(repo):
    issue = {
        "title": "x", "severity": "critical",
        "file": "src/lib/api.ts:10",
        "evidence": "buildQuery",
        "claim_type": "present", "description": "...",
    }
    accepted, rejected = gate_issues(repo, [issue])
    assert accepted == []
    assert "저장소에 없는 파일" in rejected[0][1]


def test_test_file_cannot_be_evidence(repo):
    """테스트는 낡은 값을 단언하고 있을 수 있다(spec_code_verifier 와 같은 규칙)."""
    issue = {
        "title": "x", "severity": "critical",
        "file": "src/test/auth.test.ts:1",
        "evidence": "expect(legacyGuard).toBeDefined();",
        "claim_type": "present", "description": "...",
    }
    accepted, rejected = gate_issues(repo, [issue])
    assert accepted == []
    assert "운영 소스가 아님" in rejected[0][1]


def test_missing_evidence_is_rejected(repo):
    issue = {"title": "x", "severity": "critical", "file": "src/lib/auth.ts",
             "claim_type": "present", "description": "..."}
    accepted, rejected = gate_issues(repo, [issue])
    assert accepted == []
    assert "인용" in rejected[0][1]


def test_absence_claim_without_a_checkable_pattern_is_rejected(repo, scan):
    """"없다"고만 하고 검증 수단을 안 주면 판정할 수 없다 → 티켓 안 만듦."""
    issue = {
        "title": "x", "severity": "critical",
        "file": "src/lib/auth.ts:2",
        "evidence": "assertNurseRole",
        "claim_type": "absent", "absent_pattern": "if",
        "description": "...",
    }
    assert "absent_pattern" in _reject_reason(repo, issue, scan, {})


def test_path_traversal_is_rejected(repo):
    issue = {
        "title": "x", "severity": "critical",
        "file": "../../../etc/passwd",
        "evidence": "root", "claim_type": "present", "description": "...",
    }
    accepted, _ = gate_issues(repo, [issue])
    assert accepted == []


# ---------------------------------------------------------------- 저장소 검색

def test_pattern_search_ignores_tests(scan):
    """테스트에만 있는 심볼은 '존재한다'로 보지 않는다 — 부재 주장이 부당하게 죽는다."""
    sources, truncated = scan
    assert _pattern_exists(sources, truncated, "legacyGuard") is False
    assert _pattern_exists(sources, truncated, "assertNurseRole") is True


def test_truncated_scan_refuses_to_confirm_absence():
    """전수를 못 봤으면 "없다"고 단정할 수 없다 → 부재 주장을 기각하는 쪽으로."""
    assert _pattern_exists([], True, "anything") is True


def test_whitespace_reformatted_quote_still_matches(repo):
    """모델이 들여쓰기를 재정렬해 인용하는 일이 흔하다."""
    issue = {
        "title": "x", "severity": "high",
        "file": "src/app/api/wards/route.ts",
        "evidence": "if (user.role !== 'admin')    assertNurseRole(user);",
        "claim_type": "present", "description": "...",
    }
    accepted, _ = gate_issues(repo, [issue])
    assert len(accepted) == 1


# ---------------------------------------------------------------- 방어적 동작

def test_empty_and_malformed_input(repo):
    assert gate_issues(repo, []) == ([], [])
    assert gate_issues(repo, None) == ([], [])
    accepted, rejected = gate_issues(repo, ["not a dict"])
    assert accepted == [] and rejected


@pytest.mark.asyncio
async def test_reviewer_gets_the_repo_as_cwd(tmp_path):
    """게이트만으로는 부족하다 — 리뷰어가 애초에 코드를 볼 수 있어야 오탐이 준다.

    ⚠️ 예전에는 `review_and_register` 의 **소스에 `cwd=str(repo_dir)` 문자열이 있는지**로
    쟀다. 그 판정은 호출이 다른 메서드로 옮겨가기만 해도 깨지고(실제로 절단분 2차 리뷰를
    넣으며 `_review_pass` 로 옮겨 깨졌다), 반대로 문자열만 남기고 동작을 없애도 통과한다.
    같은 이유로 브라우저 테스트 쪽도 소스 검사에서 행동 테스트로 옮겼다 — 실제로 호출이
    무엇을 받았는지 본다.
    """
    from unittest.mock import AsyncMock, patch
    from app.services.code_review_service import (
        CodeReviewService, _ISSUE_START, _ISSUE_END,
    )

    svc = CodeReviewService()
    repo = tmp_path / "repo"
    answered = "{}\n[]\n{}".format(_ISSUE_START, _ISSUE_END)
    with patch.object(svc, "_already_reviewed", new=AsyncMock(return_value=False)), \
         patch.object(svc, "_clone_repo", new=AsyncMock(return_value=(tmp_path, repo))), \
         patch.object(svc, "_count_commits", new=AsyncMock(return_value=3)), \
         patch.object(svc, "_extract_diff",
                      new=AsyncMock(return_value=("diff --git a b", False, [], []))), \
         patch("app.services.claude_service.claude_service._run_claude",
               new=AsyncMock(return_value=answered)) as run, \
         patch.object(svc, "_record_reviewed", new=AsyncMock()):
        await svc.review_and_register(
            project_id=1, project_name="p", repo_url="u", repo_branch="main",
            base_commit="a", head_commit="b", production_files=["x.ts"],
        )
    run.assert_awaited_once()
    assert run.await_args.kwargs["cwd"] == str(repo)
    assert run.await_args.kwargs["model"] == "opus"


def test_prompt_tells_the_reviewer_to_search_before_claiming_absence():
    from app.services.code_review_service import CodeReviewService

    prompt = CodeReviewService()._build_prompt("proj", ["src/app/page.tsx"], "diff")
    assert "저장소 전체를 검색한 뒤에만" in prompt
    assert "absent_pattern" in prompt
    assert "evidence" in prompt


# ---------------------------------------------------------------- 티켓 본문 (F1)

def test_verified_evidence_reaches_the_fixer():
    """게이트가 확인한 인용은 이 파이프라인에서 유일하게 검증된 값이다 — 버리면 안 된다.

    브라우저 테스트가 19건을 태우고 배운 것과 같은 자리
    (`_compose_bug_description`): 검증된 것과 추측을 안 가르면, 수정자는 검증
    가능한 쪽만 확인하고 그게 틀리면 신고 전체를 기각한다.
    """
    from app.services.code_review_service import compose_issue_description

    body = compose_issue_description({
        "title": "t", "severity": "critical", "file": "src/lib/auth.ts:48",
        "evidence": "if (user.role !== 'nurse') throw new AuthError",
        "claim_type": "present", "description": "권한 검사가 병동을 안 본다",
    })
    assert "검증된 근거" in body
    assert "if (user.role !== 'nurse') throw new AuthError" in body
    assert "미검증" in body
    # 검증된 근거가 미검증 분석보다 앞에 와야 한다 — 읽는 순서가 곧 신뢰 순서다.
    assert body.index("검증된 근거") < body.index("분석")


def test_absent_pattern_is_reported_as_a_searched_fact():
    from app.services.code_review_service import compose_issue_description

    body = compose_issue_description({
        "title": "t", "severity": "high", "file": "src/app/api/x/route.ts:3",
        "evidence": "export async function POST(", "claim_type": "absent",
        "absent_pattern": "assertSameOrigin", "description": "CSRF 검사 없음",
    })
    assert "assertSameOrigin" in body
    assert "저장소 전체 검색" in body


def test_body_tells_the_fixer_to_sweep_sibling_functions_for_the_same_defect():
    """리뷰는 diff 안 함수만 본다 — 같은 규약이 만든 결함은 자매 함수에 남는다.

    실측 p91: `[CODE REVIEW]` 18건 중 13건이 "`nurse_group` 이 비면 = 병동 전체 권한"
    이라는 fail-open 규약 하나에서 나왔고, #3199(`deleteWard` 트랜잭션 없음)는 사흘 전
    #3100(`deleteNurse` 트랜잭션 없음)의 복제본이었다. 리뷰는 정확히 신고했고, 고치는
    쪽이 자매 함수를 안 본 것이다.

    ⚠️ 동시에 **범위가 무제한이면 안 된다**(티켓 #2005 = 결제 전면 파손). 그래서 본문은
    "함께 고칠 것"과 "보고만 할 것"을 갈라야 하고, 확신이 없으면 고치지 말라고 해야 한다.
    """
    from app.services.code_review_service import compose_issue_description

    body = compose_issue_description({
        "title": "t", "severity": "critical", "file": "src/lib/queries/structure.ts:78",
        "evidence": "await pool.query('DELETE FROM nurse_group WHERE group_id IN (?)'",
        "claim_type": "present", "description": "트랜잭션 경계가 없다",
    })

    assert "같은 결함이 다른 곳에도 있는지" in body
    assert "Grep" in body
    # 범위 제한이 본문에 함께 실려야 한다 — 없으면 "다 고쳐라"로 읽힌다.
    assert "고치지 말고 보고" in body
    # 무엇을 함께 고쳤는지 보고하게 해야 "안 찾아본 것"과 구분된다.
    assert "같은 패턴 없음" in body
    # 근거 → 분석 → 확산 확인 → 마무리 면책 순서. 면책이 마지막이어야 한다.
    assert body.index("검증된 근거") < body.index("같은 결함이 다른 곳에도")
    assert body.index("같은 결함이 다른 곳에도") < body.index("리뷰어의 판단이며")


def test_description_only_issue_still_produces_a_body():
    from app.services.code_review_service import compose_issue_description

    body = compose_issue_description({"title": "t", "severity": "high",
                                      "file": "a.ts", "description": "d"})
    assert "[severity: high]" in body and "d" in body


# ---------------------------------------------------------------- 클론 정합성 (F2)

def test_clone_checks_out_the_reviewed_commit():
    """리뷰어가 보는 코드 = 게이트 대조 대상 = diff 의 head 여야 한다.

    체크아웃을 안 하면 셋이 브랜치 tip 에 암묵적으로 기댄다. 파이프라인을 안 타는
    푸시가 하나만 끼면 조용히 어긋난다.
    """
    import inspect
    from app.services.code_review_service import CodeReviewService

    src = inspect.getsource(CodeReviewService._clone_repo)
    assert '"git", "checkout"' in src
    assert "head_commit" in src


# ---------------------------------------------------------------- 테스트 파일 판별 (F3)

@pytest.mark.parametrize("path", [
    "src/test/auth.test.ts", "src/app/__tests__/page.tsx", "src/a.spec.tsx",
    "src/b.spec.js", "e2e/login.ts", "cypress/support/index.js",
    "app/__mocks__/db.ts", "tests/conftest.py", "app/foo_test.py",
])
def test_test_like_paths_are_not_production(path):
    """게이트가 "테스트는 근거 불가"를 이 판정에 기대므로 넓게 잡아야 한다."""
    from app.services.browser_test_service import _is_production_file
    assert _is_production_file(path) is False


@pytest.mark.parametrize("path", [
    "src/lib/auth.ts", "src/app/api/wards/route.ts", "src/components/Latest.tsx",
    "app/services/protest.py",
    # 디렉토리 **이름 전체**로만 판정한다 — 부분문자열이면 아래가 전부 테스트로
    # 오분류되고, 그 파일은 리뷰 근거로 못 쓰게 되어 정당한 지적이 조용히 기각된다.
    "src/latest/page.tsx", "src/contests/route.ts", "src/attest/sign.ts",
    "src/Note2e/index.ts", "src/specs-viewer/page.tsx", "src/e2e-runner/x.ts",
])
def test_real_sources_stay_production(path):
    from app.services.browser_test_service import _is_production_file
    assert _is_production_file(path) is True


# ---------------------------------------------------------------- 짧은 심볼 (F4)

def test_short_but_real_symbol_is_checkable(repo, scan):
    """`csrf`(4자) 같은 정당한 심볼이 길이만으로 기각되면 안 된다."""
    issue = {
        "title": "x", "severity": "high",
        "file": "src/app/api/wards/route.ts",
        "evidence": "export async function GET() {",
        "claim_type": "absent", "absent_pattern": "csrf", "description": "...",
    }
    assert _reject_reason(repo, issue, scan, {}) is None
