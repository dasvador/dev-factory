"""슬랙에서 로컬 팩토리에 티켓 등록·질문을 보내는 봇 (Socket Mode).

Socket Mode 라 공개 주소가 필요 없다 — 봇이 슬랙 쪽으로 연결을 열고, 요청은 그 연결로 들어온다.
봇은 팩토리 프로세스 밖에서 돌고 팩토리 HTTP API 만 부른다(팩토리 재시작과 무관).

    /dev 프로젝트              이 채널에 연결된 프로젝트와 목록
    /dev 프로젝트 <id>         이 채널을 그 프로젝트에 연결
    /dev 티켓 <내용>           POST /api/tickets/auto-register
    /dev 질문 <내용>           POST /api/questions/ask → 답이 나오면 스레드에 올림
    @factory 티켓|질문 <내용>      위와 같음(멘션한 메시지의 스레드에 답)
                                멘션 메시지에 붙은 파일은 티켓 첨부·질문 첨부로 함께 보낸다
                                (앱에 files:read 권한 필요, 슬래시 명령에는 파일이 실리지 않음)

티켓 알림: 채널에 연결된 프로젝트의 진행 중(registered/processing/waiting) 티켓을 30초마다 보고,
목록에서 빠진 티켓이 completed/failed 면 알린다. 슬랙에서 등록한 티켓은 그 요청의 스레드에,
나머지(웹·시스템이 만든 티켓)는 채널에 올린다. canceled 는 사람이 멈춘 것이라 알리지 않는다.
completed = 실행·커밋까지다. 그 뒤 같은 자리에 배포 결과를 한 번 더 알린다 — 🚀 완료(주소) /
❌ 배포 실패 / ❌ CI(테스트·빌드) 실패 / ⚠️ 60분 안에 결과 없음. 판정은 티켓의 배포 기록
(GET /api/tickets/{id}/deployment)이고, CI 상태는 배포 기록이 아직 없을 때만 본다.
브랜치 흐름 프로젝트(docs/architecture/branch-flow.md)의 티켓은 배포 대신 PR 을 따라간다 — 완료 알림에
PR 주소, 같은 브랜치에 생긴 수정 티켓(🔧)은 요청 스레드에, PR 상태(`pr_state`)가 머지·닫힘·충돌·사람 확인
필요로 바뀌면 한 번 알리고 추적을 끝낸다(_check_prs).
로그인 알림: 팩토리 헬스체크가 Claude CLI 로그인 만료를 보면(`auth:` 쿨다운) 연결된 모든 채널에 한 번,
복구되면 한 번 알린다(check_auth_once).

설정은 저장소 밖 ~/.factory/slack.env:
    SLACK_BOT_TOKEN=xoxb-…  SLACK_APP_TOKEN=xapp-…
    SLACK_ALLOWED_USERS=U…,U…   ← 비어 있으면 아무 요청도 받지 않는다(fail-closed)
    FACTORY_URL=http://localhost:8888   (선택)
채널 → 프로젝트 연결은 ~/.factory/slack_bot.json 에 둔다.

실행: venv/bin/python scripts/slack_bot.py
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path

FACTORY_HOME = Path.home() / ".factory"
ENV_FILE = FACTORY_HOME / "slack.env"
STATE_FILE = FACTORY_HOME / "slack_bot.json"

QUESTION_POLL_SECONDS = 10
QUESTION_TIMEOUT_SECONDS = 30 * 60  # 질문 처리는 AI 타임아웃(기본 30분)을 넘지 않는다
SLACK_TEXT_LIMIT = 3500             # 메시지 하나의 본문 상한(슬랙 4000자보다 여유 있게)
WATCH_INTERVAL_SECONDS = 30         # 티켓 실행은 분 단위라 이 간격 사이에 시작·종료가 다 끝나는 일은 드물다
PENDING_TTL_SECONDS = 60 * 60       # 슬랙 요청 → 티켓 생성(AI 분석) 대응을 기다리는 시간
ACTIVE_STATUSES = ("registered", "processing", "waiting")
EVENT_DEDUP_TTL_SECONDS = 24 * 60 * 60  # 슬랙 재시도는 수 분 안이지만, 재시작 뒤 재전달까지 넉넉히
MAX_SLACK_FILE_BYTES = 100 * 1024 * 1024  # 메모리로 받으므로 상한을 둔다(질문 첨부는 팩토리가 10MB 로 다시 막음)
DEPLOY_WAIT_SECONDS = 60 * 60       # 티켓 완료 → 배포 결과. CI 큐가 밀려도 보통 이 안에 끝난다

TICKET_VERBS = {"티켓", "ticket"}
QUESTION_VERBS = {"질문", "ask", "question"}
PROJECT_VERBS = {"프로젝트", "project"}

log = logging.getLogger("slack_bot")


# ------------------------------------------------------------------ pure helpers ----

def load_env_file(path: Path) -> dict:
    out = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def allowed_users(raw: str | None) -> set[str]:
    return {u.strip() for u in (raw or "").split(",") if u.strip()}


def parse_command(text: str) -> tuple[str, str]:
    """'질문 로그인 어떻게 돼?' → ('question', '로그인 어떻게 돼?'). 멘션 토큰은 뗀다."""
    text = re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()
    if not text:
        return "help", ""
    head, _, rest = text.partition(" ")
    head = head.lower()
    if head in TICKET_VERBS:
        return "ticket", rest.strip()
    if head in QUESTION_VERBS:
        return "question", rest.strip()
    if head in PROJECT_VERBS:
        return "project", rest.strip()
    return "help", ""


def chunk_text(text: str, limit: int = SLACK_TEXT_LIMIT) -> list[str]:
    """줄 경계에서 자르되, 한 줄이 상한보다 길면 그 줄도 자른다."""
    text = text or ""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur:
        chunks.append(cur)
    return chunks or [""]


HELP_TEXT = (
    "사용법\n"
    "• `/dev 프로젝트` — 이 채널에 연결된 프로젝트와 목록\n"
    "• `/dev 프로젝트 <id>` — 이 채널을 그 프로젝트에 연결\n"
    "• `/dev 티켓 <내용>` — 티켓 등록(AI 가 제목·설명을 만든다)\n"
    "• `/dev 질문 <내용>` — 질문하기(답이 나오면 스레드에 올림)\n"
    "• `@factory 질문 <내용>` 처럼 멘션으로도 된다 — 파일을 붙이려면 멘션 메시지에 첨부"
    "(슬래시 명령에는 파일이 실리지 않는다)"
)


# ------------------------------------------------------------------ state ----

class _StateLock:
    """스레드 락 + 파일 락(flock). 상태 파일을 읽고-고치고-쓰는 동안 다른 스레드뿐 아니라 다른
    봇 프로세스(실수로 둘을 띄운 경우)도 막는다 — 이벤트 중복 판정(claim_event)이 원자적이어야 한다."""

    def __init__(self):
        self._thread = threading.RLock()
        self._fh = None
        self._depth = 0

    def __enter__(self):
        import fcntl
        self._thread.acquire()
        if self._depth == 0:
            FACTORY_HOME.mkdir(exist_ok=True)
            self._fh = open(FACTORY_HOME / "slack_bot.lock", "a")
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        self._depth += 1
        return self

    def __exit__(self, *exc):
        import fcntl
        self._depth -= 1
        if self._depth == 0:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        self._thread.release()


_state_lock = _StateLock()


def _read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _write_state(data: dict) -> None:
    """임시 파일에 쓰고 rename — 쓰는 도중 죽어도 채널 연결이 빈 파일로 날아가지 않게."""
    FACTORY_HOME.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def claim_event(key: str, ttl: float = EVENT_DEDUP_TTL_SECONDS) -> bool:
    """처음 보는 이벤트면 기록하고 True, 이미 처리한 것이면 False.

    슬랙은 ACK 가 늦거나 연결이 바뀌면 같은 이벤트를 다시 보낸다(재시도). 기록은 상태 파일에
    남겨 봇이 재시작(launchd KeepAlive)돼도 같은 이벤트로 티켓을 두 번 만들지 않는다."""
    now = time.time()
    with _state_lock:
        data = _read_state()
        seen = {k: t for k, t in data.get("seen_events", {}).items() if now - t < ttl}
        if key in seen:
            return False
        seen[key] = now
        data["seen_events"] = seen
        _write_state(data)
        return True


def channel_project(channel: str) -> int | None:
    with _state_lock:
        return _read_state().get("channels", {}).get(channel)


def set_channel_project(channel: str, project_id: int) -> None:
    with _state_lock:
        data = _read_state()
        data.setdefault("channels", {})[channel] = project_id
        _write_state(data)


def remember_request(project_id: int, text: str, channel: str, thread_ts: str | None) -> None:
    """슬랙에서 등록한 요청 — 나중에 생긴 티켓의 request_text 와 맞춰 그 스레드에 알린다."""
    if not thread_ts:
        return
    with _state_lock:
        data = _read_state()
        data.setdefault("pending", []).append(
            {"project_id": project_id, "text": text, "channel": channel, "ts": thread_ts,
             "at": time.time()})
        _write_state(data)


# ------------------------------------------------------------------ factory API ----

class Factory:
    def __init__(self, base_url: str):
        import httpx
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=30)
        self.base_url = base_url.rstrip("/")

    def projects(self) -> list[dict]:
        r = self.http.get("/api/projects/")
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else data.get("items", [])

    def upload_attachment(self, name: str, data: bytes, mimetype: str | None) -> int:
        """웹 화면과 같은 경로 — 티켓 없이 임시 저장(ticket_id=0)하고 id 를 받아 등록에 넘긴다."""
        r = self.http.post("/api/attachments/upload", files={"file": (name, data, mimetype)},
                           timeout=300)
        if r.status_code >= 400:
            raise RuntimeError(f"{name}: {_detail(r)}")
        return int(r.json()["id"])

    def register_ticket(self, project_id: int, text: str,
                        attachment_ids: list[int] | None = None) -> dict:
        body = {"free_text": text, "project_id": project_id}
        if attachment_ids:
            body["attachment_ids"] = attachment_ids
        r = self.http.post("/api/tickets/auto-register", json=body)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        return r.json()

    def ask(self, project_id: int, text: str,
            files: list[tuple[str, bytes, str | None]] | None = None) -> int:
        r = self.http.post("/api/questions/ask",
                           data={"project_id": str(project_id), "question_text": text},
                           files=[("files", f) for f in (files or [])] or None, timeout=300)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        return int(r.json()["id"])

    def question(self, question_id: int) -> dict:
        r = self.http.get(f"/api/questions/{question_id}")
        r.raise_for_status()
        return r.json()

    def active_tickets(self, project_id: int) -> dict[int, dict]:
        out = {}
        for status in ACTIVE_STATUSES:
            r = self.http.get("/api/tickets/", params={"project_id": project_id, "status": status,
                                                       "page_size": 200})
            r.raise_for_status()
            for t in r.json().get("items", []):
                out[int(t["id"])] = t
        return out

    def ticket(self, ticket_id: int) -> dict:
        r = self.http.get(f"/api/tickets/{ticket_id}")
        r.raise_for_status()
        return r.json()

    def deployment(self, ticket_id: int) -> dict | None:
        r = self.http.get(f"/api/tickets/{ticket_id}/deployment")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def ci_requests(self, project_id: int) -> list[dict]:
        r = self.http.get("/api/ci/requests", params={"project_id": project_id})
        r.raise_for_status()
        return r.json()

    def gateway(self) -> dict:
        r = self.http.get("/api/admin/llm-gateway/cooldown")
        r.raise_for_status()
        return r.json()


def _detail(r) -> str:
    try:
        return f"{r.status_code} {r.json().get('detail')}"
    except ValueError:
        return f"{r.status_code} {r.text[:200]}"


def download_slack_files(slack_files: list[dict], bot_token: str,
                         get=None) -> list[tuple[str, bytes, str | None]]:
    """멘션 메시지에 붙은 슬랙 파일을 봇 토큰으로 내려받는다(`files:read` 권한 필요).

    권한이 없으면 슬랙은 401 이 아니라 **로그인 HTML 페이지를 200 으로** 돌려준다 —
    그걸 파일로 올리면 조용히 엉뚱한 첨부가 되므로, HTML 이 오면 권한 오류로 본다."""
    if get is None:
        import httpx
        get = lambda url: httpx.get(url, headers={"Authorization": f"Bearer {bot_token}"},  # noqa: E731
                                    follow_redirects=True, timeout=300)
    out = []
    for f in slack_files:
        name = f.get("name") or f.get("title") or "file"
        size = int(f.get("size") or 0)
        if size > MAX_SLACK_FILE_BYTES:
            raise RuntimeError(f"{name}: {size // (1024 * 1024)}MB — 한 파일 "
                               f"{MAX_SLACK_FILE_BYTES // (1024 * 1024)}MB 까지만 받습니다")
        url = f.get("url_private_download") or f.get("url_private")
        if not url:
            raise RuntimeError(f"{name}: 내려받을 주소가 없습니다")
        r = get(url)
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip()
        if r.status_code != 200 or (ctype == "text/html" and f.get("mimetype") != "text/html"):
            raise RuntimeError(f"{name}: 슬랙에서 파일을 받지 못했습니다(HTTP {r.status_code}, {ctype}) — "
                               f"앱에 files:read 권한이 있는지 확인하세요")
        out.append((name, r.content, f.get("mimetype") or ctype or None))
    return out


# ------------------------------------------------------------------ handlers ----

def handle(factory: Factory, allowed: set[str], *, user: str, channel: str, text: str,
           say, thread_ts: str | None = None, load_files=None) -> None:
    """slash command·멘션 공통 처리. `say(text, thread_ts=None)` 로 답한다.

    `load_files()` 는 멘션 메시지에 붙은 파일을 [(이름, bytes, mimetype)] 로 내려받는다 —
    허용 목록과 명령을 확인한 뒤에만 부른다(거절할 요청의 파일은 받지 않는다).
    슬래시 명령에는 슬랙이 파일을 싣지 않으므로 None 이다."""
    if user not in allowed:
        log.warning("허용 목록에 없는 사용자 %s 의 요청을 거절", user)
        say(f"허용되지 않은 사용자입니다(`{user}`). 관리자에게 `SLACK_ALLOWED_USERS` 추가를 요청하세요.",
            thread_ts=thread_ts)
        return

    verb, arg = parse_command(text)
    if verb == "help":
        say(HELP_TEXT, thread_ts=thread_ts)
        return

    if verb == "project":
        projects = factory.projects()
        if arg:
            try:
                pid = int(arg.lstrip("#"))
            except ValueError:
                say("프로젝트 id 는 숫자로 주세요. 예: `/dev 프로젝트 206`", thread_ts=thread_ts)
                return
            match = next((p for p in projects if p.get("id") == pid), None)
            if not match:
                say(f"프로젝트 #{pid} 가 없습니다.", thread_ts=thread_ts)
                return
            set_channel_project(channel, pid)
            say(f"이 채널을 #{pid} {match.get('name')} 에 연결했습니다.", thread_ts=thread_ts)
            return
        cur = channel_project(channel)
        lines = [f"현재 연결: {'#' + str(cur) if cur else '없음'}"]
        lines += [f"• #{p['id']} {p.get('name')}" + ("" if p.get("is_active", True) else " (비활성)")
                  for p in projects]
        say("\n".join(lines), thread_ts=thread_ts)
        return

    pid = channel_project(channel)
    if not pid:
        say("이 채널에 연결된 프로젝트가 없습니다. 먼저 `/dev 프로젝트 <id>` 로 연결하세요.",
            thread_ts=thread_ts)
        return
    if not arg:
        say("내용이 비어 있습니다.", thread_ts=thread_ts)
        return

    try:
        files = load_files() if load_files else []
    except Exception as e:  # noqa: BLE001
        say(f"첨부 파일을 받지 못했습니다: {e}", thread_ts=thread_ts)
        return
    attached = f" (첨부 {len(files)}개)" if files else ""

    if verb == "ticket":
        try:
            ids = [factory.upload_attachment(*f) for f in files]
            factory.register_ticket(pid, arg, ids)
        except Exception as e:  # noqa: BLE001
            say(f"티켓 등록 실패: {e}", thread_ts=thread_ts)
            return
        remember_request(pid, arg, channel, thread_ts)
        say(f"#{pid} 에 티켓 등록을 접수했습니다{attached}. AI 가 제목·설명을 만드는 중입니다.\n"
            f"티켓이 생기고 끝나면 이 스레드에 알립니다.", thread_ts=thread_ts)
        return

    if verb == "question":
        try:
            qid = factory.ask(pid, arg, files)
        except Exception as e:  # noqa: BLE001
            say(f"질문 접수 실패: {e}", thread_ts=thread_ts)
            return
        say(f"질문 #{qid} 를 접수했습니다{attached}. 답이 나오면 여기에 올립니다.", thread_ts=thread_ts)
        threading.Thread(target=_wait_answer, args=(factory, qid, say, thread_ts),
                         daemon=True).start()


def _wait_answer(factory: Factory, qid: int, say, thread_ts: str | None) -> None:
    deadline = time.monotonic() + QUESTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(QUESTION_POLL_SECONDS)
        try:
            q = factory.question(qid)
        except Exception as e:  # noqa: BLE001 — 팩토리 재시작 중일 수 있다
            log.warning("질문 #%s 조회 실패(재시도): %s", qid, e)
            continue
        status = q.get("status")
        if status == "processing":
            continue
        if status == "completed":
            for part in chunk_text(q.get("answer_text") or "(빈 답)"):
                say(part, thread_ts=thread_ts)
        else:
            say(f"질문 #{qid} 처리 실패: {q.get('failure_reason') or status}", thread_ts=thread_ts)
        return
    say(f"질문 #{qid} 가 {QUESTION_TIMEOUT_SECONDS // 60}분 안에 끝나지 않았습니다. "
        f"{factory.base_url}/questions 에서 확인하세요.", thread_ts=thread_ts)


# ------------------------------------------------------------------ ticket watch ----

def _ticket_link(factory: Factory, t: dict) -> str:
    return f"<{factory.base_url}/tickets?detail={t['id']}|#{t['id']}>"   # tickets.html 이 상세를 연다


def poll_tickets_once(factory: Factory, post) -> None:
    """연결된 프로젝트마다 진행 중 티켓 집합을 이전과 비교해 알린다. `post(channel, text, thread_ts)`.

    - 처음 보는 프로젝트는 집합만 기록하고 알리지 않는다(봇 기동·채널 연결 직후 몰아서 알리지 않게).
    - 새로 나타난 티켓 중 request_text 가 슬랙 요청과 같으면 그 스레드에 묶는다.
    - 집합에서 빠진 티켓은 한 건씩 조회해 completed/failed 만 알린다.
    """
    with _state_lock:
        state = _read_state()
    channels = state.get("channels", {})
    by_project: dict[int, list[str]] = {}
    for ch, pid in channels.items():
        by_project.setdefault(int(pid), []).append(ch)

    active_prev = state.get("active", {})
    threads = state.get("threads", {})
    deploys = state.get("deploys", {})
    prs = state.get("prs", {})          # branch flow: root ticket id → {targets, last, since}
    now = time.time()
    pending = [p for p in state.get("pending", []) if now - p.get("at", 0) < PENDING_TTL_SECONDS]

    for pid, chs in by_project.items():
        try:
            current = factory.active_tickets(pid)
        except Exception as e:  # noqa: BLE001 — 팩토리 재시작 중이면 다음 주기에
            log.warning("프로젝트 #%s 티켓 조회 실패(다음 주기에 재시도): %s", pid, e)
            continue
        prev = active_prev.get(str(pid))
        active_prev[str(pid)] = sorted(current)
        if prev is None:
            continue
        prev = set(prev)

        for tid in sorted(set(current) - prev):
            t = current[tid]
            if str(tid) in threads:
                continue
            req = (t.get("request_text") or "").strip()
            match = next((p for p in pending
                          if p["project_id"] == pid and req and p["text"].strip() == req), None)
            if match:
                threads[str(tid)] = [match["channel"], match["ts"]]
                post(match["channel"], f"🎫 티켓 {_ticket_link(factory, t)} 생성: {t.get('title')}",
                     match["ts"])
                continue
            # a fix ticket on a tracked PR's branch (branch flow) → the request's thread
            root = _branch_root(t.get("work_branch"))
            if root and str(root) in prs and root != tid:
                targets = prs[str(root)]["targets"]
                if targets and targets[0][1]:
                    threads[str(tid)] = targets[0]
                for ch, ts in targets:
                    post(ch, f"🔧 수정 티켓 {_ticket_link(factory, t)} 생성: {t.get('title')}", ts)

        for tid in sorted(prev - set(current)):
            try:
                t = factory.ticket(tid)
            except Exception as e:  # noqa: BLE001 — 지워진 티켓 등
                log.warning("티켓 #%s 조회 실패: %s", tid, e)
                continue
            status = t.get("status")
            branch_flow = bool(t.get("work_branch"))
            if status == "completed" and branch_flow:
                pr = t.get("commit_url") or ""
                text = (f"✅ 티켓 {_ticket_link(factory, t)} 완료: {t.get('title')}\n"
                        + (f"PR: {pr}\n" if pr.startswith("http") else "")
                        + "(저장소 검사 결과를 기다립니다)")
            elif status == "completed":
                text = (f"✅ 티켓 {_ticket_link(factory, t)} 완료: {t.get('title')}\n"
                        f"(이어서 CI·배포·검수가 진행됩니다)")
            elif status == "failed":
                text = (f"❌ 티켓 {_ticket_link(factory, t)} 실패: {t.get('title')}\n"
                        f"사유: {t.get('failure_reason') or '알 수 없음'}")
            else:
                continue                                    # canceled 등은 사람이 한 일
            target = threads.get(str(tid))
            targets = [target] if target else [[ch, None] for ch in chs]
            for ch, ts in targets:
                post(ch, text, ts)
            if status == "completed" and branch_flow:
                threads.pop(str(tid), None)
                root = _branch_root(t.get("work_branch")) or tid
                if str(root) not in prs:                    # a fix ticket reuses its root's entry
                    prs[str(root)] = {"targets": targets, "last": None, "since": now}
            elif status == "completed":
                threads.pop(str(tid), None)                 # 실패는 재시도될 수 있어 스레드를 남긴다
                if t.get("commit_hash"):                    # 커밋이 있어야 CI·배포가 돈다
                    deploys[str(tid)] = {"project_id": pid, "commit": t["commit_hash"],
                                         "title": t.get("title"), "targets": targets, "since": now}

    _check_deploys(factory, deploys, post, now)
    _check_prs(factory, prs, post)

    with _state_lock:
        latest = _read_state()                              # 그 사이 바뀐 채널 연결·새 요청은 살린다
        latest["active"] = {k: v for k, v in active_prev.items()
                            if int(k) in {int(p) for p in latest.get("channels", {}).values()}}
        latest["threads"] = threads
        latest["deploys"] = deploys
        latest["prs"] = prs
        latest["pending"] = [p for p in latest.get("pending", [])
                             if now - p.get("at", 0) < PENDING_TTL_SECONDS]
        _write_state(latest)


def _branch_root(branch) -> int | None:
    """`ticket/123` → 123 (the ticket that owns the branch and its PR)."""
    m = re.fullmatch(r"ticket/(\d+)", (branch or "").strip())
    return int(m.group(1)) if m else None


# pr_state (app/services/ticket_pr_watch.py) → what the requester is told. `checks_failed` is not
# here: the fix ticket it creates is announced when it appears. Terminal states end the tracking.
PR_STATE_TEXT = {
    "merged": ("🔀", "PR 이 머지됐습니다", False),   # then the deploy (DEPLOY_STATE_TEXT)
    "closed": ("🚫", "PR 이 머지되지 않고 닫혔습니다", True),
    "conflict": ("⚠️", "PR 이 기본 브랜치와 충돌합니다 — 사람이 풀어야 합니다", True),
    "needs_human": ("⚠️", "검사 실패를 자동 수정으로 풀지 못했습니다 — 사람이 확인해야 합니다", True),
    "no_checks": ("⚠️", "PR 에 검사가 하나도 돌지 않습니다 — 머지 여부를 사람이 정해야 합니다", True),
}


DEPLOY_STATE_TEXT = {
    "succeeded": ("🚀", "배포가 끝났습니다"),
    "failed": ("❌", "배포가 실패했습니다 — 수정 티켓을 만들었습니다"),
    "not_run": ("ℹ️", "이 변경으로는 배포가 돌지 않았습니다(배포 대상 경로 변경 없음)"),
}


def _check_prs(factory: Factory, prs: dict, post) -> None:
    """Branch flow: tell the request's thread when its PR changes state; stop at a final state."""
    for tid, d in list(prs.items()):
        try:
            t = factory.ticket(int(tid))
        except Exception as e:  # noqa: BLE001
            log.warning("티켓 #%s PR 상태 조회 실패(다음 주기에): %s", tid, e)
            continue
        state_now = t.get("pr_state")
        if state_now != d.get("last"):
            d["last"] = state_now
            if state_now in PR_STATE_TEXT:
                icon, msg, final = PR_STATE_TEXT[state_now]
                pr = t.get("commit_url") or ""
                text = f"{icon} 티켓 {_ticket_link(factory, t)}: {msg}" + (f"\n{pr}" if pr.startswith("http") else "")
                for ch, ts in d.get("targets", []):
                    post(ch, text, ts)
                if final:
                    prs.pop(tid)
                    continue
        if state_now != "merged":
            continue
        deploy = t.get("deploy_state")
        if deploy in (None, "none"):            # no deploy tracked for this project — done
            if deploy == "none":
                prs.pop(tid)
            continue
        if deploy == d.get("deploy"):
            continue
        d["deploy"] = deploy
        if deploy in DEPLOY_STATE_TEXT:
            icon, msg = DEPLOY_STATE_TEXT[deploy]
            for ch, ts in d.get("targets", []):
                post(ch, f"{icon} 티켓 {_ticket_link(factory, t)}: {msg}", ts)
            prs.pop(tid)


