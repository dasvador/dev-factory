"""LLM call traces → a self-hosted Langfuse, from the one place every model call passes.

The gateway's ledger (`llm_calls`) already answers "what did each phase cost and how often did
it fail". It does not answer "what happened inside ticket #N" — the phases one ticket went
through as one timeline, and the prompt / answer of each. That is what an observability tool
is for, and the LLM gateway (`llm_gateway.call`) is the natural hook: one span per call, every
caller included, nothing else to instrument.

Transport: OTLP/HTTP JSON to `<LANGFUSE_HOST>/api/public/otel/v1/traces` (Basic auth with the
project's public/secret key). Langfuse v4 accepts ONLY OTLP for traces — its legacy
`/api/public/ingestion` takes score events only (measured on 4.50.0) — and plain OTLP/JSON needs
no new dependency.

- Grouping: a call with a `ticket_id` goes into the trace
  `sha256("<FACTORY_TRACE_NAMESPACE>-ticket-<id>")[:32]` — every phase of that ticket, from every
  instance, lands in ONE trace. The namespace (default `factory`) keeps two factories (or a
  re-created DB) that share one Langfuse from merging their ticket #12s. Other calls (chat,
  summaries, crons) get a trace of their own. `langfuse.session.id = project-<id>`.
- Content: the prompt and the answer are sent (capped at `FACTORY_TRACE_MAX_CHARS`, default 20000
  each; 0 = none) unless `FACTORY_TRACE_CONTENT=off` — which also withholds the failure reason
  (it carries the model's text on several paths). Known secrets are masked first (`redact`):
  values of secret-named env vars, values registered by the code that puts them into prompts
  (`register_secret` — the API keys substituted into guides, the E2E password), and common token
  shapes. It is NOT a guarantee — the content is customer code and DB rows, which is why this
  points at a SELF-HOSTED instance only; there is no SaaS default.
- Never in the way: off unless `LANGFUSE_HOST` + both keys are set; spans go to a bounded queue
  drained by a daemon thread; a full queue drops, a failed POST drops (warning rate-limited).
  The model call never waits on Langfuse. At exit, `flush()` waits for what is queued AND for a
  batch the thread is still holding (a cron ends seconds after its last call).
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

OTLP_PATH = "/api/public/otel/v1/traces"
_QUEUE_MAX = 2000
_BATCH = 50
_FLUSH_SECONDS = 2.0
_last_warning = {"at": 0.0}
# names whose env values are tracing config — the model-facing env must never carry them
TRACE_ENV_NAMES = ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")


def _warn(msg: str, *args: Any) -> None:
    now = time.monotonic()
    if now - _last_warning["at"] > 60:
        _last_warning["at"] = now
        logger.warning(msg, *args)


def strip_trace_env(env: Dict[str, str]) -> Dict[str, str]:
    """Drop the Langfuse config from an env a model's tools will see. The secret key reads every
    trace of the project — prompts and answers of all tickets — through Langfuse's public API."""
    for name in TRACE_ENV_NAMES:
        env.pop(name, None)
    return env


@dataclass(frozen=True)
class TraceConfig:
    host: str
    public_key: str
    secret_key: str
    content: bool
    max_chars: int
    namespace: str

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.public_key and self.secret_key)

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "TraceConfig":
        e = os.environ if environ is None else environ
        try:
            max_chars = max(0, int(e.get("FACTORY_TRACE_MAX_CHARS") or 20000))
        except ValueError:
            max_chars = 20000
        content = (e.get("FACTORY_TRACE_CONTENT") or "on").strip().lower() not in ("0", "off", "false", "no")
        return cls(
            host=(e.get("LANGFUSE_HOST") or "").strip().rstrip("/"),
            public_key=(e.get("LANGFUSE_PUBLIC_KEY") or "").strip(),
            secret_key=(e.get("LANGFUSE_SECRET_KEY") or "").strip(),
            content=content and max_chars > 0,          # 0 chars = no content, not "unlimited"
            max_chars=max_chars,
            namespace=(e.get("FACTORY_TRACE_NAMESPACE") or "factory").strip() or "factory",
        )


def new_ids(ticket_id: Optional[int], environ: Optional[Mapping[str, str]] = None) -> tuple:
    """(trace_id, span_id) for one gateway call — fixed at the call's start so its CLI can be told
    (TRACEPARENT) before the span itself is built at the end."""
    return trace_id_for(ticket_id, TraceConfig.from_env(environ).namespace), os.urandom(8).hex()


