"""Allowlist-only HTTP CONNECT proxy — the sandbox network's single exit.

Sits on both the `--internal` sandbox network and the default bridge. A sandbox
container can only open TCP tunnels to `host:port` pairs listed in `EGRESS_ALLOW`
(comma-separated, default `api.anthropic.com:443`). Everything else gets 403 and
never leaves the box. Plain (non-CONNECT) requests are refused: the CLI only needs
HTTPS, and a forwarding GET would be a second exit to audit.

TLS stays end-to-end between the CLI and the API — this proxy moves bytes, it does
not terminate TLS, so certificate checks inside the container are untouched.

stdlib only. Runs as: `EGRESS_ALLOW=api.anthropic.com:443 PORT=3128 python proxy.py`
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Iterable, Optional, Set, Tuple

DEFAULT_ALLOW = "api.anthropic.com:443"
_MAX_HEADER_BYTES = 16 * 1024


def parse_allowlist(raw: Optional[str]) -> Set[Tuple[str, int]]:
    out: Set[Tuple[str, int]] = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        host, sep, port = item.rpartition(":")
        if not sep or not port.isdigit():
            raise ValueError(f"EGRESS_ALLOW entry must be host:port, got {item!r}")
        out.add((host.lower(), int(port)))
    return out


def parse_connect_line(line: bytes) -> Optional[Tuple[str, int]]:
    """`CONNECT host:port HTTP/1.x` → (host, port); anything else → None."""
    parts = line.strip().split()
    if len(parts) != 3 or parts[0].upper() != b"CONNECT" or not parts[2].upper().startswith(b"HTTP/1."):
        return None
    host, sep, port = parts[1].decode("latin-1").rpartition(":")
    if not sep or not port.isdigit():
        return None
    return host.strip("[]").lower(), int(port)


def _log(msg: str) -> None:
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _reply(writer: asyncio.StreamWriter, status: str) -> None:
    writer.write(f"HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode())
    try:
        await writer.drain()
    finally:
        writer.close()


class Proxy:
    def __init__(self, allow: Iterable[Tuple[str, int]]) -> None:
        self.allow = set(allow)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        try:
            first = await asyncio.wait_for(reader.readline(), timeout=10)
            # drain headers (bounded) — we do not honour any of them
            seen = len(first)
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                seen += len(line)
                if line in (b"\r\n", b"\n", b"") or seen > _MAX_HEADER_BYTES:
                    break
        except (asyncio.TimeoutError, ConnectionError):
            writer.close()
            return

        target = parse_connect_line(first)
        if target is None:
            _log(f"DENY method peer={peer} line={first[:80]!r}")
            await _reply(writer, "405 Method Not Allowed")
            return
        if target not in self.allow:
            _log(f"DENY target peer={peer} target={target[0]}:{target[1]}")
            await _reply(writer, "403 Forbidden")
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(*target), timeout=15)
        except (OSError, asyncio.TimeoutError) as exc:
            _log(f"FAIL upstream target={target[0]}:{target[1]} err={exc}")
            await _reply(writer, "502 Bad Gateway")
            return
        _log(f"ALLOW peer={peer} target={target[0]}:{target[1]}")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))


async def serve(host: str, port: int, allow: Iterable[Tuple[str, int]]) -> asyncio.AbstractServer:
    proxy = Proxy(allow)
    return await asyncio.start_server(proxy.handle, host, port)


async def main() -> None:
    allow = parse_allowlist(os.environ.get("EGRESS_ALLOW", DEFAULT_ALLOW))
    port = int(os.environ.get("PORT", "3128"))
    server = await serve("0.0.0.0", port, allow)
    _log(f"egress-proxy listening on :{port} allow={sorted(allow)}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
