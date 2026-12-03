"""Receiver for the Claude Code CLI's own OTel spans (llm_trace stage 2).

The CLI a gateway call spawns sends its spans here — not to Langfuse — with a per-call token
(`llm_trace.cli_env`). This checks the token, keeps only spans of the trace it was issued for,
strips the account identity the CLI attaches, redacts, and forwards with the factory's key.
OTLP/HTTP JSON only (the env sets `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/json`).

No session auth: the caller is a CLI, not a browser. The token is the auth — an HMAC over
(trace id, gateway span id, expiry) keyed by the Langfuse secret key, so any factory instance can
verify it. It sits in the model's env, so the model can use it too: everything below assumes
the sender is hostile (#41 review).

⚠️ Never parse or sanitize on the event loop. An 8 MB body with a valid token held the loop for
4.9 s (scheduler, SSE chat, every API) — so: the size is checked from Content-Length before a byte
is read, the read itself stops at the cap, and parse + sanitize run in a worker thread.

⚠️ Nor let one token starve the others. With a global limit only, two slow uploads on one token
held both slots indefinitely and every other ticket's CLI spans got 429 (re-review repro). So:
ONE request in flight per token (a model holds exactly one token), the body must arrive within
`_READ_TIMEOUT`, a spent token is answered before its body is read, and the global limit
(`_MAX_INFLIGHT`) is only the CPU bound across tokens. 429 is retried by the CLI's exporter.
"""
import asyncio
import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.services import llm_trace

logger = logging.getLogger(__name__)
router = APIRouter(tags=["internal"])

_MAX_BODY = 2 * 1024 * 1024        # a 512-span CLI batch is a few hundred KB
_MAX_INFLIGHT = 4
_READ_TIMEOUT = 10.0
_inflight = asyncio.Semaphore(_MAX_INFLIGHT)
_tokens_inflight: set = set()


def _process(body: bytes, trace_id: str, gateway_span_id: str, token_key: str):
    """Parse + sanitize + queue — CPU-bound, run off the loop. None on a bad body."""
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    spans = llm_trace.sanitize_cli_spans(payload, trace_id, gateway_span_id=gateway_span_id)
    return llm_trace.forward_cli_spans(spans, token_key=token_key)


def _declared_too_large(length) -> bool:
    """A Content-Length over the cap — or one that is not plain ASCII digits (`"²".isdigit()` is
    True and `int("²")` raises: a 500 instead of a 413)."""
    if length is None:
        return False
    return not (length.isascii() and length.isdigit()) or int(length) > _MAX_BODY


async def _read_capped(request: Request, cap: int):
    """The body, or None as soon as it passes `cap` (never buffers more than cap + one chunk)."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(llm_trace.CLI_SPAN_PATH, include_in_schema=False)
async def receive_cli_spans(request: Request):
    token = request.headers.get(llm_trace._TOKEN_HEADER)
    scope = llm_trace.verify_token(token)
    if scope is None:
        return JSONResponse({"error": "invalid or expired trace token"}, status_code=401)
    trace_id, gateway_span_id = scope
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse({"error": "OTLP/HTTP JSON only"}, status_code=415)
    if _declared_too_large(request.headers.get("content-length")):
        return JSONResponse({"error": "too large"}, status_code=413)
    if llm_trace.budget_left(token) <= 0:
        return JSONResponse({})             # spent: accept and drop, unread — no retry, no CPU
    if token in _tokens_inflight or _inflight.locked():
        return JSONResponse({"error": "busy"}, status_code=429)
    _tokens_inflight.add(token)
    try:
        async with _inflight:
            try:
                body = await asyncio.wait_for(_read_capped(request, _MAX_BODY), _READ_TIMEOUT)
            except asyncio.TimeoutError:
                return JSONResponse({"error": "body too slow"}, status_code=408)
            if body is None:
                return JSONResponse({"error": "too large"}, status_code=413)
            result = await run_in_threadpool(_process, body, trace_id, gateway_span_id, token)
    finally:
        _tokens_inflight.discard(token)
    if result is None:
        return JSONResponse({"error": "bad json"}, status_code=400)
    return JSONResponse({})                 # an empty ExportTraceServiceResponse
