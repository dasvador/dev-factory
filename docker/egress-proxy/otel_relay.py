"""CLI span relay — how a sandboxed Claude Code CLI reaches the factory's span receiver.

The sandbox networks are `--internal`: no route to the host, where the receiver
(`POST /internal/otel/v1/traces`, app/api/otel_receiver.py) runs. Opening the host port to the
box would open the whole factory API. This relay sits on bridge + both sandbox networks and
forwards exactly ONE thing: a `POST` to that ONE path, to ONE target (`RELAY_TARGET`, default
`host.docker.internal:8888`). Any other method or path is 404 and never leaves the relay.

It does not authenticate: the receiver does (the per-call token in `X-Factory-Trace-Token`, passed
through untouched with the content type). The request it sends is rebuilt from scratch — fixed
path, those two headers, an exact Content-Length — and every connection carries one request.

⚠️ It is reachable by every sandbox container, so it bounds itself (#review: a thread-per-
connection version grew from 17 MB to 404 MB under 200 half-sent bodies, and a peer the
allowlist refuses could still make it buffer 7.5 MB of headers before being told 403):
- the peer address is checked at accept, before a byte is read (`RELAY_ALLOW_FROM`, CIDRs;
  set-but-empty refuses everyone — unset allows all, for tests only);
- at most `MAX_CONN` connections at once (the rest: 503 and closed);
- deadlines: reading the request `DEADLINE`, forwarding it `DEADLINE` again (each its own),
  headers ≤ 16 KB, body ≤ 2 MB.

Standard library only (same image as proxy.py). Run: `python -u /otel_relay.py`.
"""
import asyncio
import ipaddress
import os
import sys

PATH = "/internal/otel/v1/traces"
TARGET = os.environ.get("RELAY_TARGET", "host.docker.internal:8888")
LISTEN_PORT = int(os.environ.get("RELAY_PORT", "4318"))
MAX_BODY = 2 * 1024 * 1024
MAX_HEADER = 16 * 1024
MAX_CONN = int(os.environ.get("RELAY_MAX_CONN", "16"))
DEADLINE = float(os.environ.get("RELAY_DEADLINE", "20"))
_RAW_ALLOW = os.environ.get("RELAY_ALLOW_FROM")
ALLOW_FROM = (None if _RAW_ALLOW is None else
              [ipaddress.ip_network(c.strip()) for c in _RAW_ALLOW.split(",") if c.strip()])
_PASS = ("content-type", "x-factory-trace-token")
_active = 0


def _allowed(ip: str) -> bool:
    if ALLOW_FROM is None:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in ALLOW_FROM)


def _response(code: int, body: bytes = b"", ctype: str = "application/json") -> bytes:
    reason = {200: "OK", 403: "Forbidden", 404: "Not Found", 400: "Bad Request", 413: "Payload Too Large",
              502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout"}.get(code, "Status")
    return (f"HTTP/1.1 {code} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n").encode() + body


class Refuse(Exception):
    def __init__(self, code: int, why: str):
        super().__init__(why)
        self.code = code


async def _read_request(reader: asyncio.StreamReader):
    """(headers dict, body) of one request to PATH — or Refuse."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError:
        raise Refuse(413, "headers too large")
    except asyncio.IncompleteReadError:
        raise Refuse(400, "incomplete headers")
    text = head.decode("latin-1")
    # a bare LF or any control char inside a line would let a header ride inside another
    # (`Content-Type: x\nX-Forwarded-For: …` reached an h11 receiver as two headers; re-review)
    if any((ord(ch) < 0x20 and ch not in "\r\n") or ord(ch) == 0x7F for ch in text) or \
            text.replace("\r\n", "").find("\n") >= 0 or text.replace("\r\n", "").find("\r") >= 0:
        raise Refuse(400, "control characters in the header")
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or parts[0] != "POST" or parts[1] != PATH:
        raise Refuse(404, f"{lines[0][:80]!r}")
    headers = {}
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep:
            raise Refuse(400, "bad header")
        name = name.strip().lower()
        if name in headers and name == "content-length":
            raise Refuse(400, "duplicate content-length")
        headers[name] = value.strip()
    if "transfer-encoding" in headers:
        raise Refuse(413, "chunked bodies are not accepted")
    length = headers.get("content-length", "")
    if not (length.isascii() and length.isdigit() and len(length) <= 7) or int(length) > MAX_BODY:
        raise Refuse(413, "length")
    try:
        body = await reader.readexactly(int(length))
    except asyncio.IncompleteReadError:
        raise Refuse(400, "incomplete body")
    return headers, body


async def _forward(headers, body: bytes) -> bytes:
    host, _, port = TARGET.rpartition(":")
    r, w = await asyncio.open_connection(host, int(port))
    try:
        out = [f"POST {PATH} HTTP/1.1", f"Host: {TARGET}", f"Content-Length: {len(body)}", "Connection: close"]
        out += [f"{name.title()}: {headers[name]}" for name in _PASS if headers.get(name)]
        w.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + body)
        await w.drain()
        out_buf = b""                           # the receiver answers `{}` or a short error
        while len(out_buf) <= 64 * 1024:        # to EOF (we sent Connection: close), capped
            chunk = await r.read(16 * 1024)
            if not chunk:
                break
            out_buf += chunk
        return out_buf[:64 * 1024]
    finally:
        w.close()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    global _active
    peer = (writer.get_extra_info("peername") or ("?", 0))[0]
    try:
        if not _allowed(peer):                      # before reading anything
            print(f"otel-relay {peer} -> 403 peer not allowed", flush=True)
            writer.write(_response(403))
            return
        if _active >= MAX_CONN:
            writer.write(_response(503))
            return
        _active += 1
        try:
            headers, body = await asyncio.wait_for(_read_request(reader), DEADLINE)
            reply = await asyncio.wait_for(_forward(headers, body), DEADLINE)
            writer.write(reply or _response(502))
        except Refuse as refused:
            print(f"otel-relay {peer} -> {refused.code} {refused}", flush=True)
            writer.write(_response(refused.code))
        except asyncio.TimeoutError:
            writer.write(_response(504))
        except Exception as exc:  # noqa: BLE001 — upstream down, bad status, anything: one 502
            print(f"otel-relay {peer} -> 502 {type(exc).__name__}: {exc}", flush=True)
            writer.write(_response(502))
        finally:
            _active -= 1
    finally:
        try:
            await asyncio.wait_for(writer.drain(), 5)
        except Exception:  # noqa: BLE001
            pass
        writer.close()


async def main() -> None:
    server = await asyncio.start_server(handle, "0.0.0.0", LISTEN_PORT, limit=MAX_HEADER)
    print(f"otel relay :{LISTEN_PORT} POST {PATH} -> {TARGET} (from "
          f"{'any' if ALLOW_FROM is None else [str(n) for n in ALLOW_FROM]}, max {MAX_CONN} conn)", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