def _check_deploys(factory: Factory, deploys: dict, post, now: float) -> None:
    """완료된 티켓의 배포 결과를 기다려 알리고, 알린 것은 `deploys` 에서 뺀다.

    판정은 그 티켓의 배포 기록(`/api/tickets/{id}/deployment`) — CI 상태는 테스트·빌드만으로
    정해져 배포 실패를 보여 주지 않는다. 배포 기록이 아직 없을 때만 CI 를 본다: 테스트·빌드가
    실패(ESCALATED)하면 배포는 오지 않으므로 그걸 알린다."""
    for tid, d in list(deploys.items()):
        link = f"<{factory.base_url}/tickets?detail={tid}|#{tid}>"
        text = None
        try:
            dep = factory.deployment(int(tid))
        except Exception as e:  # noqa: BLE001
            log.warning("티켓 #%s 배포 조회 실패(다음 주기에): %s", tid, e)
            continue
        status = (dep or {}).get("status")
        if status == "SUCCEEDED":
            url = dep.get("deploy_url")
            text = f"🚀 티켓 {link} 배포 완료" + (f": {url}" if url else "")
        elif status == "FAILED":
            text = f"❌ 티켓 {link} 배포 실패: {dep.get('error_message') or '사유 없음'}"
        elif dep is None:
            try:
                ci = next((r for r in factory.ci_requests(d["project_id"])
                           if r.get("commit_hash") == d["commit"]), None)
            except Exception as e:  # noqa: BLE001
                log.warning("티켓 #%s CI 조회 실패: %s", tid, e)
                ci = None
            if ci and ci.get("status") == "ESCALATED":
                reason = (ci.get("escalation_reason") or "").strip()[:500]
                text = f"❌ 티켓 {link} CI(테스트·빌드) 실패 — 배포하지 않았습니다" + (f"\n{reason}" if reason else "")
        if text is None and now - d.get("since", now) > DEPLOY_WAIT_SECONDS:
            text = (f"⚠️ 티켓 {link} 완료 뒤 {DEPLOY_WAIT_SECONDS // 60}분 안에 배포 결과가 없습니다"
                    f"(현재: {status or '배포 기록 없음'})")
        if text is None:
            continue                                        # 아직 진행 중
        for ch, ts in d.get("targets", []):
            post(ch, text, ts)
        deploys.pop(tid)


