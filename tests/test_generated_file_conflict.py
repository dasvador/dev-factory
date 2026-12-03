"""생성 파일(`project_structure.md`) 충돌은 AI 없이 자동 해결한다.

`project_structure.md`는 티켓이 끝날 때마다 AI가 다시 만들어 커밋하는 캐시다. 그래서 같은
프로젝트의 티켓 두 개가 겹치면 **소스가 하나도 안 겹쳐도** 이 파일에서 반드시 충돌한다.

실측(최근 7일 merge conflict 20건): 9건이 이 파일 때문이었고 그 중 6건은 이 파일이 유일한
충돌이었다. 티켓 #3105는 40분짜리 작업을 두 번 완주하고도 이 파일 하나 때문에 두 번 다
폐기됐다(1차 45분 + 2차 36분, AI 병합 시도에 각 66초).

어느 쪽을 고르든 다음 티켓이 어차피 다시 만드는 파일이므로, 판단 없이 한쪽을 취한다.
"""

import pytest

from app.services.isolated_git_service import IsolatedGitService


class _GitRecorder:
    """`_run_git` 대역 — 호출을 기록하고, 지정한 명령만 실패시킨다."""

    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = set(fail_on)

    def __call__(self, working_dir, *args, **kwargs):
        self.calls.append(args)
        if args and args[0] in self.fail_on:
            return False, f"boom: {args[0]}"
        return True, ""


@pytest.fixture
def svc(monkeypatch):
    s = IsolatedGitService()
    rec = _GitRecorder()
    monkeypatch.setattr(s, "_run_git", rec)
    s._rec = rec
    return s


# --- 대상 판별 -------------------------------------------------------------

@pytest.mark.parametrize("path", ["project_structure.md", "./project_structure.md"])
def test_repo_root_structure_file_is_generated(svc, path):
    assert svc._is_generated_file(path)


@pytest.mark.parametrize("path", [
    "src/lib/db.ts",
    "documents/project_structure.md",   # 하위 디렉토리의 동명 파일은 우리가 만든 게 아니다
    "project_structure.md.bak",
    "README.md",
])
def test_other_files_are_not_generated(svc, path):
    assert not svc._is_generated_file(path)


# --- 자동 해결 -------------------------------------------------------------

def test_resolves_by_checkout_and_add(svc):
    resolved = svc._auto_resolve_generated_conflicts(
        "/w", ["project_structure.md"], ticket_id=3105
    )
    assert resolved == ["project_structure.md"]
    assert svc._rec.calls == [
        ("checkout", "--ours", "--", "project_structure.md"),
        ("add", "--", "project_structure.md"),
    ]


def test_leaves_source_conflicts_alone(svc):
    """소스 충돌은 건드리지 않는다 — 그건 AI가 판단해야 한다."""
    resolved = svc._auto_resolve_generated_conflicts(
        "/w", ["src/lib/db.ts", "src/components/Rail.tsx"], ticket_id=3105
    )
    assert resolved == []
    assert svc._rec.calls == []


def test_mixed_conflict_resolves_only_the_generated_one(svc):
    """실측 1차 충돌 형태: ['project_structure.md', 'src/components/Rail.tsx']"""
    resolved = svc._auto_resolve_generated_conflicts(
        "/w", ["project_structure.md", "src/components/Rail.tsx"], ticket_id=3105
    )
    assert resolved == ["project_structure.md"]
    assert all("Rail.tsx" not in c[-1] for c in svc._rec.calls)


@pytest.mark.parametrize("failing", ["checkout", "add"])
def test_git_failure_is_not_reported_as_resolved(monkeypatch, failing):
    """해결 못 한 파일을 해결했다고 하면 충돌이 남은 채로 rebase --continue 가 돌아간다."""
    s = IsolatedGitService()
    monkeypatch.setattr(s, "_run_git", _GitRecorder(fail_on=[failing]))
    assert s._auto_resolve_generated_conflicts("/w", ["project_structure.md"], 3105) == []


# --- AI 호출 생략 ----------------------------------------------------------

@pytest.mark.asyncio
async def test_generated_only_conflict_skips_the_ai_call(monkeypatch):
    """이 파일만 충돌하면 AI를 부르지 않고 rebase 를 이어간다 (#3105 2차가 이 형태)."""
    s = IsolatedGitService()
    monkeypatch.setattr(s, "_run_git", _GitRecorder())

    conflicts = iter([["project_structure.md"], []])  # 해결 후에는 남은 충돌 없음
    monkeypatch.setattr(s, "_get_conflict_files", lambda wd: next(conflicts, []))

    called = []

    async def _never(**kwargs):
        called.append(kwargs)
        return "RESOLVED"

    monkeypatch.setattr(s, "_run_conflict_resolution_phase", _never)

    assert await s._attempt_conflict_resolution("/w", 3105, is_rebase=True) is True
    assert called == [], "생성 파일만 충돌했는데 AI를 불렀다"


@pytest.mark.asyncio
async def test_source_conflict_still_goes_to_the_ai(monkeypatch):
    """가드가 너무 넓어져 진짜 충돌까지 조용히 넘기지 않는지."""
    s = IsolatedGitService()
    monkeypatch.setattr(s, "_run_git", _GitRecorder())

    conflicts = iter([["project_structure.md", "src/lib/db.ts"], []])
    monkeypatch.setattr(s, "_get_conflict_files", lambda wd: next(conflicts, []))

    called = []

    async def _ai(**kwargs):
        called.append(kwargs)
        return "RESOLVED"

    monkeypatch.setattr(s, "_run_conflict_resolution_phase", _ai)

    assert await s._attempt_conflict_resolution("/w", 3105, is_rebase=True) is True
    assert len(called) == 1
    # 이미 해결한 생성 파일은 AI 프롬프트에서 빠져 있어야 한다
    assert called[0]["metadata"]["conflict_files"] == ["src/lib/db.ts"]