_project_id_cache: Dict[str, Optional[str]] = {}


def langfuse_project_id(cfg: Optional["TraceConfig"] = None) -> Optional[str]:
    """The Langfuse project the configured keys belong to — the UI's trace URL needs it and the
    keys are project-scoped, so `/api/public/projects` returns exactly one. Cached per host; a
    failed lookup is not cached (Langfuse may simply not be up yet). Never raises."""
    cfg = cfg or TraceConfig.from_env()
    if not cfg.enabled:
        return None
    if _project_id_cache.get(cfg.host):
        return _project_id_cache[cfg.host]
    try:
        auth = base64.b64encode(f"{cfg.public_key}:{cfg.secret_key}".encode()).decode()
        req = urllib.request.Request(f"{cfg.host}/api/public/projects", headers={"Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            projects = (json.load(resp) or {}).get("data") or []
        pid = str(projects[0]["id"]) if projects and projects[0].get("id") else None
    except Exception:  # noqa: BLE001 — a link is optional
        return None
    if pid:
        _project_id_cache[cfg.host] = pid
    return pid


def _trace_has_spans(cfg: "TraceConfig", trace_id: str) -> bool:
    """Whether Langfuse holds anything for `trace_id`. Only calls made while Langfuse was up are
    there, so a ticket from a downtime would otherwise get a link to an empty trace (review).
    v4 runs events-only: `/api/public/traces` and `/observations` answer 404 there, the v2
    observations endpoint is the one that filters by trace (measured on 4.50.0)."""
    auth = base64.b64encode(f"{cfg.public_key}:{cfg.secret_key}".encode()).decode()
    req = urllib.request.Request(f"{cfg.host}/api/public/v2/observations?traceId={trace_id}&limit=1",
                                 headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=3) as resp:
        return bool((json.load(resp) or {}).get("data"))


def ticket_trace_url(ticket_id: Optional[int], environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Langfuse UI link to the one trace a ticket's calls share (`trace_id_for`) — only when that
    trace has spans. None when tracing is off, Langfuse cannot be reached, or it holds nothing for
    the ticket (its calls ran while Langfuse was down). Never raises."""
    if not ticket_id:
        return None
    cfg = TraceConfig.from_env(environ)
    pid = langfuse_project_id(cfg)
    if not pid:
        return None
    trace_id = trace_id_for(ticket_id, cfg.namespace)
    try:
        if not _trace_has_spans(cfg, trace_id):
            return None
    except Exception:  # noqa: BLE001 — a link is optional
        return None
    return f"{cfg.host}/project/{pid}/traces/{trace_id}"


def trace_id_for(ticket_id: Optional[int], namespace: str = "factory") -> str:
    """32 hex chars (an OTel trace id). A ticket's calls share one; anything else gets a new one."""
    if ticket_id:
        return hashlib.sha256(f"{namespace}-ticket-{int(ticket_id)}".encode()).hexdigest()[:32]
    return os.urandom(16).hex()


# ------------------------------------------------------------------ redaction ----

_SECRET_NAME = re.compile(r"(PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)", re.I)
_TOKEN_SHAPES = re.compile(
    r"\b(?:sk-(?:ant-|lf-|proj-)?[A-Za-z0-9_-]{16,}"      # Anthropic / OpenAI / Langfuse secret keys
    r"|pk-lf-[A-Za-z0-9]{16,}"
    r"|AKIA[0-9A-Z]{16}"                                 # AWS access key id
    r"|gh[pousr]_[A-Za-z0-9]{30,}"                       # GitHub tokens
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"                    # Slack tokens
    r"|AIza[0-9A-Za-z_-]{30,})\b"                        # Google API keys
)
_registered: set = set()
_REGISTER_MAX = 5000


def register_secret(value: Optional[str]) -> None:
    """A value the caller is about to put into a prompt that must not reach a trace (an API key
    substituted into a guide, a test account's password). Process-wide, bounded."""
    if not value or len(str(value)) < 6 or str(value) in _registered:
        return
    if str(value).isdigit() or str(value).lower() in _NOT_SECRET_VALUES:
        return                                   # "password", "123456": masking would mangle text
    if len(_registered) >= _REGISTER_MAX:
        _warn("[LLMTrace] %d secrets registered — no room for more; new ones are NOT masked "
              "(set FACTORY_TRACE_CONTENT=off if prompts carry many distinct secrets)", _REGISTER_MAX)
        return
    _registered.add(str(value))


# a value like these is not a secret worth masking — masking it would mangle ordinary text
# ("password" everywhere → [REDACTED:DB_PASSWORD]; PR #38 re-review)
_NOT_SECRET_VALUES = frozenset({"password", "changeme", "postgres", "clickhouse", "localhost",
                                "secretkey", "minioadmin", "undefined", "password1", "12345678"})


def _maskable(value: str) -> bool:
    return len(value) >= 8 and not value.isdigit() and value.lower() not in _NOT_SECRET_VALUES


def _secret_values(environ: Optional[Mapping[str, str]] = None) -> List[tuple]:
    e = os.environ if environ is None else environ
    out = [(name, v) for name, v in e.items() if v and _maskable(v) and _SECRET_NAME.search(name)]
    out += [("registered", v) for v in _registered]
    return sorted(out, key=lambda nv: -len(nv[1]))        # longest first: no partial overlaps left


def _mask(name: str, length: int) -> str:
    """A mask EXACTLY as long as what it hides: `[REDACTED:NAME]***`, or just `*`s when the
    tag would not fit. Equal length is the whole design — positions never shift, so a cap can be
    applied to a window of the text with no "masks pulled a secret under the cut" case to chase
    (PR #39/#40 reviews found three in a row while masks were shorter than secrets)."""
    tag = f"[REDACTED:{name}]"
    return tag + "*" * (length - len(tag)) if length >= len(tag) else "*" * length


def redact(text: Optional[str], environ: Optional[Mapping[str, str]] = None,
           secrets: Optional[List[tuple]] = None) -> Optional[str]:
    """Mask known secrets and token shapes. Length-preserving: `len(redact(t)) == len(t)`.
    `secrets` = a precomputed `_secret_values()` (it walks the whole env — once per batch, not
    once per attribute: the receiver measured 59 s for one body with 5000 registered secrets)."""
    if not text:
        return text
    for name, value in (_secret_values(environ) if secrets is None else secrets):   # longest first
        if value in text:
            text = text.replace(value, _mask(name, len(value)))
    return _TOKEN_SHAPES.sub(lambda m: _mask("token", len(m.group(0))), text)


# ------------------------------------------------------------------ the span ----

def _attr(key: str, value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, (dict, list)):
        return {"key": key, "value": {"stringValue": json.dumps(value, ensure_ascii=False)}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _cap(text: Optional[str], limit: int) -> Optional[str]:
    if text is None:
        return None
    text = str(text)
    if len(text) > limit:
        return text[:limit] + f"\n… [truncated: {len(text) - limit} more chars]"
    return text


_TOKEN_CONTEXT = 128              # > the longest minimum match of any _TOKEN_SHAPES alternative


def _clean(text: Optional[str], limit: int, environ: Optional[Mapping[str, str]] = None,
           secrets: Optional[List[tuple]] = None) -> Optional[str]:
    """Redact, then cap — on the window `text[:limit + L + 128]` (L = the longest known secret).

    Masks are as long as the secrets (`_mask`), so redaction never moves a character: every
    secret that starts before the cut lies wholly inside the window and is masked; a token-shape
    match running past the window end is masked up to it, which is past the cut anyway. The cost
    is bounded by the window, not by a 2 MB prompt. A cut can land inside a mask — that leaves
    `*` or part of a tag, never a character of a secret. The note counts what was dropped."""
    if text is None:
        return None
    text = str(text)
    if secrets is None:
        secrets = _secret_values(environ)
    longest = max((len(v) for _, v in secrets), default=0)
    # + _TOKEN_CONTEXT: a token SHAPE has a minimum length (ghp_/AIza ≥ 34) and a trailing \b — a
    # token starting just before the cut needs that much text in the window to match at all, and
    # an AKIA key followed by a secret needs the secret masked inside the window too. Without
    # it the head of a token at the cut went out in clear when no long env secret happened to
    # widen the window (PR #40 re-review).
    clean = redact(text[:limit + longest + _TOKEN_CONTEXT], environ, secrets)
    if len(text) <= limit:
        return clean
    return clean[:limit] + f"\n… [truncated: {len(text) - limit} more chars]"


def build_span(*, cfg: TraceConfig, channel: str, phase_name: str, ticket_id: Optional[int],
               project_id: Optional[int], model: Optional[str], worker_id: str, call_id: Optional[int],
               start_ns: int, end_ns: int, fields: Dict[str, Any], input_text: Optional[str] = None,
               output_text: Optional[str] = None, environ: Optional[Mapping[str, str]] = None,
               trace_id: Optional[str] = None, span_id: Optional[str] = None) -> Dict[str, Any]:
    """One generation span (OTLP JSON) for one gateway call. Pure apart from reading env for redaction.
    `trace_id` / `span_id` are the ids the call handed its CLI as TRACEPARENT (`cli_env`), so the
    CLI's own spans nest under this one."""
    status = fields.get("status") or "failed"
    attrs: List[Dict[str, Any]] = [
        _attr("langfuse.observation.type", "generation"),
        _attr("langfuse.trace.name", f"ticket #{ticket_id}" if ticket_id else phase_name),
    ]
    if project_id:
        attrs.append(_attr("langfuse.session.id", f"project-{project_id}"))
        attrs.append(_attr("langfuse.trace.metadata.project_id", str(project_id)))
    if ticket_id:
        attrs.append(_attr("langfuse.trace.metadata.ticket_id", str(ticket_id)))
    if model or fields.get("model"):
        attrs.append(_attr("gen_ai.request.model", fields.get("model") or model))
    usage = {k: v for k, v in (("input", fields.get("input_tokens")), ("output", fields.get("output_tokens")),
                               ("cache_read_input_tokens", fields.get("cache_read_tokens")),
                               ("cache_creation_input_tokens", fields.get("cache_write_tokens")))
             if isinstance(v, int)}
    if usage:
        attrs.append(_attr("langfuse.observation.usage_details", usage))
    if isinstance(fields.get("cost_usd"), (int, float)):
        attrs.append(_attr("langfuse.observation.cost_details", {"total": float(fields["cost_usd"])}))
    level = "DEFAULT" if status == "success" else ("WARNING" if status in ("rate_limited", "refused") else "ERROR")
    attrs.append(_attr("langfuse.observation.level", level))
    # the failure reason carries the model's own text on several paths (cron, chat, PTY) — it is
    # CONTENT: withheld with the prompt/answer, capped and redacted like them
    if cfg.content and fields.get("failure_reason"):
        attrs.append(_attr("langfuse.observation.status_message",
                           _clean(str(fields["failure_reason"]), min(2000, cfg.max_chars), environ)))
    elif fields.get("failure_kind"):
        attrs.append(_attr("langfuse.observation.status_message", str(fields["failure_kind"])))
    for key, value in (("channel", channel), ("status", status), ("failure_kind", fields.get("failure_kind")),
                       ("worker_id", worker_id), ("ledger_id", call_id), ("num_turns", fields.get("num_turns")),
                       ("duration_ms", fields.get("duration_ms"))):
        if value is not None:
            attrs.append(_attr(f"langfuse.observation.metadata.{key}", value))
    if cfg.content:
        if input_text:
            attrs.append(_attr("langfuse.observation.input", _clean(input_text, cfg.max_chars, environ)))
        if output_text:
            attrs.append(_attr("langfuse.observation.output", _clean(output_text, cfg.max_chars, environ)))
    return {
        "traceId": trace_id or trace_id_for(ticket_id, cfg.namespace),
        "spanId": span_id or os.urandom(8).hex(),
        "name": phase_name,
        "kind": 3,                                   # CLIENT
        "startTimeUnixNano": str(int(start_ns)),
        "endTimeUnixNano": str(int(max(end_ns, start_ns))),
        "attributes": attrs,
        "status": {"code": 1 if status == "success" else 2},
    }


def payload(spans: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", "dev-factory")]},
        "scopeSpans": [{"scope": {"name": "factory.llm_gateway"}, "spans": spans}],
    }]}


def post(cfg: TraceConfig, spans: List[Dict[str, Any]], timeout: float = 5.0) -> int:
    """POST one OTLP/JSON batch. Returns the HTTP status; raises on transport errors."""
    auth = base64.b64encode(f"{cfg.public_key}:{cfg.secret_key}".encode()).decode()
    req = urllib.request.Request(cfg.host + OTLP_PATH, method="POST",
                                 data=json.dumps(payload(spans), ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


# ------------------------------------------------------------------ the background exporter ----

class _Exporter:
    """One daemon thread. Every span is `task_done()` once it was sent or dropped, so `flush()`
    can wait for spans the thread has already taken off the queue (`q.unfinished_tasks`)."""

    def __init__(self, cfg: TraceConfig):
        self.cfg = cfg
        self.q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=_QUEUE_MAX)
        self.dropped = 0
        self.sent = 0
        self._hurry = threading.Event()       # set by flush(): stop waiting to fill a batch
        self._thread = threading.Thread(target=self._run, name="llm-trace-exporter", daemon=True)
        self._thread.start()

    def put(self, span: Dict[str, Any], *, low_priority: bool = False) -> bool:
        """`low_priority` (CLI spans from the receiver) may fill only half the queue, so a flood
        through one token never pushes out other calls' gateway spans (#41 review)."""
        if low_priority and self.q.qsize() >= _QUEUE_MAX // 2:
            self.dropped += 1
            _warn("[LLMTrace] CLI span share of the queue is full — dropping (%d so far)", self.dropped)
            return False
        try:
            self.q.put_nowait(span)
            return True
        except queue.Full:
            self.dropped += 1
            _warn("[LLMTrace] queue full — dropping spans (%d so far)", self.dropped)
            return False

    def _drain(self, first: Dict[str, Any]) -> List[Dict[str, Any]]:
        batch = [first]
        if self._hurry.is_set():                  # flushing: take what is already there, don't wait
            while len(batch) < _BATCH:
                try:
                    nxt = self.q.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    self.q.task_done()
                    self.q.put_nowait(None)
                    break
                batch.append(nxt)
            return batch
        deadline = time.monotonic() + _FLUSH_SECONDS
        while len(batch) < _BATCH and not self._hurry.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                nxt = self.q.get(timeout=min(left, 0.05))
            except queue.Empty:
                continue
            if nxt is None:                       # a stop marker mid-batch: put it back for _run
                self.q.task_done()
                self.q.put_nowait(None)
                break
            batch.append(nxt)
        return batch

    def _send(self, batch: List[Dict[str, Any]]) -> None:
        try:
            status = post(self.cfg, batch)
            if status >= 300:
                raise RuntimeError(f"HTTP {status}")
            self.sent += len(batch)
        except Exception as exc:  # noqa: BLE001 — tracing never fails a call
            self.dropped += len(batch)
            _warn("[LLMTrace] export to %s failed (%s) — %d span(s) dropped", self.cfg.host, exc, len(batch))
        finally:
            for _ in batch:
                self.q.task_done()

    def _run(self) -> None:
        while True:
            first = self.q.get()
            if first is None:                     # replaced (`stop`): end this thread
                self.q.task_done()
                return
            self._send(self._drain(first))

    def stop(self) -> None:
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    def flush(self, timeout: float = 3.0) -> bool:
        """Wait until every span put so far was sent or dropped. True if it got there in time."""
        self._hurry.set()
        deadline = time.monotonic() + timeout
        try:
            while self.q.unfinished_tasks and time.monotonic() < deadline:
                time.sleep(0.02)
            return not self.q.unfinished_tasks
        finally:
            self._hurry.clear()


_exporter: Optional[_Exporter] = None
_lock = threading.Lock()


def _get_exporter(cfg: TraceConfig) -> _Exporter:
    """One exporter per process; a changed config (tests, a reload) flushes and replaces it."""
    global _exporter
    old = None
    with _lock:
        if _exporter is None or _exporter.cfg != cfg:
            old, _exporter = _exporter, _Exporter(cfg)
        current = _exporter
    if old is not None:                           # outside the lock: emit() must never wait on it
        old.flush(1.0)
        old.stop()
    return current


def emit(environ: Optional[Mapping[str, str]] = None, **span_args: Any) -> bool:
    """Queue one call's span. False when tracing is off. Never raises, never blocks."""
    try:
        cfg = TraceConfig.from_env(environ)
        if not cfg.enabled:
            return False
        _get_exporter(cfg).put(build_span(cfg=cfg, environ=environ, **span_args))
        return True
    except Exception as exc:  # noqa: BLE001
        _warn("[LLMTrace] could not build a span (%s)", exc)
        return False


def flush(timeout: float = 3.0) -> bool:
    exp = _exporter
    return exp.flush(timeout) if exp is not None else True



# ------------------------------------------------------------------ the CLI's own spans (stage 2) ----
#
# The gateway sees a CLI call from the outside: one span, prompt in, answer out. What happened
# INSIDE — which tools ran in which order, each model request's tokens and latency — only the CLI
# knows. Claude Code emits that as OTel spans (`claude_code.interaction` → `llm_request`, `tool` →
# `tool.execution`; measured on 2.1.287 with CLAUDE_CODE_ENHANCED_TELEMETRY_BETA) and honours a
# TRACEPARENT: its root span takes the gateway span as parent, in the gateway's trace.
#
# It does NOT send them to Langfuse itself: that would put the Langfuse secret key into the
# model's env — the key that reads every trace of the project (#38/#39 took it out). Instead it
# sends them to the factory's receiver (`/internal/otel/v1/traces`, app/api/otel_receiver.py)
# with a per-call token that can only write spans of THAT call's trace. The receiver strips the
# account identity the CLI attaches (email, account / org ids), redacts like every other text
# here, and forwards with the factory's key.

CLI_SPAN_PATH = "/internal/otel/v1/traces"
_TOKEN_HEADER = "X-Factory-Trace-Token"
# account identity the CLI puts on every span — not ours to ship to a trace store
_CLI_IDENTITY_KEYS = frozenset({"user.email", "user.account_uuid", "user.account_id", "user.id",
                                "organization.id", "terminal.type"})
# span attributes that carry text the model or the user wrote (commands, prompts, tool I/O)
_CLI_CONTENT_KEYS = frozenset({"full_command", "user_prompt", "tool_input", "tool_output", "input", "output",
                               "bash_argv0", "file_path", "pattern", "query", "url", "prompt", "response"})
_MAX_CLI_SPANS = 512             # per request — the CLI's OTLP batch exporter sends ≤ 512
_MAX_CLI_SPANS_PER_CALL = 3000   # per token (= one gateway call), across all its requests
_HEX16 = re.compile(r"[0-9a-f]{16}")
_NANOS = re.compile(r"[0-9]{1,20}")
_cli_span_counts: Dict[str, int] = {}
_cli_span_counts_lock = threading.Lock()


def _token_key(cfg: TraceConfig) -> bytes:
    # every instance with the Langfuse config can verify a token another instance issued
    return hashlib.sha256(b"factory-cli-span-token\0" + cfg.secret_key.encode()).digest()


def issue_token(cfg: TraceConfig, trace_id: str, ttl_seconds: int, span_id: str = "0" * 16) -> str:
    """`trace.span.exp.sig` — the trace it may write to, and the gateway span it hangs under (which
    it may NOT overwrite: the CLI knows that id from TRACEPARENT)."""
    import hmac

    body = f"{trace_id}.{span_id}.{int(time.time()) + int(ttl_seconds)}"
    sig = hmac.new(_token_key(cfg), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def verify_token(token: Optional[str], environ: Optional[Mapping[str, str]] = None) -> Optional[tuple]:
    """(trace id, gateway span id) of a valid, unexpired token; None otherwise.

    ⚠️ The write scope is the TRACE, and a ticket's trace is the whole ticket (`trace_id_for`):
    a token issued for one phase can add spans to that ticket's trace until it expires. It cannot
    touch another ticket's trace, nor overwrite its own gateway span."""
    import hmac

    cfg = TraceConfig.from_env(environ)
    if not cfg.enabled or not token or len(token) > 200 or token.count(".") != 3:
        return None
    trace_id, span_id, exp, sig = token.split(".")
    body = f"{trace_id}.{span_id}.{exp}"
    good = hmac.new(_token_key(cfg), body.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, good):
        return None
    if not exp.isdigit() or len(exp) > 12 or int(exp) < time.time():
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", trace_id) or not _HEX16.fullmatch(span_id):
        return None
    return trace_id, span_id


def _own_port(argv: Optional[List[str]] = None) -> str:
    """The port this process serves on: `--port N` / `--port=N` of a `uvicorn … --port` launch
    (worktree servers on 8889), else run.py's 8888. A hard-coded 8888 sent a worktree server's
    CLI spans to whatever other instance owned 8888 (#41 review)."""
    import sys

    args = sys.argv if argv is None else argv
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args) and args[i + 1].isdigit():
            return args[i + 1]
        if a.startswith("--port=") and a[7:].isdigit():
            return a[7:]
    return "8888"


# every key `cli_env` sets — sandbox_runner lists exactly these for a container (the values are
# merged into the docker client's env later, at spawn; tests pin the two together)
CLI_TRACE_ENV_KEYS = (
    "CLAUDE_CODE_ENABLE_TELEMETRY", "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "OTEL_TRACES_EXPORTER",
    "OTEL_LOGS_EXPORTER", "OTEL_METRICS_EXPORTER", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_BSP_SCHEDULE_DELAY",
    "TRACEPARENT", "OTEL_LOG_TOOL_DETAILS", "OTEL_LOG_USER_PROMPTS", "OTEL_LOG_TOOL_CONTENT",
    "OTEL_LOG_ASSISTANT_RESPONSES", "OTEL_LOG_RAW_API_BODIES",
)
CLI_TRACE_ENDPOINT_KEY = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"


def cli_env(*, trace_id: Optional[str], span_id: Optional[str], ttl_seconds: int = 3600,
            environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Env that makes a Claude Code CLI send its spans, as children of the gateway span, to the
    factory's receiver. {} when tracing (or `FACTORY_TRACE_CLI`) is off — then nothing changes.

    ⚠️ `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA` is a beta switch of the CLI; span names and attributes
    may change between CLI versions (measured on 2.1.287)."""
    e = os.environ if environ is None else environ
    cfg = TraceConfig.from_env(e)
    if (not cfg.enabled or not trace_id or not span_id
            or (e.get("FACTORY_TRACE_CLI") or "on").strip().lower() in ("0", "off", "false", "no")):
        return {}
    receiver = (e.get("FACTORY_TRACE_RECEIVER_URL") or f"http://127.0.0.1:{_own_port()}").strip().rstrip("/")
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_LOGS_EXPORTER": "none",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": receiver + CLI_SPAN_PATH,
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": f"{_TOKEN_HEADER}={issue_token(cfg, trace_id, ttl_seconds, span_id)}",
        "OTEL_BSP_SCHEDULE_DELAY": "1000",
        "TRACEPARENT": f"00-{trace_id}-{span_id}-01",
        # tool details = the command text; only when trace content is on (it is redacted on receipt)
        "OTEL_LOG_TOOL_DETAILS": "1" if cfg.content else "0",
        "OTEL_LOG_USER_PROMPTS": "0",          # the gateway span already carries the prompt
        "OTEL_LOG_TOOL_CONTENT": "0",
        "OTEL_LOG_ASSISTANT_RESPONSES": "0",
        "OTEL_LOG_RAW_API_BODIES": "0",
    }


def _attr_value(v: Any, depth: int = 0) -> Any:
    """An OTLP AnyValue as a plain value — TYPE-CHECKED per kind, None for anything else.
    A `stringValue` that is really a dict skipped every str rule (redaction, cap, content off)
    and went out via json.dumps; a `doubleValue` of NaN/1e400 made the export batch invalid JSON,
    taking other calls' gateway spans down with it (#41 re-review)."""
    import math

    if not isinstance(v, dict):
        return None
    if "stringValue" in v:
        return v["stringValue"] if isinstance(v["stringValue"], str) else None
    if "intValue" in v:
        x = v["intValue"]
        if isinstance(x, bool):
            return None
        if isinstance(x, int) or (isinstance(x, str) and re.fullmatch(r"-?[0-9]{1,20}", x)):
            return int(x)
        return None
    if "doubleValue" in v:
        x = v["doubleValue"]
        return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None
    if "boolValue" in v:
        return v["boolValue"] if isinstance(v["boolValue"], bool) else None
    if "arrayValue" in v and depth < 3 and isinstance(v["arrayValue"], dict):
        values = v["arrayValue"].get("values")
        if isinstance(values, list):
            out = [_attr_value(x, depth + 1) for x in values[:100]]
            return [x for x in out if x is not None]
    return None


def _nanos(value: Any, default: str = "0") -> str:
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if _NANOS.fullmatch(text) else default


def budget_left(token_key: str) -> int:
    """Spans this call (token) may still forward — checked BEFORE parsing, so a spent token
    cannot keep the receiver burning CPU on 2 MB bodies (#41 re-review)."""
    with _cli_span_counts_lock:
        return max(0, _MAX_CLI_SPANS_PER_CALL - _cli_span_counts.get(token_key, 0))


def _budget(token_key: str, wanted: int) -> int:
    """How many of `wanted` spans this call (token) may still forward."""
    with _cli_span_counts_lock:
        if len(_cli_span_counts) > 10000:          # tokens expire; never let the map grow unbounded
            _cli_span_counts.clear()
        used = _cli_span_counts.get(token_key, 0)
        allowed = max(0, min(wanted, _MAX_CLI_SPANS_PER_CALL - used))
        _cli_span_counts[token_key] = used + allowed
        return allowed


def sanitize_cli_spans(body: Dict[str, Any], trace_id: str, environ: Optional[Mapping[str, str]] = None,
                       *, gateway_span_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """OTLP/JSON from a CLI → spans fit to forward. Every field is rebuilt, nothing passed through:

    - only spans of `trace_id` (what the token allows), never one reusing `gateway_span_id`
      (it would overwrite the gateway's own observation); span ids must be 16 hex, a bad parent
      id is dropped, kind is 0–5, times are digit strings, status keeps only its code;
    - account identity dropped; every string value redacted; content attributes (and any value
      longer than 200 chars, arrays included) capped — or dropped when trace content is off;
    - the CLI's llm_request spans stay plain spans (the gateway span already carries the call's
      usage and cost — child generations would count it twice).

    ⚠️ CPU-bound: the receiver runs it off the event loop."""
    cfg = TraceConfig.from_env(environ)
    secrets = _secret_values(environ)               # once per body, not per attribute
    out: List[Dict[str, Any]] = []
    for rs in (body.get("resourceSpans") or [])[:50]:
        if not isinstance(rs, dict):
            continue
        version = None
        for a in (((rs.get("resource") or {}).get("attributes") or [])[:50]):
            if isinstance(a, dict) and a.get("key") == "service.version":
                version = _attr_value(a.get("value"))
        for ss in (rs.get("scopeSpans") or [])[:50]:
            if not isinstance(ss, dict):
                continue
            for span in (ss.get("spans") or []):
                if len(out) >= _MAX_CLI_SPANS:
                    return out
                if not isinstance(span, dict) or span.get("traceId") != trace_id:
                    continue
                span_id = span.get("spanId")
                if not isinstance(span_id, str) or not _HEX16.fullmatch(span_id) or span_id == gateway_span_id:
                    continue
                attrs = []
                tool = None
                for a in (span.get("attributes") or [])[:100]:
                    if not isinstance(a, dict):
                        continue
                    key = a.get("key")
                    if not isinstance(key, str) or len(key) > 100 or key in _CLI_IDENTITY_KEYS:
                        continue
                    val = _attr_value(a.get("value"))
                    if val is None:
                        continue
                    if key == "tool_name" and isinstance(val, str):
                        tool = redact(val[:100], environ, secrets)
                    if isinstance(val, list):
                        val = json.dumps(val, ensure_ascii=False)
                    if isinstance(val, str):
                        if key in _CLI_CONTENT_KEYS or len(val) > 200:
                            if not cfg.content:
                                continue
                            val = _clean(val, min(cfg.max_chars, 4000), environ, secrets)
                        else:
                            val = redact(val, environ, secrets)
                    attrs.append(_attr(f"langfuse.observation.metadata.{key}", val))
                attrs.append(_attr("langfuse.observation.type", "span"))
                if isinstance(version, str):
                    attrs.append(_attr("langfuse.observation.metadata.cli_version", version[:40]))
                name = span.get("name") if isinstance(span.get("name"), str) else "cli"
                if tool and name in ("claude_code.tool", "claude_code.tool.execution"):
                    name = f"{name.rsplit('.', 1)[-1] if name.endswith('execution') else 'tool'}: {tool}"
                parent = span.get("parentSpanId")
                kind = span.get("kind")
                status = span.get("status") if isinstance(span.get("status"), dict) else {}
                code = status.get("code")
                start_ns = _nanos(span.get("startTimeUnixNano"))
                out.append({
                    "traceId": trace_id,
                    "spanId": span_id,
                    **({"parentSpanId": parent} if isinstance(parent, str) and _HEX16.fullmatch(parent) else {}),
                    "name": redact(name[:200], environ, secrets),
                    "kind": kind if isinstance(kind, int) and not isinstance(kind, bool) and 0 <= kind <= 5 else 1,
                    "startTimeUnixNano": start_ns,
                    "endTimeUnixNano": _nanos(span.get("endTimeUnixNano"), start_ns),
                    "attributes": attrs,
                    # message dropped: free text no redaction rule was written for (#41 review)
                    "status": {"code": code if code in (0, 1, 2) else 0},
                })
    return out


def forward_cli_spans(spans: List[Dict[str, Any]], environ: Optional[Mapping[str, str]] = None,
                      token_key: Optional[str] = None) -> int:
    """Queue sanitized CLI spans for Langfuse (same exporter as the gateway's spans, but only in
    its low-priority half), at most `_MAX_CLI_SPANS_PER_CALL` per token."""
    cfg = TraceConfig.from_env(environ)
    if not cfg.enabled or not spans:
        return 0
    if token_key is not None:
        spans = spans[:_budget(token_key, len(spans))]
    exp = _get_exporter(cfg)
    return sum(1 for span in spans if exp.put(span, low_priority=True))


atexit.register(flush)