AUTH_REASON_PREFIX = "auth:"   # app/services/cli_auth_watch.py 와 같은 값 — 봇은 팩토리를 import 하지 않는다


def check_auth_once(factory: Factory, post) -> None:
    """Claude CLI 로그인 만료(`auth:` 쿨다운)를 연결된 모든 채널에 한 번, 복구도 한 번 알린다.

    팩토리의 매시 헬스체크가 로그인 만료를 보면 모든 인스턴스 쿨다운을 `auth: …` 사유로 건다
    (cli_auth_watch). 봇은 그 쿨다운을 보고 상태가 바뀔 때만 알린다 — 알렸는지는 상태 파일에
    남겨 봇이 재시작돼도 다시 알리지 않는다. 팩토리에 못 닿으면 아무것도 바꾸지 않는다."""
    try:
        cooldown = factory.gateway().get("cooldown") or {}
    except Exception as e:  # noqa: BLE001 — 팩토리 재시작 중이면 다음 주기에
        log.warning("게이트웨이 상태 조회 실패(다음 주기에 재시도): %s", e)
        return
    reason = cooldown.get("reason") or ""
    lost = reason.startswith(AUTH_REASON_PREFIX)
    with _state_lock:
        state = _read_state()
        if bool(state.get("auth_alerted")) == lost:
            return
        state["auth_alerted"] = lost
        _write_state(state)
    if lost:
        text = ("🔐 Claude CLI 로그인이 만료돼 티켓 실행과 모델 호출이 멈췄습니다.\n"
                f"오류: {reason[len(AUTH_REASON_PREFIX):].strip()[:300] or '알 수 없음'}\n"
                "다시 로그인하면 다음 헬스체크(매시 1분)에 자동으로 풀립니다.")
    else:
        text = "✅ Claude CLI 로그인이 복구돼 티켓 실행을 다시 시작합니다."
    for ch in sorted(state.get("channels", {})):
        post(ch, text, None)


