"""Conversational AI chat API (pilot).

Private per logged-in Google user (filtered by `google_sub`). Multi-turn,
with streaming assistant replies over SSE and optional ticket creation from
the conversation. Backed by the `claude` CLI (see conversation_service).
"""

import asyncio
import json
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy import select

from app.api.auth import current_user_sub
from app.models import async_session_maker, Conversation, ConversationMessage, Project
from app.services import conversation_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/conversations", tags=["conversations"])

ATTACH_ROOT = Path("conversation_attachments")
OUTPUTS_ROOT = Path("conversation_outputs")  # code_mode deliverable files (downloads)
MAX_FILES = 5
MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB


def _safe_name(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_", (name or "file").strip()) or "file"
    return base[:120]


async def _owned_conversation(cid: int, sub: str) -> Conversation:
    """Load a conversation and enforce ownership, else 404 (don't leak existence)."""
    async with async_session_maker() as db:
        conv = (await db.execute(select(Conversation).where(Conversation.id == cid))).scalars().first()
    if conv is None or conv.google_sub != sub:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


@router.get("/")
async def list_conversations(request: Request):
    sub = current_user_sub(request)
    async with async_session_maker() as db:
        rows = (await db.execute(
            select(Conversation).where(Conversation.google_sub == sub).order_by(Conversation.updated_time.desc())
        )).scalars().all()
    return [
        {"id": c.id, "title": c.title, "project_id": c.project_id,
         "updated_time": c.updated_time.isoformat() if c.updated_time else None}
        for c in rows
    ]


@router.post("/")
async def create_conversation(request: Request):
    sub = current_user_sub(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    project_id = body.get("project_id")
    async with async_session_maker() as db:
        conv = Conversation(google_sub=sub, project_id=project_id, title=None)
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
    return {"id": conv.id, "title": conv.title, "project_id": conv.project_id}


@router.get("/{cid}")
async def get_conversation(cid: int, request: Request):
    sub = current_user_sub(request)
    conv = await _owned_conversation(cid, sub)
    async with async_session_maker() as db:
        msgs = (await db.execute(
            select(ConversationMessage).where(ConversationMessage.conversation_id == cid).order_by(ConversationMessage.id)
        )).scalars().all()
    return {
        "id": conv.id, "title": conv.title, "project_id": conv.project_id,
        "messages": [
            {"id": m.id, "role": m.role, "content": m.content,
             "attachments": m.attachments, "tool_event": m.tool_event,
             "rag_sources": m.rag_sources, "output_files": m.output_files,
             "created_time": m.created_time.isoformat() if m.created_time else None}
            for m in msgs
        ],
    }


@router.delete("/{cid}")
async def delete_conversation(cid: int, request: Request):
    sub = current_user_sub(request)
    await _owned_conversation(cid, sub)
    async with async_session_maker() as db:
        await db.execute(ConversationMessage.__table__.delete().where(ConversationMessage.conversation_id == cid))
        await db.execute(Conversation.__table__.delete().where(Conversation.id == cid))
        await db.commit()
    shutil.rmtree(ATTACH_ROOT / str(cid), ignore_errors=True)
    conversation_service.cleanup_conversation_clone(cid)
    conversation_service.cleanup_conversation_outputs(cid)
    return {"ok": True}


@router.get("/{cid}/attachments/{filename}")
async def get_attachment(cid: int, filename: str, request: Request):
    sub = current_user_sub(request)
    await _owned_conversation(cid, sub)
    path = ATTACH_ROOT / str(cid) / _safe_name(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Attachment not found")
    return FileResponse(str(path))


@router.get("/{cid}/outputs/{filename}")
async def get_output_file(cid: int, filename: str, request: Request):
    """Serve a code_mode deliverable file for browser download (ownership-enforced).

    Files are stored as ``{hex8}__{display}`` (unicode display name preserved);
    the download is offered under the human-readable display name.
    """
    sub = current_user_sub(request)
    await _owned_conversation(cid, sub)
    safe = Path(filename).name  # basename only — preserves unicode, blocks traversal
    path = OUTPUTS_ROOT / str(cid) / safe
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Output file not found")
    download = safe.split("__", 1)[1] if "__" in safe else safe
    return FileResponse(str(path), filename=download, media_type="application/octet-stream")


@router.post("/{cid}/messages")
async def post_message(
    cid: int,
    request: Request,
    text: str = Form(""),
    code_mode: bool = Form(False),
    save_to_kb: bool = Form(False),
    files: list[UploadFile] = File(default=[]),
):
    """Append a user message and stream the assistant reply over SSE.

    code_mode=True (opt-in "🔍 코드 분석"): clone the project repo for this
    conversation and let Claude inspect the real source + live dev DB. Requires a
    project; on a clone failure it transparently falls back to lightweight mode.
    """
    sub = current_user_sub(request)
    conv = await _owned_conversation(cid, sub)
    text = (text or "").strip()
    if not text and not files:
        raise HTTPException(status_code=400, detail="빈 메시지는 보낼 수 없습니다.")
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"파일은 최대 {MAX_FILES}개까지 첨부할 수 있습니다.")

    # Read + persist attachments; prepare a scratch cwd holding them for the CLI's Read tool.
    scratch = Path(tempfile.mkdtemp(prefix=f"conv_{cid}_"))
    img_dir = scratch / ".imgs"
    img_dir.mkdir(parents=True, exist_ok=True)
    persist_dir = ATTACH_ROOT / str(cid)
    persist_dir.mkdir(parents=True, exist_ok=True)
    attachments_meta = []
    image_rel_paths = []
    kb_files = []  # save_to_kb 시 RAG 인제스트 대상(영속 경로 + 원본 파일명)
    for i, up in enumerate(files):
        name = f"{i}_{_safe_name(up.filename)}"
        persist_path = persist_dir / name
        # Stream chunk-by-chunk to disk (no whole-file-in-memory) while enforcing
        # the size cap; on overflow, drop the partial file and reject.
        total = 0
        with persist_path.open("wb") as out:
            while True:
                chunk = await up.read(1024 * 1024)  # 1 MB
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_SIZE:
                    out.close()
                    persist_path.unlink(missing_ok=True)
                    raise HTTPException(status_code=400, detail=f"파일이 너무 큽니다(최대 500MB): {up.filename}")
                out.write(chunk)
        # Copy file→file into the clone scratch (buffered, not loaded into memory).
        shutil.copyfile(persist_path, img_dir / name)
        image_rel_paths.append(f".imgs/{name}")
        attachments_meta.append({"filename": name, "size": total, "content_type": up.content_type})
        kb_files.append({"path": str(persist_path), "filename": up.filename or name,
                         "content_type": up.content_type})

    # RAG: "지식베이스에 저장" 토글(D1) ON이면 첨부를 영구 KB(factory_rag)에 적재.
    # 기본 OFF(opt-in). 대화 응답 스트림과 무관한 fire-and-forget 백그라운드 작업.
    # 적재 대상 KB = 이 대화의 프로젝트(=repo). 프로젝트 없는 대화는 적재 불가(스킵).
    kb_saved = bool(save_to_kb and conv.project_id and kb_files)
    if kb_saved:
        email = (request.session.get("user") or {}).get("email")
        from app.services import rag_ingest_service
        for kf in kb_files:
            rag_ingest_service.spawn_background(rag_ingest_service.ingest_file(
                project_id=conv.project_id, file_path=kf["path"], filename=kf["filename"],
                content_type=kf["content_type"], uploaded_by=sub, uploaded_email=email,
                conversation_id=cid,
            ))
        logger.info(f"[RAG] conv={cid} project={conv.project_id}: {len(kb_files)}개 파일 KB 인제스트 시작")

    # Persist the user message first (survives a client disconnect).
    # kb_saved 플래그를 tool_event에 기록 → 새로고침 후에도 "지식베이스에 저장됨" 배지 표시.
    async with async_session_maker() as db:
        umsg = ConversationMessage(conversation_id=cid, role="user", content=text,
                                   attachments=attachments_meta or None,
                                   tool_event={"kb_saved": True} if kb_saved else None)
        db.add(umsg)
        if not conv.title:
            fresh = (await db.execute(select(Conversation).where(Conversation.id == cid))).scalars().first()
            if fresh:
                fresh.title = text[:60] if text else "(이미지)"
        await db.commit()
        await db.refresh(umsg)
    umsg_id = umsg.id

    def _sse(payload: dict) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _frame(ev: dict) -> str:
        """One stream_turn event -> one SSE frame. `ping` is a comment frame: it
        carries no event to the client but stops the connection going idle."""
        return ": ping\n\n" if ev["type"] == "ping" else _sse(ev)


    async def event_stream():
        assistant_parts = []
        ticket_event = None
        ticket_task = None
        rag_sources = None
        output_files = None
        cwd = str(scratch)
        db_env = None
        effective_code = False
        saved = False
        phase = "start"
        turn_started = time.monotonic()
        try:
            # Rolling window: verbatim recent history + a running summary of older
            # turns. ⚠️ This runs INSIDE the stream on purpose. It used to run before
            # StreamingResponse was even constructed, and it can call the summarizer
            # CLI (120s timeout) — on a long conversation (#33 carries 953 messages,
            # so every turn folds a batch) that is a silent window before the first
            # byte, i.e. the same proxy cut with no status line to explain it.
            phase = "history"
            hist_at = time.monotonic()
            hist_task = conversation_service.detach(
                conversation_service.prepare_history(cid, umsg_id))
            yield _sse({"type": "status", "message": "대화 맥락을 정리하는 중…"})
            async for beat in conversation_service.beats_until(
                hist_task, "대화 맥락을 정리하는 중", hist_at
            ):
                yield _frame(beat)
            prior_summary, history = hist_task.result()
            phase = "clone" if code_mode else "thinking"
            # Code mode: clone the repo (first turn) and prep live-DB creds. The clone
            # (and the `git pull --ff-only` on a stale one, 120s timeout) is the single
            # longest pre-CLI step, so it beats too — a status line alone stops no proxy.
            if code_mode:
                if not conv.project_id:
                    yield _sse({"type": "status", "message": "프로젝트가 선택되지 않아 일반 모드로 답합니다."})
                else:
                    yield _sse({"type": "status", "message": "저장소를 가져오는 중…"})
                    async with async_session_maker() as db:
                        project = (await db.execute(
                            select(Project).where(Project.id == conv.project_id)
                        )).scalars().first()
                    clone_at = time.monotonic()
                    clone_task = conversation_service.detach(
                        conversation_service.ensure_conversation_clone(cid, project))
                    async for beat in conversation_service.beats_until(
                        clone_task, "저장소를 가져오는 중", clone_at
                    ):
                        yield _frame(beat)
                    clone = clone_task.result()
                    if clone:
                        cwd = clone
                        effective_code = True
                        db_env = await conversation_service.resolve_db_env(project)
                        # copy attachment images into the clone so Read can see them
                        if image_rel_paths:
                            cimg = Path(clone) / ".imgs"
                            cimg.mkdir(parents=True, exist_ok=True)
                            for rel in image_rel_paths:
                                name = rel.split("/")[-1]
                                try:
                                    shutil.copy(img_dir / name, cimg / name)
                                except Exception:
                                    pass
                    else:
                        yield _sse({"type": "status", "message": "저장소를 가져오지 못해 일반 모드로 답합니다."})
            async for ev in conversation_service.stream_turn(
                project_id=conv.project_id,
                history=history,
                user_text=text,
                image_rel_paths=image_rel_paths,
                cwd=cwd,
                prior_summary=prior_summary,
                code_mode=effective_code,
                db_env=db_env,
                conversation_id=cid,
            ):
                if ev["type"] == "_ticket_task":
                    # Internal handoff (never forwarded): ticket generation is running
                    # detached and shielded. Holding it here is what lets a dropped
                    # connection still land the finished turn.
                    ticket_task = ev.get("task")
                    phase = "ticket_gen"
                    continue
                if ev["type"] == "delta":
                    phase = "answering"
                    assistant_parts.append(ev["text"])
                    yield f"data: {json.dumps({'type': 'delta', 'text': ev['text']}, ensure_ascii=False)}\n\n"
                elif ev["type"] == "sources":
                    rag_sources = ev.get("sources") or None
                    yield _sse(ev)
                elif ev["type"] == "status":
                    yield _sse(ev)
                elif ev["type"] == "ping":
                    # Keepalive during tool use: an SSE comment frame carries no
                    # event to the client but stops the connection going idle.
                    yield ": ping\n\n"
                elif ev["type"] == "outputs":
                    output_files = ev.get("outputs") or None
                    yield _sse(ev)
                elif ev["type"] == "ticket":
                    ticket_event = {"ticket_id": ev["ticket_id"], "title": ev["title"]}
                    yield f"data: {json.dumps({'type': 'ticket', **ticket_event}, ensure_ascii=False)}\n\n"
                elif ev["type"] in ("error", "ticket_error", "notice"):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                elif ev["type"] == "done":
                    phase = "saving"
                    content = ev.get("content") or conversation_service.strip_ticket_action("".join(assistant_parts))
                    await conversation_service.save_assistant_message(
                        cid, content, tool_event=ticket_event,
                        rag_sources=rag_sources, output_files=output_files,
                    )
                    saved = True
                    logger.info(
                        f"[Chat] turn done conv={cid} "
                        f"in {conversation_service.elapsed_text(time.monotonic() - turn_started)} "
                        f"(ticket={(ticket_event or {}).get('ticket_id')})"
                    )
                    yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            # The browser is gone — a proxy cut the idle SSE connection, or the user
            # navigated away. Nothing failed; the answer just has nowhere to go. This
            # is NOT caught by `except Exception` (CancelledError is a BaseException),
            # which is why this whole failure mode produced zero log lines and was
            # invisible for weeks. Hand the turn off so the answer — and any ticket
            # still being generated — still lands, then let the cancellation through.
            logger.warning(
                f"[Chat] client disconnected conv={cid} phase={phase} after "
                f"{conversation_service.elapsed_text(time.monotonic() - turn_started)}"
            )
            if not saved and (assistant_parts or ticket_task is not None):
                conversation_service.detach(conversation_service.finish_interrupted_turn(
                    cid,
                    conversation_service.strip_ticket_action("".join(assistant_parts)),
                    ticket_task=ticket_task,
                    rag_sources=rag_sources, output_files=output_files,
                    # ⚠️ 이 턴의 사용자 메시지 id. 없으면 판별이 "아무 턴이나 착지했나"가
                    # 되어, 재전송한 다음 턴이 먼저 끝났을 때 이 턴을 통째로 버린다.
                    after_msg_id=umsg_id,
                ))
                saved = True
            raise
        except Exception as e:
            logger.error(f"[Chat] stream error conv={cid} phase={phase}: {e}", exc_info=True)
            yield f"data: {json.dumps({'type': 'error', 'message': f'대화 처리 중 오류가 발생했습니다. (단계: {phase})'}, ensure_ascii=False)}\n\n"
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
