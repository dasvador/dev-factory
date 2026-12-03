"""티켓 취소가 **다른 티켓**을 죽이던 것.

`cancel_ticket_execution` 은 PTY 세션 키를 `str(key).startswith(str(ticket_id))` 로 골랐다.
티켓 id 는 자릿수 경계가 없는 10진수라, 짧은 id 를 취소하면 그것으로 시작하는 모든 긴 id 가
함께 종료된다. 한 방향으로만 나는 사고다 — 짧은 쪽이 긴 쪽을 죽인다.

실측(티켓 2,354건 기준): 접두 관계 쌍 2,161개, 다른 티켓을 죽일 수 있는 id 107개.
#18 하나로 최대 108건이 사정권(#181, #182, ... , #1800, ...).

동시 실행이 3이고 저장소 단위로 직렬화되므로 두 티켓이 동시에 돌아야 맞물리는데, 매시
FAILED -> REGISTERED 스윕이 옛 짧은 id 를 되살리므로 그 조합이 실제로 만들어진다.
"""

import collections
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.claude_service import ClaudeService, _session_key_belongs_to_ticket

REPO_ROOT = Path(__file__).resolve().parent.parent


# --- 판정 함수 -------------------------------------------------------------------

@pytest.mark.parametrize("key", ["3107", "3107_validation", "3107_verification", "3107_retry_2"])
def test_every_ticket_scoped_key_shape_is_matched(key):
    """`session_key=` 전수에서 확인한 네 가지 형태."""
    assert _session_key_belongs_to_ticket(key, 3107)


@pytest.mark.parametrize("victim,canceller", [
    ("3107", 31), ("3107", 310), ("310", 31), ("181", 18), ("1800", 18), ("3000", 30),
])
def test_a_shorter_id_no_longer_kills_a_longer_one(victim, canceller):
    assert not _session_key_belongs_to_ticket(victim, canceller)


def test_the_old_rule_would_have_killed_them():
    """종전 구현을 그대로 재현해, 이 테스트가 진짜 회귀를 잡는지 보인다."""
    old = lambda k, t: str(k).startswith(str(t))  # noqa: E731
    for victim, canceller in (("3107", 31), ("310", 31), ("181", 18), ("3000", 30)):
        assert old(victim, canceller) is True
        assert _session_key_belongs_to_ticket(victim, canceller) is False


def test_unrelated_helper_keys_are_not_matched():
    """헬퍼 단계 키는 티켓 id 로 시작하지 않으므로 애초에 취소가 닿지 않는다(별건)."""
    for key in ("guide_summary:web:spec:web_dev_guide.md",
                "project_structure:abc123def456",
                "documents_summary:80:deadbeef",
                "compact_structure:80"):
        assert not _session_key_belongs_to_ticket(key, 80)


def test_int_and_str_keys_are_handled():
    assert _session_key_belongs_to_ticket(3107, "3107")
    assert _session_key_belongs_to_ticket("3107", 3107)


# --- 배선 -------------------------------------------------------------------------

def _svc_with_sessions(keys):
    svc = ClaudeService()
    svc._active_processes = {}
    svc._active_sessions = {}
    for k in keys:
        s = MagicMock()
        s.session_id = f"sid-{k}"
        s.cancel = AsyncMock()
        svc._active_sessions[k] = s
    return svc


@pytest.mark.asyncio
async def test_cancelling_a_short_id_leaves_the_longer_ticket_running():
    svc = _svc_with_sessions(["31", "3107", "3107_validation", "310"])
    with patch("app.services.claude_service.psutil", create=True):
        await svc.cancel_ticket_execution(31)

    svc._active_sessions["31"].cancel.assert_awaited_once()
    for survivor in ("3107", "3107_validation", "310"):
        svc._active_sessions[survivor].cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelling_a_ticket_still_takes_its_own_sub_phases():
    svc = _svc_with_sessions(["3107", "3107_validation", "3107_retry_1", "31"])
    with patch("app.services.claude_service.psutil", create=True):
        await svc.cancel_ticket_execution(3107)

    for own in ("3107", "3107_validation", "3107_retry_1"):
        svc._active_sessions[own].cancel.assert_awaited_once()
    svc._active_sessions["31"].cancel.assert_not_awaited()


