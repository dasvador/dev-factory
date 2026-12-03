"""Tests for the conversational AI feature: parsing, prompt assembly,
ticket creation, and per-user ownership."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool
from unittest.mock import patch, AsyncMock, MagicMock

from app.models import Conversation, ConversationMessage, Ticket, TicketStatus
from app.services import conversation_service as cs
from app.services.claude_service import claude_service as _claude_svc
import app.api.conversations as conv_api
from fastapi import HTTPException


# ---------- pure parsing ----------

def test_text_delta_from_line():
    line = json.dumps({"type": "stream_event", "event": {"type": "content_block_delta",
                       "delta": {"type": "text_delta", "text": "Hi"}}})
    assert cs.text_delta_from_line(line) == "Hi"
    # non-text events / junk -> None
    assert cs.text_delta_from_line(json.dumps({"type": "system"})) is None
    assert cs.text_delta_from_line(json.dumps({"type": "stream_event", "event": {"type": "message_stop"}})) is None
    assert cs.text_delta_from_line("not json") is None


def test_parse_and_strip_ticket_action():
    text = '이대로 등록할게요.\n```ticket-action\n{"title": "다크모드", "description": "전역", "category": "bug"}\n```'
    action = cs.parse_ticket_action(text)
    assert action == {"title": "다크모드", "description": "전역", "category": "bug"}
    assert cs.strip_ticket_action(text) == "이대로 등록할게요."
    # no block / malformed / missing title -> None
    assert cs.parse_ticket_action("그냥 대화") is None
    assert cs.parse_ticket_action("```ticket-action\n{not json}\n```") is None
    assert cs.parse_ticket_action('```ticket-action\n{"description": "x"}\n```') is None


def test_assemble_prompt_includes_history_and_images():
    p = cs._assemble_prompt(
        "SYSTEM",
        [{"role": "user", "content": "안녕"}, {"role": "assistant", "content": "네"}],
        "다크모드 추가",
        [".imgs/a.png"],
    )
    assert "SYSTEM" in p and "안녕" in p and "다크모드 추가" in p and ".imgs/a.png" in p


def test_assemble_prompt_pins_answer_language_at_the_tail():
    # A long Japanese ask + Japanese source/RAG drowns out the system context's
    # language line, and the answer comes back in Japanese. The rule must sit at
    # the tail (last thing the model reads), after the user message.
    p = cs._assemble_prompt("SYSTEM", [], "調査指示書：全数調査。報告は韓国語で。", [])
    tail = p.split("[어시스턴트]")[-1]
    assert "보고 언어는 한국어" in tail
    assert "일본어" in tail  # names the failure mode explicitly
    assert tail.index("한국어") > 0 and "調査指示書" not in tail  # rule comes after the ask


# ---------- DB-backed: ticket creation + ownership ----------

@pytest_asyncio.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Conversation.__table__.create)
        await conn.run_sync(ConversationMessage.__table__.create)
        await conn.run_sync(Ticket.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.mark.asyncio
async def test_create_ticket_routes_through_structure_aware_pipeline(sm):
    # The chat's raw action is re-processed by the auto-register generator, so the
    # CREATED ticket reflects the generator's structured output (title/model), not
    # the thin raw action. (Ticket #2291: raw chat JSON lacked guardrails.)
    gen = AsyncMock(return_value=[{
        "title": "구조화된 제목",
        "description": "기존 구조 기반 구현 계획",
        "category": "spec",
        "recommended_model": "opus",
    }])
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", gen):
        out = await cs._create_ticket(7, {"title": "다크모드", "description": "전역 다크모드", "category": "spec"})
    assert isinstance(out, list) and len(out) == 1
    assert out[0]["title"] == "구조화된 제목"
    # generator received the chat's agreed spec as free_text
    assert "전역 다크모드" in gen.call_args.args[0]
    async with sm() as db:
        t = (await db.execute(select(Ticket).where(Ticket.id == out[0]["id"]))).scalars().first()
    assert t.project_id == 7 and t.status == TicketStatus.REGISTERED
    assert t.title == "구조화된 제목" and t.recommended_model == "opus"


@pytest.mark.asyncio
async def test_create_ticket_falls_back_to_raw_action_on_generation_failure(sm):
    # If the structured generator errors, a confirmed ticket must NOT be lost —
    # fall back to the raw chat action.
    boom = AsyncMock(side_effect=RuntimeError("CLI down"))
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", boom):
        out = await cs._create_ticket(7, {"title": "원본 제목", "description": "원본 설명", "category": "bug"})
    assert isinstance(out, list) and len(out) == 1 and out[0]["title"] == "원본 제목"
    async with sm() as db:
        t = (await db.execute(select(Ticket).where(Ticket.id == out[0]["id"]))).scalars().first()
    assert t.title == "원본 제목" and t.category.value == "bug" and t.status == TicketStatus.REGISTERED


@pytest.mark.asyncio
async def test_create_ticket_falls_back_when_generation_empty(sm):
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", AsyncMock(return_value=[])):
        out = await cs._create_ticket(7, {"title": "빈응답 제목", "description": "d", "category": "spec"})
    assert isinstance(out, list) and len(out) == 1 and out[0]["title"] == "빈응답 제목"


@pytest.mark.asyncio
async def test_create_ticket_appends_guardrails_for_code_tickets(sm):
    gen = AsyncMock(return_value=[{"title": "T", "description": "본문", "category": "spec",
                                   "recommended_model": "sonnet"}])
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", gen):
        out = await cs._create_ticket(7, {"title": "T", "description": "본문", "category": "spec"})
    async with sm() as db:
        t = (await db.execute(select(Ticket).where(Ticket.id == out[0]["id"]))).scalars().first()
    assert "구현 규율" in t.description
    assert "기존 기능·코드 재사용" in t.description and "발명 금지" in t.description


@pytest.mark.asyncio
async def test_create_ticket_skips_guardrails_for_db_operation(sm):
    gen = AsyncMock(return_value=[{"title": "데이터 정리", "description": "care_plans 행 삭제",
                                   "category": "db_operation", "recommended_model": "sonnet"}])
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(_claude_svc, "generate_tickets_from_prompt", gen):
        out = await cs._create_ticket(7, {"title": "데이터 정리", "description": "x", "category": "db_operation"})
    async with sm() as db:
        t = (await db.execute(select(Ticket).where(Ticket.id == out[0]["id"]))).scalars().first()
    assert t.category.value == "db_operation"
    assert "구현 규율" not in t.description  # data ops must not get code-discipline noise


@pytest.mark.asyncio
async def test_prepare_history_folds_old_turns_into_summary(sm):
    # Small window so the test stays tiny: keep 4 verbatim, fold 2 when >6.
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=None, title="t")
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id
        for i in range(8):  # ids 1..8
            db.add(ConversationMessage(conversation_id=cid, role=("user" if i % 2 == 0 else "assistant"), content=f"m{i+1}"))
        await db.commit()

    with patch.object(cs, "async_session_maker", sm), \
         patch.object(cs, "HISTORY_LIMIT", 4), patch.object(cs, "SUMMARIZE_BATCH", 2), \
         patch.object(cs, "_summarize", AsyncMock(return_value="SUMMARY")):
        # exclude id 8 (the "just-added" current user msg) -> rows = ids 1..7 (7 > 4+2 -> fold 2)
        summary, history = await cs.prepare_history(cid, exclude_msg_id=8)

    assert summary == "SUMMARY"
    assert len(history) == 5  # ids 3..7 kept verbatim
    assert history[0]["content"] == "m3"
    async with sm() as db:
        c = (await db.execute(select(Conversation).where(Conversation.id == cid))).scalars().first()
    assert c.summarized_upto_id == 2 and c.summary == "SUMMARY"


@pytest.mark.asyncio
async def test_prepare_history_keeps_turns_when_summary_fails(sm):
    # If summarization fails (_summarize returns the unchanged summary), the pointer
    # must NOT advance and the turns stay verbatim (no silent context loss).
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=None, title="t", summary="OLD", summarized_upto_id=0)
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id
        for i in range(8):  # ids 1..8
            db.add(ConversationMessage(conversation_id=cid, role="user", content=f"m{i+1}"))
        await db.commit()

    with patch.object(cs, "async_session_maker", sm), \
         patch.object(cs, "HISTORY_LIMIT", 4), patch.object(cs, "SUMMARIZE_BATCH", 2), \
         patch.object(cs, "_summarize", AsyncMock(return_value="OLD")):  # unchanged == failure
        summary, history = await cs.prepare_history(cid, exclude_msg_id=8)

    assert summary == "OLD"
    assert len(history) == 7  # nothing folded -> all of ids 1..7 kept verbatim
    async with sm() as db:
        c = (await db.execute(select(Conversation).where(Conversation.id == cid))).scalars().first()
    assert c.summarized_upto_id == 0  # pointer did NOT advance


@pytest.mark.asyncio
async def test_prepare_history_no_fold_when_short(sm):
    async with sm() as db:
        conv = Conversation(google_sub="u", project_id=None, title="t")
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
        cid = conv.id
        for i in range(3):
            db.add(ConversationMessage(conversation_id=cid, role="user", content=f"m{i+1}"))
        await db.commit()

    with patch.object(cs, "async_session_maker", sm), \
         patch.object(cs, "_summarize", AsyncMock(return_value="X")) as smock:
        summary, history = await cs.prepare_history(cid, exclude_msg_id=3)
    assert summary is None and len(history) == 2  # ids 1,2; no summary call
    smock.assert_not_called()


@pytest.mark.asyncio
async def test_owned_conversation_enforces_owner(sm):
    async with sm() as db:
        c = Conversation(google_sub="owner-sub", project_id=1, title="mine")
        db.add(c)
        await db.commit()
        await db.refresh(c)
        cid = c.id

    with patch.object(conv_api, "async_session_maker", sm):
        # owner OK
        conv = await conv_api._owned_conversation(cid, "owner-sub")
        assert conv.id == cid
        # different user -> 404 (don't leak existence)
        with pytest.raises(HTTPException) as ei:
            await conv_api._owned_conversation(cid, "other-sub")
        assert ei.value.status_code == 404
        # missing conversation -> 404
        with pytest.raises(HTTPException):
            await conv_api._owned_conversation(99999, "owner-sub")


# ---------- code mode: tool-use status, DB env, system context ----------

def test_tool_use_from_line():
    start = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_start", "index": 1,
        "content_block": {"type": "tool_use", "id": "x", "name": "Grep", "input": {}}}})
    assert cs.tool_use_from_line(start) == "Grep"
    # a text delta is not a tool_use
    delta = json.dumps({"type": "stream_event", "event": {"type": "content_block_delta",
                       "delta": {"type": "text_delta", "text": "hi"}}})
    assert cs.tool_use_from_line(delta) is None
    assert cs.tool_use_from_line("not json") is None


def test_build_db_env_web_with_dev_app():
    project = SimpleNamespace(id=80, project_type="web", dev_coolify_app_uuid="uuid-1")
    fake_cd = SimpleNamespace(ENV_CONFIG={"dev": {
        "DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "u", "DB_PASSWORD": "p"}})
    with patch.dict("sys.modules", {"app.services.cd_client_service": SimpleNamespace(CDClient=fake_cd)}):
        env = cs.build_db_env(project)
    assert env == {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "u",
                   "DB_PASSWORD": "p", "DB_NAME": "p80_db"}


def test_build_db_env_none_for_non_web_or_no_dev_app():
    # non-web -> None
    assert cs.build_db_env(SimpleNamespace(id=1, project_type="mobile", dev_coolify_app_uuid="x")) is None
    # web but no dev Coolify app -> None
    assert cs.build_db_env(SimpleNamespace(id=1, project_type="web", dev_coolify_app_uuid=None)) is None
    # missing project -> None
    assert cs.build_db_env(None) is None


@pytest.mark.asyncio
async def test_ensure_conversation_clone_reuse_and_refresh(tmp_path):
    cid = 4242
    project = SimpleNamespace(repository_url="https://github.com/x/y", repository_branch="main")

    def fake_clone(repo_url, target_dir, branch=None):
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        (Path(target_dir) / ".git").mkdir(exist_ok=True)
        return True

    from app.services.isolated_git_service import isolated_git_service
    cs._clone_refreshed_at.pop(cid, None)
    cs._clone_locks.pop(cid, None)

    with patch.object(cs, "_WORKSPACES_DIR", tmp_path), \
         patch.object(isolated_git_service, "_clone_repo", side_effect=fake_clone) as clone_mock, \
         patch.object(cs, "_git_pull_ff", MagicMock(return_value=True)) as pull_mock:
        # first call clones
        p1 = await cs.ensure_conversation_clone(cid, project)
        assert p1 and Path(p1, ".git").exists()
        assert clone_mock.call_count == 1
        # second call reuses (fresh) -> no re-clone, no pull
        p2 = await cs.ensure_conversation_clone(cid, project)
        assert p2 == p1 and clone_mock.call_count == 1 and pull_mock.call_count == 0
        # stale -> pulls, still no re-clone
        cs._clone_refreshed_at[cid] = 0
        p3 = await cs.ensure_conversation_clone(cid, project)
        assert p3 == p1 and clone_mock.call_count == 1 and pull_mock.call_count == 1

        # cleanup must run while _WORKSPACES_DIR is still patched to tmp_path
        cs.cleanup_conversation_clone(cid)
        assert not (tmp_path / f"chat_{cid}").exists()
        assert cid not in cs._clone_refreshed_at


@pytest.mark.asyncio
async def test_ensure_conversation_clone_failure_returns_none(tmp_path):
    cid = 4243
    project = SimpleNamespace(repository_url="https://github.com/x/y", repository_branch=None)
    from app.services.isolated_git_service import isolated_git_service
    cs._clone_refreshed_at.pop(cid, None)
    cs._clone_locks.pop(cid, None)
    with patch.object(cs, "_WORKSPACES_DIR", tmp_path), \
         patch.object(isolated_git_service, "_clone_repo", return_value=False):
        assert await cs.ensure_conversation_clone(cid, project) is None
    # partial dir cleaned up; no clone for a project with no repo
    assert not (tmp_path / f"chat_{cid}").exists()
    assert await cs.ensure_conversation_clone(cid, SimpleNamespace(repository_url=None)) is None


@pytest.mark.asyncio
async def test_system_context_code_mode_has_exploration_rules():
    # project_id=None keeps this pure (no DB); the role/exploration block is added
    # regardless and is the core behavioral change for code mode.
    ctx = await cs._build_system_context(None, code_mode=True)
    assert "탐색 규칙" in ctx and "Grep" in ctx and "읽기 전용" in ctx
    assert "ticket-action" in ctx  # ticket protocol still present
    # lightweight mode does NOT add the exploration rules
    ctx2 = await cs._build_system_context(None, code_mode=False)
    assert "탐색 규칙" not in ctx2


# ---------- keepalive during a silent (tool-using) code-mode turn ----------

def _fake_proc(script):
    """A fake claude CLI process. `script` is a list of (delay, line) — the delay is
    how long stdout stays silent before that line appears. b"" ends the stream.

    Like a real StreamReader, a readline() cancelled by wait_for() must NOT consume
    the line: the arrival deadline is kept, so the next readline() still returns it.
    """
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
    proc.stdin = SimpleNamespace(
        write=lambda b: None,
        drain=AsyncMock(),
        close=lambda: None,
    )
    proc.wait = AsyncMock(return_value=0)
    proc.kill = lambda: None
    return proc


@pytest.mark.asyncio
async def test_stream_turn_beats_while_tool_use_is_silent():
    """Code mode goes silent for minutes while Claude greps/reads. Without bytes on
    the wire the browser's SSE connection is dropped as idle (~60s at the proxy),
    which surfaced as '대화 처리 중 오류가 발생했습니다'. The turn must keep beating."""
    tool_line = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_start",
        "content_block": {"type": "tool_use", "name": "Grep"}}}).encode()
    text_line = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": "답"}}}).encode()
    # tool starts, then 0.3s of total silence (longer than 3 beats), then text.
    script = [(0.0, tool_line), (0.3, text_line)]

    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))):
        async for ev in cs.stream_turn(project_id=None, history=[], user_text="q",
                                       image_rel_paths=[], cwd=".", code_mode=True):
            events.append(ev)

    kinds = [e["type"] for e in events]
    assert "ping" in kinds, "no keepalive emitted during silent tool use"
    # progress line names the running tool and keeps refreshing while it is silent
    statuses = [e["message"] for e in events if e["type"] == "status"]
    assert statuses and statuses[0].startswith("코드 검색 중…")
    assert len(statuses) >= 2, "progress line was not refreshed during the silence"
    # the turn still completes normally
    assert kinds[-1] == "done"
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "답"


@pytest.mark.asyncio
async def test_stream_turn_gives_up_after_full_silence_budget():
    """The beat must not mask a genuinely hung CLI: once the silence budget is
    exhausted with zero stdout, the turn is killed with an error (as before)."""
    script = [(5.0, b"never reached")]
    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.02), \
         patch.object(cs, "_SILENCE_TIMEOUT", 0.1), \
         patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))):
        async for ev in cs.stream_turn(project_id=None, history=[], user_text="q",
                                       image_rel_paths=[], cwd=".", code_mode=False):
            events.append(ev)
            if len(events) > 200:
                break

    errors = [e for e in events if e["type"] == "error"]
    assert errors and "지연" in errors[0]["message"]


@pytest.mark.asyncio
async def test_sse_route_writes_keepalive_bytes(sm):
    """The service's ping must reach the wire as an SSE comment frame — that is the
    byte that stops the browser connection going idle. It carries no client event."""
    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware
    from starlette.testclient import TestClient

    async with sm() as db:
        c = Conversation(google_sub="owner-sub", project_id=None, title="t")
        db.add(c)
        await db.commit()
        await db.refresh(c)
        cid = c.id

    async def fake_turn(**kwargs):
        yield {"type": "status", "message": "코드 검색 중… (1분 20초)"}
        yield {"type": "ping"}
        yield {"type": "delta", "text": "답"}
        yield {"type": "done", "content": "답"}

    app = FastAPI()
    app.include_router(conv_api.router)
    app.add_middleware(SessionMiddleware, secret_key="test")

    with patch.object(conv_api, "async_session_maker", sm), \
         patch.object(cs, "async_session_maker", sm), \
         patch.object(conv_api, "current_user_sub", lambda request: "owner-sub"), \
         patch.object(conv_api.conversation_service, "stream_turn", fake_turn):
        client = TestClient(app)
        r = client.post(f"/api/conversations/{cid}/messages",
                        data={"text": "q", "code_mode": "false", "save_to_kb": "false"})
    assert r.status_code == 200
    body = r.text
    assert ": ping\n\n" in body                      # keepalive on the wire
    assert '"type": "delta"' in body and "답" in body  # the reply still streams
    # the keepalive is a comment frame: it produces no data: line of its own
    assert '"type": "ping"' not in body


@pytest.mark.asyncio
async def test_stream_turn_beats_while_stdout_is_busy_but_nothing_reaches_the_client():
    """The bug the first keepalive missed: the CLI is NOT silent during tool use — it
    pours out tool_result / thinking lines we don't forward. stdout looks busy, the
    browser still sees zero bytes, and the connection is dropped. Beat on the age of
    the last EMIT, not the last stdout line."""
    noise = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta",
        "delta": {"type": "thinking_delta", "thinking": "…"}}}).encode()
    text_line = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": "답"}}}).encode()
    # 40 non-forwarded lines, one every 10ms: stdout never goes quiet for a beat.
    script = [(0.01, noise) for _ in range(40)] + [(0.01, text_line)]

    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), \
         patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))):
        async for ev in cs.stream_turn(project_id=None, history=[], user_text="q",
                                       image_rel_paths=[], cwd=".", code_mode=True):
            events.append(ev)

    kinds = [e["type"] for e in events]
    assert "ping" in kinds, "busy stdout starved the client of keepalive bytes"
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "답"
    assert kinds[-1] == "done"


@pytest.mark.asyncio
async def test_stream_turn_does_not_beat_while_text_is_flowing():
    """A beat is only for dead air. While deltas flow they are the keepalive."""
    text_line = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": "x"}}}).encode()
    script = [(0.001, text_line) for _ in range(20)]

    events = []
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.5), \
         patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))):
        async for ev in cs.stream_turn(project_id=None, history=[], user_text="q",
                                       image_rel_paths=[], cwd=".", code_mode=True):
            events.append(ev)

    assert "ping" not in [e["type"] for e in events]
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "x" * 20


# ---------- turn discipline: the model must not answer for the user ----------
# Measured on alpha (conv 26 msg #322, conv 26 msg #262): the flat
# "[사용자] … [어시스턴트] …" transcript invites the model to keep going past its own
# turn, invent "[사용자] ㅇㅇ" and register off a confirmation nobody gave
# (tickets #2939 / #3039 / #3040).

def _delta(text):
    return json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}}).encode()


def test_turn_guard_cuts_at_a_fabricated_user_turn():
    g = cs.TurnGuard()
    out = g.feed("이 내용으로 티켓 등록할까요?\n\n[사용자]\n응\n\n이대로 등록할게요.")
    assert g.hit
    assert out == "이 내용으로 티켓 등록할까요?"
    assert g.flush() == ""            # everything after the marker is dropped
    assert g.feed("더 나올 텍스트") == ""  # and the guard stays closed


def test_turn_guard_survives_a_marker_split_across_deltas():
    """Deltas arrive token by token: the marker is never in one chunk."""
    g = cs.TurnGuard()
    parts = ["등록할까요?", "\n", "\n[", "사용", "자]", "\n", "ㅇㅇ"]
    out = "".join(g.feed(p) for p in parts) + g.flush()
    assert g.hit and out == "등록할까요?"


def test_turn_guard_passes_normal_text_through_unchanged():
    g = cs.TurnGuard()
    text = ("배열 인덱싱은 `arr[0]`으로 하고,\n"
            "표 안의 [사용자] 같은 대괄호 표기는 문장 중간이라 턴 표시가 아닙니다.\n"
            "끝.")
    out = "".join(g.feed(c) for c in text) + g.flush()   # one char at a time
    assert not g.hit and out == text


@pytest.mark.asyncio
async def test_stream_turn_drops_a_ticket_action_written_after_a_fake_user_turn():
    """The exact #3039 shape: question -> fabricated '[사용자] ㅇㅇ' -> ticket-action.
    Nothing after the fabricated turn may reach the user or create a ticket."""
    script = [(0.0, _delta("이대로 티켓 등록할까요?\n\n[사용자]\nㅇㅇ\n\n")),
              (0.0, _delta('```ticket-action\n{"title": "T", "description": "D"}\n```'))]
    events = []
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))), \
         patch.object(cs, "_create_ticket", AsyncMock(return_value=[{"id": 1, "title": "T"}])) as mk:
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="정렬 좀 맞춰줘",
                                       image_rel_paths=[], cwd="."):
            events.append(ev)
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "이대로 티켓 등록할까요?"
    assert not mk.called, "registered off a confirmation the user never gave"
    assert "ticket" not in [e["type"] for e in events]


# ---------- registration requires a human go-ahead ----------

def test_user_confirmation_detection():
    for yes in ["응", "ㅇㅇ", "네", "엉 해줘", "오키오킹", "ok", "응@", "이대로 등록해줘",
                "ㅇㅇ 티켓 최종본 정리해줘 등록까지 해줘", "티켓 올려줘"]:
        assert cs.user_confirmed_ticket(yes), yes
    for no in ["네이버 로그인이 안돼", "아니 하지마", "예산 항목 추가 화면이 이상해",
               "응 3041에서 얘기했던 폰트사이즈 빼고는 나머지 값은 기존대로 돌려줘", ""]:
        assert not cs.user_confirmed_ticket(no), no


def test_asking_and_registering_in_one_turn_is_premature():
    asked = "정렬을 맞추는 방향입니다.\n\n이 내용으로 티켓 등록할까요?"
    assert cs.ticket_action_is_premature(asked, "이런식으로 얼라인이 안맞아")
    # the same turn is fine once the user has said go
    assert not cs.ticket_action_is_premature(asked, "ㅇㅇ")
    # and a turn that merely closes with an unrelated question is not blocked
    assert not cs.ticket_action_is_premature(
        "이대로 티켓을 등록할게요. 더 필요한 게 있을까요?", "고쳐줘")


@pytest.mark.asyncio
async def test_stream_turn_blocks_a_premature_ticket_and_says_so():
    script = [(0.0, _delta('이 내용으로 티켓 등록할까요?\n```ticket-action\n{"title": "T"}\n```'))]
    events = []
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))), \
         patch.object(cs, "_create_ticket", AsyncMock(return_value=[{"id": 1, "title": "T"}])) as mk:
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="정렬 좀 봐줘",
                                       image_rel_paths=[], cwd="."):
            events.append(ev)
    assert not mk.called
    notices = [e["message"] for e in events if e["type"] == "notice"]
    assert notices and "등록하지 않았습니다" in notices[0]
    # the note is persisted with the message, so a reload still tells the truth
    assert "등록하지 않았습니다" in [e for e in events if e["type"] == "done"][0]["content"]


@pytest.mark.asyncio
async def test_stream_turn_registers_when_the_user_confirmed():
    script = [(0.0, _delta('이대로 티켓을 등록할게요.\n```ticket-action\n{"title": "T"}\n```'))]
    events = []
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_fake_proc(script))), \
         patch.object(cs, "_create_ticket", AsyncMock(return_value=[{"id": 9, "title": "T"}])) as mk:
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="ㅇㅇ",
                                       image_rel_paths=[], cwd="."):
            events.append(ev)
    assert mk.called
    assert [e for e in events if e["type"] == "ticket"][0]["ticket_id"] == 9


# ---------- chat is read-only ----------

def test_cli_args_deny_the_edit_tools():
    """A code-mode turn edited PatientList.tsx and reported '수정했습니다' — work that
    reaches no repo and no ticket (conv 28). Write stays allowed (deliverable output
    files), and 'MultiEdit' is not a tool this CLI knows — passing it only warns."""
    args = cs._CLAUDE_BASE_ARGS
    i = args.index("--disallowedTools")
    denied = args[i + 1]
    assert "Edit" in denied and "Write" not in denied and "MultiEdit" not in denied


def test_revert_tracked_changes_undoes_edits_but_keeps_new_files(tmp_path, monkeypatch):
    import subprocess as sp
    monkeypatch.setattr(cs, "_WORKSPACES_DIR", tmp_path)  # scope belt: see _is_chat_clone
    repo = tmp_path / "chat_1" / "main"
    repo.mkdir(parents=True)
    sp.run(["git", "init", "-q"], cwd=repo, check=True)
    sp.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    sp.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.tsx").write_text("original\n")
    sp.run(["git", "add", "-A"], cwd=repo, check=True)
    sp.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

    (repo / "a.tsx").write_text("model edit\n")     # tracked file mutated
    (repo / "out.csv").write_text("deliverable\n")  # new file (output capture)

    touched = cs._revert_tracked_changes(str(repo))
    assert touched == ["a.tsx"]
    assert (repo / "a.tsx").read_text() == "original\n"
    assert (repo / "out.csv").exists()
    assert cs._revert_tracked_changes(str(repo)) == []   # clean tree -> nothing to do


def test_revert_refuses_any_directory_outside_the_workspaces_root(tmp_path, monkeypatch):
    """`git checkout -- .` is destructive: it must only ever be aimed at a chat clone.
    A stream_turn call with cwd='.' (as tests do) once wiped the factory checkout."""
    monkeypatch.setattr(cs, "_WORKSPACES_DIR", tmp_path / "workspaces")
    elsewhere = tmp_path / "some_repo"
    elsewhere.mkdir()
    assert cs._revert_tracked_changes(str(elsewhere)) == []
    assert not cs._is_chat_clone(".")


@pytest.mark.asyncio
async def test_prompts_carry_the_turn_and_confirmation_rules():
    ctx = (await cs._build_system_context(None, code_mode=True)).replace("**", "")
    assert "묻고 동시에 등록하지 마세요" in ctx
    assert "소스 코드를 직접 고칠 수 없습니다" in ctx
    p = cs._assemble_prompt("SYS", [], "q", []).replace("**", "")
    assert "턴 하나만" in p and "지어내지 마세요" in p
