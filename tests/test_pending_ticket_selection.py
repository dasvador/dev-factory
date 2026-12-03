"""`process_pending_tickets` 의 **실행 자격 판정**을 못박는다.

## 왜 이 파일이 있나

변이 하네스(`scripts/mutation_harness.py`)를 `ticket_executor.py` 에 돌린 결과:

    게이트·판정 13함수       85 변이 / 17 생존   잡힘율 80%
    ticket_executor 14함수  152 변이 / 107 생존  잡힘율 30%
      _process_ticket             21%
      process_pending_tickets     10%   <- 열에 아홉을 망가뜨려도 아무 테스트가 안 깨졌다

**대비가 그 측정의 결론이었다** — 게이트는 이미 촘촘했고(생존 0인 함수가 6개), 빈 곳은
게이트가 아니라 **실행기**였다.

생존 107건을 분류하니 **위험군 35건 중 16건이 이 함수 한 곳(L593~705)에 뭉쳐** 있었다.
전부 같은 성격이다 — 지우거나 뒤집으면 **"돌면 안 되는 티켓이 돈다"**:

    if available_slots <= 0                동시 실행 상한(3) 무시
    if ticket.id in _processing_ticket_ids 같은 티켓 중복 실행
    if repo_key in busy_repos              같은 저장소 동시 push -> 완주한 작업 폐기
    elif blocker.status != COMPLETED       선행 티켓 미완료인데 실행
    if not inputs_ready                    필수 입력(자격증명) 없이 실행

기존 `test_serialize_tickets_per_project.py` 는 `_repo_key`(순수 헬퍼)만 봤다. 키 계산은
맞는데 **그 키를 쓰는 루프**가 검증 밖이었다.

⚠️ 이 파일은 선택 로직만 본다. 실제 실행(`_spawn_ticket_processor`)은 목으로 막고
**어떤 티켓이 뽑혔는지**만 단언한다.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.services import ticket_claim

import sys

from app.services.ticket_executor import TicketExecutor

# ⚠️ `import app.services.ticket_executor as TE` 는 **모듈이 아니라 싱글턴 인스턴스**를 준다.
# `app/services/__init__.py` 가 같은 이름(`ticket_executor`)의 싱글턴을 패키지 속성으로
# 올려 서브모듈을 가리기 때문이다. 그래서 sys.modules 로 진짜 모듈을 잡는다.
TE = sys.modules["app.services.ticket_executor"]
from app.models.ticket import TicketStatus


REPO = "https://github.com/WooDangTT/jang2su-prototype"


class _Project:
    def __init__(self, url=REPO, branch="main"):
        self.repository_url = url
        self.repository_branch = branch


class _Ticket:
    def __init__(self, tid, pid=90, url=REPO, branch="main",
                 status=TicketStatus.REGISTERED, blocked_by=None, required_inputs=None):
        self.id = tid
        self.project_id = pid
        self.project = _Project(url, branch)
        self.status = status
        self.blocked_by_ticket_id = blocked_by
        self.required_inputs = required_inputs
        self.failure_reason = None


class _Result:
    """SQLAlchemy Result 흉내 — `.scalars().all()` 과 `.scalar_one_or_none()`."""

    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _TextResult:
    """raw SQL 결과 — 선점 UPDATE 의 `rowcount` 와 `GET_LOCK` 의 `scalar()`."""

    def __init__(self, rowcount=0, scalar=None):
        self.rowcount = rowcount
        self._scalar = scalar

    def scalar(self):
        return self._scalar

    def fetchall(self):
        return []                  # lease reclaim: no abandoned unpushed rows


class _Session:
    """`process_pending_tickets` 가 실제로 부르는 것만 흉내낸다.

    ORM 조회 순서: WAITING 조회 -> (blocked_by 있으면 blocker 조회)* -> REGISTERED 조회.
    `_busy_repo_keys` 는 이 테스트에서 목으로 막으므로 여기 오지 않는다.

    ⚠️ raw SQL(`text()`)은 **큐를 소비하지 않는다.** 선점 경로(`ticket_claim`)가 임대 회수
    UPDATE 2건·`GET_LOCK`·`RELEASE_LOCK`·티켓별 claim UPDATE 를 섞어 보내므로, 그것들이 ORM
    결과 큐를 먹으면 이 파일의 단언이 전부 밀린다. `stmts` 도 ORM 것만 담아 인덱스를 지킨다.
    기본값은 "락을 잡았고 claim 도 이겼다" — 즉 옛 단일 인스턴스 동작과 같다.
    """

    def __init__(self, results, lock_held=True, claim_wins=True):
        self._queue = list(results)
        self.commits = 0
        self.stmts = []            # ORM statement 객체 — WHERE 절 단언에 쓴다
        self.sql = []              # 보낸 raw SQL 문자열
        self.lock_held = lock_held
        self.claim_wins = claim_wins

    async def execute(self, stmt, params=None):
        raw = str(stmt)
        if raw.lstrip().upper().startswith("INSERT"):
            return _TextResult(rowcount=0)                           # journal rows
        if raw == ticket_claim.CLAIMED_GENERATION_SQL:
            self.sql.append(raw)
            return _TextResult(scalar=7)                             # the claim's generation
        if raw.lstrip().upper().startswith(("UPDATE", "SELECT GET_LOCK", "SELECT RELEASE_LOCK")) \
                or raw in (ticket_claim.ABANDONED_UNPUSHED_SQL, ticket_claim.ABANDONED_PUSHED_SQL):
            self.sql.append(raw)
            if "GET_LOCK" in raw:
                return _TextResult(scalar=1 if self.lock_held else 0)
            if "RELEASE_LOCK" in raw:
                return _TextResult(scalar=1)
            if "status = 'PROCESSING', executor_owner" in raw:      # the claim
                return _TextResult(rowcount=1 if self.claim_wins else 0)
            return _TextResult(rowcount=0)                          # lease reclaim: nothing expired
        self.stmts.append(stmt)
        return _Result(self._queue.pop(0) if self._queue else [])

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _run(monkeypatch, results, slots=3, busy=(), processing=(), max_exec=3):
    """선택 루프를 한 번 돌리고 **뽑힌 티켓 id 목록**을 돌려준다."""
    from app.core.config import settings

    ex = TicketExecutor()
    ex._processing_ticket_ids = set(processing)
    session = _Session(results)

    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", max_exec, raising=False)

    spawned = []
    with patch.object(ex, "get_available_slots", return_value=slots), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set(busy))), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)), \
         patch.object(ex, "_check_required_inputs", new=AsyncMock(return_value=True)):
        import asyncio
        asyncio.get_event_loop().run_until_complete(ex.process_pending_tickets()) \
            if False else None
        return ex, session, spawned


# --- 슬롯 상한 -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_no_slots_means_nothing_runs_and_the_db_is_not_even_opened(monkeypatch):
    """`if available_slots <= 0: return` — 가드 삭제와 `<=`->`<` 변이가 둘 다 생존했다."""
    ex = TicketExecutor()
    session = _Session([[_Ticket(1)]])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    spawned = []
    with patch.object(ex, "get_available_slots", return_value=0), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)):
        await ex.process_pending_tickets()
    assert spawned == []
    assert session.commits == 0, "슬롯이 없으면 DB 를 열지도 않아야 한다"


@pytest.mark.asyncio
async def test_exactly_as_many_tickets_run_as_there_are_slots(monkeypatch):
    """상한 **경계**. 슬롯 2 면 3개 중 2개만 돈다 — 세 티켓은 서로 다른 저장소다."""
    from app.core.config import settings
    ex = TicketExecutor()
    tickets = [_Ticket(1, branch="a"), _Ticket(2, branch="b"), _Ticket(3, branch="c")]
    session = _Session([[], tickets])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    spawned = []
    with patch.object(ex, "get_available_slots", return_value=2), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)):
        await ex.process_pending_tickets()
    assert spawned == [1, 2], f"슬롯 2 인데 {len(spawned)}개 돌았다"


# --- 중복 실행 방지 -------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_ticket_already_processing_is_not_started_again(monkeypatch):
    """`if ticket.id in self._processing_ticket_ids: continue` — 가드 삭제와
    `in`->`not in` 이 둘 다 생존했다. 지우면 **같은 티켓이 두 번 실행**된다."""
    from app.core.config import settings
    ex = TicketExecutor()
    ex._processing_ticket_ids = {1}
    session = _Session([[], [_Ticket(1, branch="a"), _Ticket(2, branch="b")]])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    spawned = []
    with patch.object(ex, "get_available_slots", return_value=3), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)):
        await ex.process_pending_tickets()
    assert spawned == [2], f"이미 처리 중인 #1 이 다시 뽑혔다: {spawned}"


# --- 저장소 직렬화 락 -----------------------------------------------------------

@pytest.mark.asyncio
async def test_two_tickets_on_the_same_repo_do_not_run_together(monkeypatch):
    """`if repo_key in busy_repos: continue` — `in`->`not in` 변이가 생존했다.

    같은 저장소·브랜치에서 둘이 동시에 돌면 push 가 충돌하고, AI 병합이 실패하면
    **완주한 작업이 통째로 폐기된다**(실측 #3105 40분×2회 폐기, #3111 21분 폐기).
    """
    from app.core.config import settings
    ex = TicketExecutor()
    same = [_Ticket(1, branch="project_90"), _Ticket(2, branch="project_90")]
    session = _Session([[], same])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    spawned = []
    with patch.object(ex, "get_available_slots", return_value=3), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)):
        await ex.process_pending_tickets()
    assert spawned == [1], f"같은 저장소 티켓 둘이 함께 돌았다: {spawned}"


@pytest.mark.asyncio
async def test_a_repo_already_busy_defers_but_other_repos_still_run(monkeypatch):
    """`continue` 이지 `break` 가 아니다 — 막힌 저장소 하나가 전체 큐를 세우면 안 된다."""
    from app.core.config import settings
    ex = TicketExecutor()
    busy_key = TicketExecutor._repo_key(_Ticket(0, branch="project_90"))
    tickets = [_Ticket(1, branch="project_90"), _Ticket(2, branch="project_91")]
    session = _Session([[], tickets])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    spawned = []
    with patch.object(ex, "get_available_slots", return_value=3), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value={busy_key})), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)):
        await ex.process_pending_tickets()
    assert spawned == [2], f"막힌 저장소가 뒤 티켓까지 세웠다: {spawned}"


# --- WAITING 해제 조건 ----------------------------------------------------------

async def _unblock(monkeypatch, waiting, blocker_rows, inputs_ready=True):
    """WAITING 한 건을 넣고 상태 전이만 본다(REGISTERED 조회는 빈 목록)."""
    from app.core.config import settings
    ex = TicketExecutor()
    session = _Session([[waiting]] + blocker_rows + [[]])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    with patch.object(ex, "get_available_slots", return_value=3), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_check_required_inputs", new=AsyncMock(return_value=inputs_ready)), \
         patch.object(ex, "_spawn_ticket_processor"):
        await ex.process_pending_tickets()
    return waiting


@pytest.mark.asyncio
async def test_a_completed_blocker_unblocks_the_waiting_ticket(monkeypatch):
    wt = _Ticket(10, status=TicketStatus.WAITING, blocked_by=9)
    blocker = _Ticket(9, status=TicketStatus.COMPLETED)
    await _unblock(monkeypatch, wt, [[blocker]])
    assert wt.status == TicketStatus.REGISTERED


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker_status", [TicketStatus.FAILED, TicketStatus.CANCELED])
async def test_a_failed_or_canceled_blocker_cascades(monkeypatch, blocker_status):
    """`blocker.status == FAILED` / `== CANCELED` 분기가 둘 다 생존했다.

    선행이 죽었는데 후속을 REGISTERED 로 풀면, 전제가 없는 채로 실행된다.
    """
    wt = _Ticket(10, status=TicketStatus.WAITING, blocked_by=9)
    blocker = _Ticket(9, status=blocker_status)
    await _unblock(monkeypatch, wt, [[blocker]])
    assert wt.status == TicketStatus.FAILED
    assert wt.failure_reason and "#9" in wt.failure_reason


@pytest.mark.asyncio
async def test_an_unfinished_blocker_keeps_the_ticket_waiting(monkeypatch):
    """`elif blocker.status != COMPLETED: continue` — 가드 삭제와 `!=`->`==` 가 둘 다 생존.

    지우면 **선행이 아직 도는 중인데 후속이 실행**된다.
    """
    wt = _Ticket(10, status=TicketStatus.WAITING, blocked_by=9)
    blocker = _Ticket(9, status=TicketStatus.PROCESSING)
    await _unblock(monkeypatch, wt, [[blocker]])
    assert wt.status == TicketStatus.WAITING


@pytest.mark.asyncio
async def test_a_deleted_blocker_unblocks_and_clears_the_dependency(monkeypatch):
    """`if not blocker:` — 뒤집기 변이가 생존했다. 지워진 선행이 티켓을 영구히 묶으면 안 된다."""
    wt = _Ticket(10, status=TicketStatus.WAITING, blocked_by=9)
    await _unblock(monkeypatch, wt, [[]])          # blocker 조회 결과 없음
    assert wt.status == TicketStatus.REGISTERED
    assert wt.blocked_by_ticket_id is None


@pytest.mark.asyncio
async def test_missing_required_inputs_keep_the_ticket_waiting(monkeypatch):
    """`if not inputs_ready: continue` — 가드 삭제와 뒤집기가 둘 다 생존했다.

    지우면 **자격증명 없이 실행**되고, 그건 조용히 실패하거나 잘못된 대상에 붙는다.
    """
    wt = _Ticket(10, status=TicketStatus.WAITING, required_inputs={"api_key": "x"})
    await _unblock(monkeypatch, wt, [], inputs_ready=False)
    assert wt.status == TicketStatus.WAITING


@pytest.mark.asyncio
async def test_ready_inputs_unblock_the_ticket(monkeypatch):
    """반대 방향 — 조건이 채워지면 반드시 풀려야 한다(안 그러면 영구 WAITING)."""
    wt = _Ticket(10, status=TicketStatus.WAITING, required_inputs={"api_key": "x"})
    await _unblock(monkeypatch, wt, [], inputs_ready=True)
    assert wt.status == TicketStatus.REGISTERED


# --- 조회 조건 자체 -------------------------------------------------------------

@pytest.mark.asyncio
async def test_each_query_selects_exactly_the_intended_rows(monkeypatch):
    """세 조회가 **무엇을 어떤 값과** 비교하는지 통째로 못박는다.

    ⚠️ 처음엔 이 세 줄을 *"목 세션이라 실제 DB 없이는 원리적으로 못 잡는다"* 고 적었는데
    **틀렸다.** 목이라도 `db.execute()` 에 넘어온 statement 객체는 잡히고, 거기서
    `whereclause` 를 렌더링하면 `==` 가 `!=` 로 뒤집힌 것이 DB 없이 보인다:

        tickets.status = :status_1     (정상)
        tickets.status != :status_1    (변이)

    PR #201 이 고친 `tests/test_evolution_immune.py` 가 정확히 이 패턴을 쓴다.
    "못 잡는다"고 적어두면 다음 사람이 시도조차 안 하므로 여기 근거를 남긴다.

    뒤집히면 무슨 일이 나는가: WAITING 조회가 `!=` 가 되면 **WAITING 아닌 티켓 전부**를
    해제 대상으로 훑고, REGISTERED 조회가 `!=` 가 되면 **이미 도는 티켓까지 다시 뽑는다.**
    """
    from app.core.config import settings
    ex = TicketExecutor()
    wt = _Ticket(10, status=TicketStatus.WAITING, blocked_by=9)
    blocker = _Ticket(9, status=TicketStatus.COMPLETED)
    session = _Session([[wt], [blocker], []])
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    with patch.object(ex, "get_available_slots", return_value=3),          patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())),          patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()),          patch.object(ex, "_spawn_ticket_processor"):
        await ex.process_pending_tickets()

    assert len(session.stmts) >= 3, f"조회가 3건 미만이다: {len(session.stmts)}"

    def _where(stmt):
        # ⚠️ `literal_binds` 가 핵심이다. 그냥 `str(whereclause)` 는 값이 바인드 파라미터로
        # 가려져 `tickets.status = :status_1` 로만 보인다 — 그러면 **무엇을 어떤 값과
        # 비교하는지**를 못 본다. 실측으로 `REGISTERED` 를 `WAITING` 으로 바꿔치기해도
        # 통과했다(실행기가 엉뚱한 상태의 티켓을 뽑게 되는 변경인데).
        return str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))

    # ⚠️ 모양이 아니라 **계약**을 단언한다. 예전 판은 `"!=" not in where` 였는데 두 가지가
    # 틀렸다: ① 값을 안 봐서 바꿔치기를 놓친다 ② 나중에 정당한 부등호가 하나 붙으면
    # **옳은 변경에서 테스트가 깨진다**(미래를 막는 단언).
    assert _where(session.stmts[0]) == "tickets.status = 'WAITING'"
    assert _where(session.stmts[1]) == "tickets.id = 9"
    assert _where(session.stmts[2]) == "tickets.status = 'REGISTERED'"