# 티켓 id 로 **시작**하는 f-string 리터럴. `session_key=` 줄에 한정하지 않는 것이 요점이다.
_TICKET_KEY_LITERAL = re.compile(r"""f["']\{\s*(?:ticket_id|ticket\.id)[^}]*\}(.?)""")

# `{id}` 다음에 와도 되는 글자. 밑줄이거나 **문자열의 끝**이다.
#
# 따옴표를 허용하는 것은 판단이다. 허용하지 않으면 두 가지 정상 코드가 위반으로 잡힌다:
#     f"{ticket_id}"            키가 티켓 id 그 자체 — `key == tid` 로 정확히 걸리는 합법 형태
#     f"{ticket_id}" + "_x"     문자열 결합
# 허용하면 대신 `f"{ticket_id}" + "-x"` 같은 결합 위반을 놓친다. 그 손실을 받는 이유는,
# 따옴표를 막는 쪽이 결합을 **합법·위반 가리지 않고 전부** 잡아서 애초에 판정이 아니었기
# 때문이다. 오탐은 정상 코드를 막지만 이 미검출은 이미 반쪽이던 그룹을 마저 놓는 것뿐이다.
#
# `f"{ticket_id}{suffix}"` 는 **일부러 위반으로 잡는다**(부작용이 아니라 선택). 뒤에 오는
# 모양을 정적으로 알 수 없으니 `suffix` 가 `_` 로 시작한다고 가정할 수 없다. 지금 코드엔
# 그런 형태가 없고, 생긴다면 리터럴로 풀어 쓰거나 이 테스트에서 명시적으로 예외를 두면 된다.
_OK_AFTER_ID = ("_", '"', "'")


