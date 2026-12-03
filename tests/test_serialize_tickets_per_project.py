"""같은 저장소·브랜치를 건드리는 티켓은 한 번에 하나만 돌린다.

같은 프로젝트의 티켓 두 개가 동시에 돌면 같은 파일을 고쳐 push 에서 충돌하고, AI 병합이
실패하면 **완주한 작업이 통째로 폐기되고 클론부터 다시** 돈다. 실측(2026-08-03):

  #3105  40분 작업 2회 완주 → 2회 다 폐기 (`project_structure.md` + `Rail.tsx`)
  #3111  21분 작업 완주 → 폐기 (`sessionCookie.ts` + `session.test.ts`, 상대는 Auto-Bug #3114)

`project_structure.md` 만 걸린 경우는 자동 해결로 막았지만(PR #179), 최근 7일 충돌 20건 중
11건은 **진짜 소스 충돌**이라 그 경로로는 못 막는다. 티켓 의존성 체인(`blocked_by_ticket_id`)도
답이 못 된다 — Auto-Bug·Browser Test 가 만든 티켓은 체인 밖에서 끼어든다(#3111 이 그 사례).

전역 동시 실행 상한(`max_concurrent_executors`)은 그대로다. 저장소가 다르면 계속 병렬로 돈다.
"""

import pytest

from app.services.ticket_executor import TicketExecutor


class _Project:
    def __init__(self, repository_url=None, repository_branch=None):
        self.repository_url = repository_url
        self.repository_branch = repository_branch


class _Ticket:
    def __init__(self, tid, project_id, project=None):
        self.id = tid
        self.project_id = project_id
        self.project = project


key = TicketExecutor._repo_key


def _t(tid, pid, url=None, branch=None):
    return _Ticket(tid, pid, _Project(url, branch) if url or branch else None)


REPO = "https://github.com/WooDangTT/jang2su-prototype"


# --- 키가 무엇을 같은 것으로 보는가 ------------------------------------------

def test_same_repo_and_branch_is_one_lane():
    assert key(_t(1, 91, REPO, "project_91")) == key(_t(2, 91, REPO, "project_91"))


def test_same_repo_different_branch_runs_in_parallel():
    """#90 과 #91 은 같은 저장소의 다른 브랜치다 — 서로 push 를 방해하지 않는다."""
    assert key(_t(1, 90, REPO, "project_90")) != key(_t(2, 91, REPO, "project_91"))


def test_different_projects_on_the_same_branch_share_a_lane():
    """키를 project_id 로 잡으면 놓치는 경우. 지금은 그런 쌍이 없지만 파생 프로젝트로 생길 수 있다."""
    assert key(_t(1, 91, REPO, "main")) == key(_t(2, 92, REPO, "main"))


@pytest.mark.parametrize("a,b", [
    (REPO, REPO + ".git"),
    (REPO, REPO + "/"),
    (REPO, REPO.upper()),
])
def test_url_spelling_does_not_split_the_lane(a, b):
    """같은 저장소를 다르게 적어 뒀다고 두 개가 동시에 돌면 안 된다."""
    assert key(_t(1, 91, a, "project_91")) == key(_t(2, 91, b, "project_91"))


def test_missing_repo_falls_back_to_project_id():
    """저장소 정보가 없어도 최소한 자기 프로젝트끼리는 직렬화한다."""
    assert key(_t(1, 91)) == key(_t(2, 91))
    assert key(_t(1, 91)) != key(_t(2, 92))


def test_key_is_hashable_and_usable_in_a_set():
    assert len({key(_t(1, 91, REPO, "project_91")), key(_t(2, 91, REPO, "project_91"))}) == 1


# --- 선택 루프가 실제로 건너뛰는가 -------------------------------------------

def _pick(registered, busy):
    """process_pending_tickets 의 선택 규칙만 떼어낸 재현 —
    busy 면 continue(다음 티켓을 계속 본다), 뽑으면 busy 에 추가."""
    picked = []
    for t in registered:
        k = key(t)
        if k in busy:
            continue
        busy.add(k)
        picked.append(t.id)
    return picked


def test_second_ticket_of_a_busy_repo_is_skipped():
    busy = {key(_t(0, 91, REPO, "project_91"))}
    assert _pick([_t(1, 91, REPO, "project_91")], busy) == []


def test_other_repos_still_get_picked_up():
    """건너뛴 뒤에도 계속 훑어야 한다 — break 였다면 뒤 티켓이 굶는다."""
    busy = {key(_t(0, 91, REPO, "project_91"))}
    picked = _pick([
        _t(1, 91, REPO, "project_91"),   # 막힘
        _t(2, 90, REPO, "project_90"),   # 다른 브랜치 → 실행
        _t(3, 80, "https://github.com/x/minnanocare-jp", "main"),
    ], busy)
    assert picked == [2, 3]


def test_two_registered_tickets_of_the_same_repo_only_one_starts():
    """같은 패스 안에서도 두 번째는 막혀야 한다(방금 뽑은 것을 busy 에 넣기 때문)."""
    assert _pick([
        _t(1, 91, REPO, "project_91"),
        _t(2, 91, REPO, "project_91"),
    ], set()) == [1]