def _watch_loop(factory: Factory, post) -> None:
    while True:
        try:
            poll_tickets_once(factory, post)
        except Exception:  # noqa: BLE001 — 감시 스레드는 죽지 않는다
            log.exception("티켓 감시 오류")
        try:
            check_auth_once(factory, post)
        except Exception:  # noqa: BLE001
            log.exception("로그인 감시 오류")
        time.sleep(WATCH_INTERVAL_SECONDS)


# ------------------------------------------------------------------ main ----

def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    env = {**load_env_file(ENV_FILE), **{k: v for k, v in os.environ.items() if k.startswith("SLACK_")}}
    bot_token, app_token = env.get("SLACK_BOT_TOKEN"), env.get("SLACK_APP_TOKEN")
    if not bot_token or not app_token:
        raise SystemExit(f"{ENV_FILE} 에 SLACK_BOT_TOKEN 과 SLACK_APP_TOKEN 이 필요합니다.")
    allowed = allowed_users(env.get("SLACK_ALLOWED_USERS"))
    if not allowed:
        log.warning("SLACK_ALLOWED_USERS 가 비어 있어 모든 요청을 거절합니다. "
                    "거절 메시지에 나온 사용자 id 를 추가하세요.")

    from slack_bolt.adapter.socket_mode import SocketModeHandler

    factory = Factory(env.get("FACTORY_URL") or os.environ.get("FACTORY_URL")
                      or "http://localhost:8888")
    app = build_app(bot_token, factory, allowed)

    def post(channel, text, thread_ts=None):
        try:
            app.client.chat_postMessage(channel=channel, text=text, thread_ts=thread_ts)
        except Exception as e:  # noqa: BLE001
            log.warning("알림 전송 실패(%s): %s", channel, e)

    threading.Thread(target=_watch_loop, args=(factory, post), daemon=True).start()
    log.info("슬랙 봇 시작 — 팩토리 %s, 허용 사용자 %d명", factory.base_url, len(allowed))
    SocketModeHandler(app, app_token).start()   # 끊기면 slack_sdk 가 다시 연결한다(auto_reconnect)


