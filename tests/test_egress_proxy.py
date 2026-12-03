"""docker/egress-proxy/proxy.py — the sandbox network's only exit.

Real sockets on loopback: an echo server stands in for api.anthropic.com. The
allowlist is the whole security claim, so both sides of it are exercised.
"""
import asyncio
import importlib.util
from pathlib import Path

import pytest

PROXY_PATH = Path(__file__).resolve().parent.parent / "docker" / "egress-proxy" / "proxy.py"
SPEC = importlib.util.spec_from_file_location("egress_proxy", PROXY_PATH)
proxy_mod = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(proxy_mod)


def test_allowlist_parsing():
    assert proxy_mod.parse_allowlist("api.anthropic.com:443, Registry.NPMJS.org:443 ,") == {
        ("api.anthropic.com", 443), ("registry.npmjs.org", 443)}
    assert proxy_mod.parse_allowlist("") == set()
    with pytest.raises(ValueError):
        proxy_mod.parse_allowlist("api.anthropic.com")


def test_connect_line_parsing():
    assert proxy_mod.parse_connect_line(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n") == ("api.anthropic.com", 443)
    assert proxy_mod.parse_connect_line(b"GET http://x/ HTTP/1.1\r\n") is None
    assert proxy_mod.parse_connect_line(b"CONNECT nope HTTP/1.1\r\n") is None
    assert proxy_mod.parse_connect_line(b"") is None


async def _echo_server():
    async def handle(r, w):
        data = await r.read(1024)
        w.write(b"echo:" + data)
        await w.drain()
        w.close()
    return await asyncio.start_server(handle, "127.0.0.1", 0)


async def _connect_via_proxy(proxy_port, target, payload=b""):
    r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
    w.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    await w.drain()
    status = await r.readline()
    body = b""
    if status.startswith(b"HTTP/1.1 200"):
        while (await r.readline()) not in (b"\r\n", b""):
            pass
        w.write(payload)
        await w.drain()
        body = await r.read(1024)
    w.close()
    return status, body


def test_allowed_target_is_tunneled_and_others_are_refused():
    async def scenario():
        echo = await _echo_server()
        echo_port = echo.sockets[0].getsockname()[1]
        server = await proxy_mod.serve("127.0.0.1", 0, {("127.0.0.1", echo_port)})
        proxy_port = server.sockets[0].getsockname()[1]
        try:
            status, body = await _connect_via_proxy(proxy_port, f"127.0.0.1:{echo_port}", b"ping")
            assert status.startswith(b"HTTP/1.1 200"), status
            assert body == b"echo:ping"

            # same host, a port not on the list → refused before any upstream connect
            status, _ = await _connect_via_proxy(proxy_port, f"127.0.0.1:{echo_port + 1}")
            assert status.startswith(b"HTTP/1.1 403"), status

            status, _ = await _connect_via_proxy(proxy_port, "github.com:443")
            assert status.startswith(b"HTTP/1.1 403"), status

            # plain forwarding is not offered at all
            r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
            w.write(b"GET http://github.com/ HTTP/1.1\r\nHost: github.com\r\n\r\n")
            await w.drain()
            status = await r.readline()
            w.close()
            assert status.startswith(b"HTTP/1.1 405"), status
        finally:
            server.close()
            echo.close()
            await server.wait_closed()
            await echo.wait_closed()

    asyncio.run(scenario())
