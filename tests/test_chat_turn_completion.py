"""대화하기 턴이 '끝까지 도달하는가' — 하트비트 · 방패 · 끊긴 턴 착지.

기존 `test_conversation.py` 는 CLI 가 도는 동안의 하트비트를 이미 고정한다. 여기서
지키는 것은 그 **뒤** 구간이다. 2026-08-25 실측(대화 35 / 프로젝트 93): CLI 는 40초에
답을 끝내고 ticket-action 까지 냈는데, 이어지는 티켓 생성이 무음이라 60초 경계에서
연결이 끊겼고 — 완성된 티켓 JSON 이 통째로 버려졌다. 그날 14턴 중 7턴이 이 모양으로
죽었다(티켓을 거의 등록하지 않는 대화 33 은 같은 기간 1~5%).

그래서 계약은 셋이다.
  1) CLI 이후 구간에서도 바이트가 나간다.
  2) 클라이언트가 사라져도 **진행 중이던 작업은 죽지 않는다**(shield).
  3) 그렇게 끝난 턴은 DB 에 착지한다 — 새로고침하면 답변과 티켓 카드가 보인다.
"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Conversation, ConversationMessage, Project, Ticket
from app.services import conversation_service as cs
import app.api.conversations as conv_api
from app.services.claude_service import claude_service as _claude_svc


@pytest_asyncio.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Conversation.__table__.create)
        await conn.run_sync(ConversationMessage.__table__.create)
        await conn.run_sync(Ticket.__table__.create)
        await conn.run_sync(Project.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


def _fake_proc(script):
    """A CLI whose stdout replays `script` = [(delay_before_line, bytes), ...]."""
    class _Stdout:
        def __init__(self):
            self._i = 0
            self._ready_at = None

        async def readline(self):
            if self._i >= len(script):
                return b""
            delay, line = script[self._i]
            if self._ready_at is None:
                self._ready_at = time.monotonic() + delay
            while True:
                remaining = self._ready_at - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(remaining)
            self._i += 1
            self._ready_at = None
            return line

    proc = SimpleNamespace(stdout=_Stdout(), returncode=0)
    proc.stdin = SimpleNamespace(write=lambda b: None, drain=AsyncMock(), close=lambda: None)
    proc.wait = AsyncMock(return_value=0)
    proc.kill = lambda: None
    return proc


def _text_line(text):
    return json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": text}}}).encode()


# ---------- 1) beats_until: 느린 작업 동안 바이트가 나간다 ----------

@pytest.mark.asyncio
async def test_beats_until_emits_keepalive_while_work_runs():
    async def work():
        await asyncio.sleep(0.25)
        return "ok"

    task = asyncio.ensure_future(work())
    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05):
        async for ev in cs.beats_until(task, "티켓을 구조화해 등록하는 중", time.monotonic()):
            events.append(ev)

    kinds = [e["type"] for e in events]
    assert "ping" in kinds, "느린 작업 구간에서 keepalive 가 하나도 안 나갔다"
    statuses = [e["message"] for e in events if e["type"] == "status"]
    assert statuses and statuses[0].startswith("티켓을 구조화해 등록하는 중…")
    assert len(statuses) >= 2, "경과 표시가 갱신되지 않았다"
    assert task.result() == "ok"


@pytest.mark.asyncio
async def test_beats_until_is_silent_when_work_is_already_fast():
    # 27초짜리 정상 생성까지 진행 표시로 시끄러워질 이유는 없다.
    async def quick():
        return "ok"

    task = asyncio.ensure_future(quick())
    await asyncio.sleep(0)  # let it settle
    events = [ev async for ev in cs.beats_until(task, "l", time.monotonic())]
    assert events == []


# ---------- 2) shield: 브라우저가 사라져도 작업은 죽지 않는다 ----------

@pytest.mark.asyncio
async def test_beats_until_does_not_abort_work_when_the_consumer_is_cancelled():
    """이게 이 PR 의 핵심 계약이다.

    프록시가 idle SSE 를 끊으면 Starlette 이 스트림 태스크를 취소한다. 그 취소가
    티켓 생성까지 데려가면, 다 만들어진 티켓이 사라진다 — 2026-08-25 10:58 턴이
    정확히 그랬다(생성 CLI 는 10:59:55 에 티켓 JSON 을 완성했는데 티켓은 0건).
    """
    state = {}

    async def work():
        try:
            await asyncio.sleep(0.3)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        state["finished"] = True
        return "ticket"

    task = cs.detach(work())

    async def consumer():
        async for _ in cs.beats_until(task, "l", time.monotonic()):
            pass

    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05):
        c = asyncio.ensure_future(consumer())
        await asyncio.sleep(0.12)   # 몇 번 beat 한 뒤
        c.cancel()                  # 브라우저가 사라진다
        with pytest.raises(asyncio.CancelledError):
            await c
        assert not task.done(), "소비자가 사라지자 진행 중이던 작업까지 취소됐다"
        assert await task == "ticket"

    assert state.get("finished") is True and "cancelled" not in state


# ---------- 3) stream_turn: 티켓 생성 구간이 무음이 아니다 ----------

@pytest.mark.asyncio
async def test_stream_turn_beats_while_the_ticket_is_being_generated():
    action = ('등록할게요.\n```ticket-action\n'
              '{"title": "T", "description": "D", "category": "spec"}\n```')

    async def slow_create(*a, **kw):
        await asyncio.sleep(0.25)
        return [{"id": 42, "title": "구조화된 제목"}]

    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(cs, "_create_ticket", slow_create), \
         patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context",
               AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_fake_proc([(0.0, _text_line(action))]))):
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="ㅇㅇ",
                                       image_rel_paths=[], cwd=".", code_mode=False):
            events.append(ev)

    kinds = [e["type"] for e in events]
    assert "_ticket_task" in kinds, "티켓 생성 태스크가 라우트로 넘겨지지 않았다"
    lo, hi = kinds.index("_ticket_task"), kinds.index("ticket")
    assert "ping" in kinds[lo:hi], "티켓 생성 구간이 여전히 무음이다"
    assert any(e["type"] == "status" and "티켓을 구조화해" in e["message"]
               for e in events[lo:hi]), "생성 중 경과가 표시되지 않았다"
    assert events[hi]["ticket_id"] == 42
    assert kinds[-1] == "done"


@pytest.mark.asyncio
async def test_stream_turn_beats_before_the_cli_even_starts():
    """프롤로그도 무음이면 안 된다.

    RAG 리트리벌(임베딩 + haiku 판정) · 티켓 조회 · 시스템 컨텍스트 조립(라이브 DB
    introspect, `gh api`)이 전부 CLI 가 뜨기 전에 돈다. 여기서 끊기면 사용자는 답변을
    한 글자도 못 본 채 실패를 본다 — 가장 오류처럼 보이는 자리다.
    """
    async def slow_ctx(*a, **kw):
        await asyncio.sleep(0.25)
        return "SYS"

    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", slow_ctx), \
         patch("app.services.rag_retrieval_service.retrieve_for_context",
               AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_fake_proc([(0.0, _text_line("답"))]))):
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="q",
                                       image_rel_paths=[], cwd=".", code_mode=False):
            events.append(ev)

    kinds = [e["type"] for e in events]
    first_delta = kinds.index("delta")
    assert "ping" in kinds[:first_delta], "CLI 가 뜨기 전 구간이 무음이다"
    assert any(e["type"] == "status" and "질문을 이해하는 중" in e["message"]
               for e in events[:first_delta]), "준비 중이라는 표시가 없다"
    assert kinds[-1] == "done"


@pytest.mark.asyncio
async def test_stream_turn_beats_while_capturing_outputs_and_reverting():
    """CLI 이후 구간은 티켓 생성만이 아니다.

    산출물 캡처(`git status`/`ls-files`)와 읽기전용 revert(`git checkout -- .`)도
    큰 클론에서는 느리고, 둘 다 답변이 다 나온 뒤라 사용자는 이미 기다리는 중이다.
    beat 를 떨어뜨리면 여기서 그대로 끊긴다.
    """
    def slow_capture(*a, **kw):
        time.sleep(0.2)
        return []

    def slow_revert(*a, **kw):
        time.sleep(0.2)
        return []

    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(cs, "capture_conversation_outputs", slow_capture), \
         patch.object(cs, "_revert_tracked_changes", slow_revert), \
         patch.object(cs, "_list_untracked", lambda *a, **kw: set()), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch.object(asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_fake_proc([(0.0, _text_line("답"))]))):
        async for ev in cs.stream_turn(project_id=None, history=[], user_text="q",
                                       image_rel_paths=[], cwd=".", code_mode=True,
                                       conversation_id=1):
            events.append(ev)

    kinds = [e["type"] for e in events]
    after = kinds[kinds.index("delta") + 1:]     # 답변이 끝난 뒤 구간
    assert after.count("ping") >= 2, "캡처·revert 두 구간 중 한 곳이라도 무음이다"
    labels = " ".join(e["message"] for e in events if e["type"] == "status")
    assert "산출물 정리 중" in labels and "작업 공간 정리 중" in labels
    assert kinds[-1] == "done"


# ---------- 3-1) 라우트: 스트림이 열리기 직전 두 구간(각 120초) ----------

def _route_app():
    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware
    app = FastAPI()
    app.include_router(conv_api.router)
    app.add_middleware(SessionMiddleware, secret_key="test")
    return app


async def _fake_turn(**kwargs):
    yield {"type": "delta", "text": "답"}
    yield {"type": "done", "content": "답"}


@pytest.mark.asyncio
async def test_route_beats_while_preparing_history(sm):
    """`prepare_history` 는 요약 CLI(120s)를 부를 수 있고, 대화 33은 953 메시지라
    매 턴 부른다. 예전엔 status 문구 한 줄만 있었는데 문구로는 프록시를 못 막는다."""
    from starlette.testclient import TestClient

    async with sm() as db:
        c = Conversation(google_sub="owner-sub", project_id=None, title="t")
        db.add(c)
        await db.commit()
        await db.refresh(c)
        cid = c.id

    async def slow_history(*a, **kw):
        await asyncio.sleep(0.2)
        return None, []

    with patch.object(conv_api, "async_session_maker", sm), \
         patch.object(cs, "async_session_maker", sm), \
         patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(conv_api, "current_user_sub", lambda request: "owner-sub"), \
         patch.object(conv_api.conversation_service, "prepare_history", slow_history), \
         patch.object(conv_api.conversation_service, "stream_turn", _fake_turn):
        r = TestClient(_route_app()).post(
            f"/api/conversations/{cid}/messages",
            data={"text": "q", "code_mode": "false", "save_to_kb": "false"})

    assert r.status_code == 200
    assert ": ping\n\n" in r.text, "맥락 정리 구간이 무음이다"
    assert "대화 맥락을 정리하는 중" in r.text


@pytest.mark.asyncio
async def test_route_beats_while_cloning_the_repo(sm):
    """클론/`git pull --ff-only` 는 120s 타임아웃짜리 pre-CLI 최장 구간이다."""
    from starlette.testclient import TestClient

    async with sm() as db:
        c = Conversation(google_sub="owner-sub", project_id=1, title="t")
        db.add(c)
        await db.commit()
        await db.refresh(c)
        cid = c.id

    async def slow_clone(*a, **kw):
        await asyncio.sleep(0.2)
        return None            # 클론 실패 → lightweight 폴백(기존 계약)

    with patch.object(conv_api, "async_session_maker", sm), \
         patch.object(cs, "async_session_maker", sm), \
         patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(conv_api, "current_user_sub", lambda request: "owner-sub"), \
         patch.object(conv_api.conversation_service, "prepare_history",
                      AsyncMock(return_value=(None, []))), \
         patch.object(conv_api.conversation_service, "ensure_conversation_clone", slow_clone), \
         patch.object(conv_api.conversation_service, "stream_turn", _fake_turn):
        r = TestClient(_route_app()).post(
            f"/api/conversations/{cid}/messages",
            data={"text": "q", "code_mode": "true", "save_to_kb": "false"})

    assert r.status_code == 200
    assert ": ping\n\n" in r.text, "저장소를 가져오는 구간이 무음이다"
    assert "저장소를 가져오는 중" in r.text


# ---------- 4) 상한을 넘긴 생성은 원문으로 등록하고, 그 사실을 말한다 ----------

@pytest.mark.asyncio
async def test_create_ticket_falls_back_with_a_notice_when_generation_overruns(sm):
    """생성 phase 의 워치독은 600초 — 사람이 채팅창을 보고 있는 시간이 아니다.

    2026-08-25 의 두 턴은 생성 CLI 가 아무 출력도 내지 않았다. 상한이 없으면 그런
    턴은 10분을 기다렸다가 결국 아무것도 못 얻는다. 상한을 넘기면 합의된 원문으로
    등록하되, 구조 보정이 빠졌다는 것을 사용자에게 알려야 한다(조용히 낮은 품질의
    티켓을 주는 것은 이 PR 이 없애려는 '조용한 실패'와 같은 병이다).
    """
    async def hang(*a, **kw):
        await asyncio.sleep(5)

    notices = []
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(cs, "CHAT_TICKET_GEN_TIMEOUT", 0.05), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", hang):
        out = await cs._create_ticket(
            7, {"title": "원본 제목", "description": "원본 본문", "category": "spec"},
            notices=notices,
        )

    assert len(out) == 1 and out[0]["title"] == "원본 제목"
    assert notices and "초를 넘겨" in notices[0]
    assert "확인해 주세요" in notices[0]


@pytest.mark.asyncio
async def test_create_ticket_stays_quiet_on_the_happy_path(sm):
    gen = AsyncMock(return_value=[{"title": "구조화된 제목", "description": "d",
                                   "category": "spec", "recommended_model": "opus"}])
    notices = []
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", gen):
        out = await cs._create_ticket(7, {"title": "T", "description": "D"}, notices=notices)
    assert out and out[0]["title"] == "구조화된 제목"
    assert notices == [], "정상 등록인데 경고를 붙였다"


# ---------- 5) 끊긴 턴이 DB 에 착지한다 ----------

@pytest.mark.asyncio
async def test_finish_interrupted_turn_lands_answer_and_ticket(sm):
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=7, title="t")
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id

    async def gen():
        await asyncio.sleep(0.05)   # 연결이 끊긴 뒤에도 계속 돌던 생성
        return [{"id": 77, "title": "구조화된 제목"}]

    task = asyncio.ensure_future(gen())
    with patch.object(cs, "async_session_maker", sm):
        await cs.finish_interrupted_turn(cid, "답변 본문", ticket_task=task)
        async with sm() as db:
            rows = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == cid))).scalars().all()

    assert len(rows) == 1
    assert "답변 본문" in rows[0].content
    assert "연결이 끊겨" in rows[0].content, "사용자에게 무슨 일이 있었는지 안 알렸다"
    assert rows[0].tool_event["ticket_id"] == 77
    assert rows[0].tool_event["interrupted"] is True


@pytest.mark.asyncio
async def test_finish_interrupted_turn_is_idempotent_when_the_turn_already_landed(sm):
    """정상 경로가 이미 저장했으면 두 번 쓰지 않는다.

    취소가 `done` 의 저장 **직후·yield 직전**에 떨어지면 라우트의 saved 플래그가
    서지 않은 채 이 경로로 온다. 판별식은 프런트가 쓰는 것과 같다 — 사용자 메시지가
    항상 먼저 저장되므로 "마지막 메시지가 assistant 인가" 하나면 된다.
    """
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=7, title="t")
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id
        db.add(ConversationMessage(conversation_id=cid, role="user", content="q"))
        db.add(ConversationMessage(conversation_id=cid, role="assistant", content="이미 저장된 답변"))
        await db.commit()

    async with sm() as db:
        umsg = (await db.execute(select(ConversationMessage).where(
            ConversationMessage.conversation_id == cid,
            ConversationMessage.role == "user"))).scalars().first()

    with patch.object(cs, "async_session_maker", sm):
        await cs.finish_interrupted_turn(cid, "중복 저장될 뻔한 답변", after_msg_id=umsg.id)
        async with sm() as db:
            rows = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == cid))).scalars().all()

    assert len(rows) == 2, "같은 턴의 어시스턴트 메시지가 두 개가 됐다"
    assert not any("중복 저장될 뻔한" in (r.content or "") for r in rows)


@pytest.mark.asyncio
async def test_interrupted_turn_still_lands_when_a_resent_turn_finished_first(sm):
    """⚠️ 멱등 검사가 유실 경로가 되면 안 된다 (리뷰 R1).

    턴 A 가 끊긴 뒤 티켓 생성을 최대 300초 기다리는 사이, 사용자가 재전송한 턴 B 가
    먼저 끝날 수 있다. 판별을 "대화의 마지막 메시지가 assistant 인가" 로 하면 그때
    참이 되어 **A 를 통째로 건너뛴다** — 답변은 사라지고 A 가 만든 티켓은 대화 어디에도
    안 보이는 고아가 된다. `id > after_msg_id AND role == assistant` 로도 못 막는다
    (B 의 답변이 그 조건을 만족한다). 판별은 **바로 다음 한 건**이어야 한다.
    """
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=7, title="t")
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id
        a_user = ConversationMessage(conversation_id=cid, role="user", content="A 질문")
        db.add(a_user)
        await db.commit()
        await db.refresh(a_user)
        # 재전송한 턴 B 가 먼저 완주한다
        db.add(ConversationMessage(conversation_id=cid, role="user", content="B 질문"))
        db.add(ConversationMessage(conversation_id=cid, role="assistant", content="B 답변"))
        await db.commit()

    async def gen():
        return [{"id": 999, "title": "A 가 만든 티켓"}]

    with patch.object(cs, "async_session_maker", sm):
        await cs.finish_interrupted_turn(cid, "A 답변", ticket_task=asyncio.ensure_future(gen()),
                                         after_msg_id=a_user.id)
        async with sm() as db:
            rows = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == cid)
                .order_by(ConversationMessage.id))).scalars().all()

    landed = [r for r in rows if "A 답변" in (r.content or "")]
    assert landed, "재전송한 턴이 먼저 끝났다고 끊긴 턴의 답변을 버렸다"
    assert landed[0].tool_event["ticket_id"] == 999, "티켓 #999 가 고아가 됐다"


@pytest.mark.asyncio
async def test_finish_interrupted_turn_saves_the_answer_even_if_the_ticket_fails(sm):
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=7, title="t")
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id

    async def boom():
        raise RuntimeError("generation died")

    task = asyncio.ensure_future(boom())
    with patch.object(cs, "async_session_maker", sm):
        await cs.finish_interrupted_turn(cid, "답변 본문", ticket_task=task)
        async with sm() as db:
            rows = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == cid))).scalars().all()

    assert len(rows) == 1 and "답변 본문" in rows[0].content
    assert "ticket_id" not in rows[0].tool_event