def build_app(bot_token: str, factory: Factory, allowed: set[str], **app_kwargs):
    """리스너는 받자마자 ACK 하고, 실제 일(팩토리 호출·파일 다운로드)은 스레드로 넘긴다 —
    슬랙은 3초 안에 ACK 가 없으면 실패로 보고 이벤트를 다시 보낸다. 다시 온 이벤트는
    claim_event 가 걸러 티켓이 두 번 생기지 않는다."""
    from slack_bolt import App

    app = App(token=bot_token, **app_kwargs)

    @app.command("/dev")
    def on_command(ack, command, client, respond):
        ack()
        channel, user = command["channel_id"], command["user_id"]
        # trigger_id 는 슬래시 명령 1회마다 새로 발급된다 — 같은 값이 다시 오면 재전달이다.
        if not claim_event(f"command:{command.get('trigger_id') or command.get('command_ts', '')}"):
            log.info("이미 처리한 /dev 재전달 — 무시")
            return
        if user not in allowed:
            # 거절은 본인에게만 보인다(채널에 요청 흔적을 남기지 않음).
            log.warning("허용 목록에 없는 사용자 %s 의 /dev 를 거절", user)
            respond(f"허용되지 않은 사용자입니다(`{user}`). `SLACK_ALLOWED_USERS` 에 추가해야 합니다.")
            return
        # 슬래시 명령 자체는 채널에 남지 않으므로, 요청 내용을 담은 메시지를 먼저 올리고
        # 그 스레드에 답한다(질문 답이 나중에 올라올 자리).
        try:
            head = client.chat_postMessage(channel=channel,
                                           text=f"<@{user}> `/dev {command.get('text', '')}`")
        except Exception as e:  # noqa: BLE001 — 봇이 채널에 없으면 not_in_channel
            respond(f"이 채널에 글을 쓸 수 없습니다({e}). 먼저 `/invite @factory` 하세요.")
            return
        root = head["ts"]

        def say(text, thread_ts=None):
            client.chat_postMessage(channel=channel, text=text, thread_ts=thread_ts or root)

        threading.Thread(target=handle, kwargs=dict(
            factory=factory, allowed=allowed, user=user, channel=channel,
            text=command.get("text", ""), say=say, thread_ts=root), daemon=True).start()

    @app.event("app_mention")
    def on_mention(event, client):
        channel, user = event["channel"], event.get("user", "")
        # 메시지는 (채널, ts) 로 하나다 — 재시도·다른 연결로 다시 와도 같은 키.
        if not claim_event(f"mention:{channel}:{event['ts']}"):
            log.info("이미 처리한 멘션 재전달(%s) — 무시", event["ts"])
            return
        root = event.get("thread_ts") or event["ts"]

        def say(text, thread_ts=None):
            client.chat_postMessage(channel=channel, text=text, thread_ts=thread_ts or root)

        slack_files = event.get("files") or []
        log.info("멘션 수신(첨부 %d개)", len(slack_files))
        load = (lambda: download_slack_files(slack_files, bot_token)) if slack_files else None
        threading.Thread(target=handle, kwargs=dict(
            factory=factory, allowed=allowed, user=user, channel=channel,
            text=event.get("text", ""), say=say, thread_ts=root, load_files=load),
            daemon=True).start()

    return app


if __name__ == "__main__":
    main()
