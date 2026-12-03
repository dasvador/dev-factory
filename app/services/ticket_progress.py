"""A ticket's live progress, read from the phase session logs the executors already write.

Every phase (SDK executor or CLI/PTY) writes `ai_outputs/pty_sessions/ticket_<id>/<phase>_<sid>/
events.jsonl` as it runs. The SDK executor's lines carry what the model is doing — each command it
runs, each tool result, what it says in between; the CLI path's carry only the session lifecycle.
Nothing showed them: the ticket page knew "처리중" and, after the fact, the final summary.

This turns them into one short timeline for the ticket page (`GET /api/tickets/{id}/progress`).
Read-only, bounded (the tail of each file), and every text is redacted like a trace span — a
command can carry a password.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

_TAIL_BYTES = 512 * 1024          # per events.jsonl — a long run's file can be tens of MB
_TEXT_CAP = 600
_PHASE_DIR = re.compile(r"^(?P<phase>.+)_(?P<sid>[0-9a-f]{12})$")


def _session_root() -> Path:
    from app.services import claude_pty_runtime

    return claude_pty_runtime.SESSION_LOG_DIR


def _tail_lines(path: Path) -> List[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _TAIL_BYTES:
                fh.seek(size - _TAIL_BYTES)
                fh.readline()                    # drop the partial first line
            return fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def _clip(text: Any) -> str:
    from app.services.llm_trace import redact

    text = "" if text is None else str(text)
    text = redact(text) or ""
    return text if len(text) <= _TEXT_CAP else text[:_TEXT_CAP] + f" … (+{len(text) - _TEXT_CAP}자)"


def _describe_sdk(kind: str, data: Dict[str, Any]) -> Optional[str]:
    if kind == "tool_use":
        tool_input = data.get("input") or {}
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        name = str(data.get("name") or "tool").replace("mcp__sandbox__", "")
        if command:
            return f"$ {command}"
        path = tool_input.get("path") or tool_input.get("file_path") if isinstance(tool_input, dict) else None
        return f"{name} {path}" if path else f"{name} {json.dumps(tool_input, ensure_ascii=False)[:200]}"
    if kind == "tool_result":
        preview = data.get("preview") or ""
        return ("✗ " if data.get("is_error") else "→ ") + str(preview)
    if kind == "assistant_text":
        return data.get("text") or ""
    if kind == "container_started":
        where = "격리 컨테이너" if data.get("isolated", True) else "호스트(격리 없음)"
        return f"작업 환경 준비: {where} {data.get('name') or ''}".strip()
    if kind == "session_finished":
        status = data.get("status") or ("성공" if data.get("success") else "")
        return f"단계 종료 {status}".strip()
    if kind == "session_started":
        return "단계 시작"
    if kind == "deps_prepare" and data.get("ecosystem"):
        return f"deps prepare ({data['ecosystem']}) {data.get('status') or ''}".strip()
    if kind in ("deps_prepare", "workspace_prepared", "workspace_patches"):
        return kind.replace("_", " ")
    return None


def _describe_pty(kind: str, payload: Dict[str, Any]) -> Optional[str]:
    labels = {"session_started": "단계 시작", "session_finished": "단계 종료",
              "session_terminating": "종료 중", "completion_marker_detected": "완료 표시 감지",
              "gateway_refused": "LLM 게이트웨이가 거절(사용량 한도·동시 호출 상한)"}
    if kind not in labels:
        return None
    extra = payload.get("status") or payload.get("reason") or ""
    return f"{labels[kind]} {extra}".strip()


def ticket_progress(ticket_id: int, limit: int = 200) -> Dict[str, Any]:
    """The ticket's phases (oldest first) and its last `limit` events across them."""
    root = _session_root() / f"ticket_{int(ticket_id)}"
    phases: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []
    if root.is_dir():
        dirs = [d for d in root.iterdir() if d.is_dir() and _PHASE_DIR.match(d.name)]
        for d in sorted(dirs, key=lambda p: p.stat().st_mtime):
            phase = _PHASE_DIR.match(d.name).group("phase")
            first_ts = last_ts = None
            finished = False
            for line in _tail_lines(d / "events.jsonl"):
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if "event" in rec:                                   # SDK executor
                    kind, ts = str(rec.get("event")), rec.get("ts")
                    text = _describe_sdk(kind, rec.get("data") or {})
                else:                                                # CLI / PTY runtime
                    kind, ts = str(rec.get("event_type")), rec.get("timestamp")
                    text = _describe_pty(kind, rec.get("payload") or {})
                first_ts = first_ts or ts
                last_ts = ts or last_ts
                finished = finished or kind == "session_finished"
                if text is None:
                    continue
                events.append({"ts": ts, "phase": phase, "kind": kind, "text": _clip(text)})
            phases.append({"phase": phase, "started": first_ts, "last": last_ts, "finished": finished})
    total = len(events)
    return {"ticket_id": int(ticket_id), "phases": phases, "events": events[-limit:], "total": total}