def test_no_new_ticket_scoped_key_breaks_the_underscore_convention():
    """이 수정은 `{id}_` 라는 **명명 규약**에 의존한다 — 규약을 코드로 지킨다.

    나중에 누가 `f"{ticket_id}-review"` 를 추가하면 취소가 조용히 안 닿는다. 이 PR 이 고치는
    결함과 같은 성질(경계 없는 매칭)이고 같은 방식으로 조용하다. 선례:
    tests/test_workspace_paths.py 의 test_no_cli_phase_runs_at_the_repo_root.

    ⚠️ **`session_key=` 줄만 보면 안 된다.** 초판이 그랬는데, 실제 코드는 티켓 파생 키
    대부분을 **변수로 먼저 만든다**:

        validation_key = f"{ticket_id}_validation"     <- 여기엔 session_key 가 없다
        ...
        session_key=validation_key                     <- 여기엔 리터럴이 없다

    즉 규약이 실제로 깨지기 쉬운 자리(문자열을 만드는 곳)가 스캔에서 통째로 비어 있었다.
    그래서 **리터럴 자체**를 본다. app/ 전수로 현재 9곳이고 전부 `_` 를 지킨다:

        claude_service.py            {id}_validation · {id}_verification · {id}_retry_{n}
        isolated_git_service.py      {id}_merge_conflicts · {id}_rebase_conflicts_{n}
        committee_review_service.py  {id}_review_{role}
        post_commit_pipeline.py      {id}_code_review

    (`session_key=ticket_id` 그 자체와 `ticket_id or f"execute:..."` 폴백은 리터럴이 아니라
    이 스캔에 안 걸린다 — 전자는 `key == tid` 로 정확히 잡히고, 후자는 ticket_id 가 falsy 일
    때만 쓰이며(auto-increment 라 0 도 안 나온다) 그 키는 숫자로 시작하지 않아 어떤 id 와도
    겹치지 않는다.)

    ⚠️ **한계: f-string 리터럴만 본다.** `"{}_x".format(ticket_id)` · `"%s_x" % ticket_id` ·
    `str(ticket_id) + "-x"` 는 검출하지 못한다. 지금 코드엔 그런 형태가 하나도 없어서(9곳 전부
    f-string) 현재 결함은 아니지만, 정규식의 한계이지 규약의 범위가 좁은 게 아니다. 완전히
    막으려면 AST 파싱인데 비용 대비 과하다고 판단했다.

    ⚠️ **산문에는 `{ticket_id}` 를 쓰지 말 것.** 이 스캔은 코드와 주석·docstring 을 구분하지
    못한다(줄머리 `#` 만 거른다). 그래서 이 저장소의 산문은 키 형태를 `{id}_validation` 처럼
    쓴다 — docstring 에 반례로 `f"{ticket_id}-review"` 를 적으면 **정상 코드에서 이 테스트가
    실패한다.** 현재 오탐 0 은 그 관례 덕이지 우연이 아니다.
    """
    offenders = []
    for py in (REPO_ROOT / "app").rglob("*.py"):
        for lineno, line in enumerate(py.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            for m in _TICKET_KEY_LITERAL.finditer(line):
                if m.group(1) not in _OK_AFTER_ID:
                    offenders.append(f"{py.relative_to(REPO_ROOT)}:{lineno}  {line.strip()[:90]}")
    # ⚠️ 이 메시지에는 cp949 로 인코딩되지 않는 문자를 쓰지 말 것(em-dash U+2014 등).
    #    pytest 는 인코딩 불가 문자가 있는 **그 줄만** backslashreplace 로 떨어뜨리므로,
    #    조치를 담은 줄이 정확히 \uXXXX 로 깨져 나온다. 실측(Windows cp949 콘솔): 아래 두
    #    줄만 escape 되고 나머지는 멀쩡했다. 이 테스트를 마주칠 사람은 로컬에서 돌리는
    #    사람이고, 그 환경이 바로 cp949 다. `·`(U+00B7)와 `―`(U+2015)는 cp949 에 있다.
    assert not offenders, (
        "티켓 파생 키는 `{id}` 이거나 `{id}_...` 여야 취소가 닿는다(구분자는 밑줄).\n"
        "  · 코드라면 구분자를 `_` 로 바꾸세요. 다른 구분자면 취소가 조용히 안 닿습니다.\n"
        "  · 산문(주석·docstring)이라면 `{ticket_id}` 대신 `{id}` 로 쓰세요. 이 스캔은\n"
        "    코드와 산문을 구분하지 못합니다(docstring 건너뛰기는 조용한 미검출을 만들어\n"
        "    일부러 하지 않았습니다).\n"
        f"  규약을 벗어난 키: {offenders}"
    )


def test_the_scan_actually_sees_the_keys_it_claims_to_cover():
    """스캔이 0건을 훑고 통과하는 것(= 무의미한 녹색)을 막는다.

    이 시리즈에서 세 번 연속 나온 실패가 "녹색인데 아무것도 증명 못 함"이었다. 정규식이
    깨지면 위 규약 테스트는 조용히 통과하므로, 스캔이 살아 있다는 것을 따로 물어야 한다.

    ⚠️ 파일 **이름**은 단언하지 않는다. 그건 규약이 아니라 현재 아키텍처를 고정하는 것이라,
    모듈이 재배치되면 규약과 무관한 PR 이 이 테스트를 깨고 고치는 사람은 "왜 취소 테스트가
    깨지지?"부터 시작한다. 개수만 본다.
    """
    seen = collections.Counter()
    for py in (REPO_ROOT / "app").rglob("*.py"):
        for line in py.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("#"):
                continue
            for _ in _TICKET_KEY_LITERAL.finditer(line):
                seen[py.name] += 1
    assert sum(seen.values()) >= 8, f"티켓 파생 키를 거의 못 찾았다 — 스캔이 깨졌다: {dict(seen)}"
    assert len(seen) >= 4, f"한두 파일에서만 찾았다 — 스캔 범위가 좁아졌다: {dict(seen)}"


@pytest.mark.asyncio
async def test_no_matching_session_reports_false():
    svc = _svc_with_sessions(["3107"])
    with patch("app.services.claude_service.psutil", create=True):
        assert await svc.cancel_ticket_execution(31) is False
    svc._active_sessions["3107"].cancel.assert_not_awaited()
