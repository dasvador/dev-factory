"""MySQL relay — the chat sandbox's only way to a database, and only as a project reader.

The sandbox networks are `--internal`: no route out. The egress proxy only tunnels HTTPS
CONNECT to an allowlist, which a MySQL client cannot use. Chat / Q&A code mode must still
read its project's DB (read-only account `factory_ro_p{id}`, app/services/local_app_db.py), so
this relay sits on bridge + the chat sandbox network and forwards to exactly ONE TARGET
(`host.docker.internal:3306` = the factory host's MySQL on Docker Desktop).

⚠️ A plain TCP relay is not enough: MySQL sees the relay's connections as coming from the
host, so every `user@localhost` account (root included) became reachable from the box —
reproduced in review. So the relay reads the MySQL handshake and admits only a username that
matches RELAY_ALLOW_USER (default `factory_ro_p<digits>`):

1. Server greeting → client, with CLIENT_SSL and CLIENT_COMPRESS cleared. A client that would
   have upgraded to TLS now sends its HandshakeResponse41 in the clear, so the username is
   readable; without compression every later packet stays readable too. (Auth then relies
   on caching_sha2's fast-auth cache — see docs/architecture/sandbox-execution.md.)
2. Client's first packet: refused if it still asks for SSL or compression, is not protocol
   4.1, or names any other user. Otherwise forwarded.
3. After that the client → server direction is still read packet by packet: a command
   packet (sequence id 0) that is COM_CHANGE_USER ends the connection — otherwise a session
   authenticated as the reader could re-authenticate as any other account (re-review).
   Server → client is piped untouched.

RELAY_ALLOW_FROM (a CIDR, set by scripts/sandbox.sh to the chat network's subnet) refuses
peers from anywhere else: the relay also sits on the default bridge to reach the host.

This is parsing a fixed binary layout, not matching text. Standard library only (same image
as proxy.py). Every connection is logged.
"""
import ipaddress
import os
import re
import socket
import struct
import sys
import threading

TARGET = os.environ.get("RELAY_TARGET", "host.docker.internal:3306")
LISTEN_PORT = int(os.environ.get("RELAY_PORT", "3306"))
IDLE_TIMEOUT = float(os.environ.get("RELAY_IDLE_TIMEOUT", "600"))
ALLOW_USER = re.compile(os.environ.get("RELAY_ALLOW_USER") or r"factory_ro_p[0-9]+")
# unset = any peer (tests); set = that CIDR only — set-but-empty admits nobody (fail closed)
_RAW_ALLOW = os.environ.get("RELAY_ALLOW_FROM")
ALLOW_FROM = (None if _RAW_ALLOW is None else
              ipaddress.ip_network(_RAW_ALLOW.strip()) if _RAW_ALLOW.strip() else ipaddress.ip_network("0.0.0.0/32"))

CLIENT_COMPRESS = 0x00000020
CLIENT_PROTOCOL_41 = 0x00000200
CLIENT_SSL = 0x00000800
COM_CHANGE_USER = 0x11


class Refused(Exception):
    pass


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise Refused("connection closed during handshake")
        buf += chunk
    return buf


def read_packet(sock: socket.socket):
    """(sequence id, payload) of one MySQL packet."""
    header = _recv_exact(sock, 4)
    length = header[0] | header[1] << 8 | header[2] << 16
    return header[3], _recv_exact(sock, length)


def packet(seq: int, payload: bytes) -> bytes:
    n = len(payload)
    return bytes((n & 0xFF, n >> 8 & 0xFF, n >> 16 & 0xFF, seq)) + payload


def strip_ssl(greeting: bytes) -> bytes:
    """The HandshakeV10 payload with CLIENT_SSL and CLIENT_COMPRESS cleared (lower flags)."""
    if not greeting or greeting[0] != 10:
        raise Refused("not a protocol-10 greeting")
    end = greeting.index(b"\0", 1)                 # server version, NUL-terminated
    flags_at = end + 1 + 4 + 8 + 1                 # conn id, auth-data part 1, filler
    lower = struct.unpack_from("<H", greeting, flags_at)[0]
    return greeting[:flags_at] + struct.pack("<H", lower & ~(CLIENT_SSL | CLIENT_COMPRESS) & 0xFFFF) + greeting[flags_at + 2:]


def username_of(response: bytes) -> str:
    """The username in a HandshakeResponse41; Refused for SSLRequest / pre-4.1 / malformed."""
    if len(response) < 33:
        raise Refused("short handshake response (SSLRequest?)")
    caps = struct.unpack_from("<I", response, 0)[0]
    if caps & CLIENT_SSL:
        raise Refused("client asked for SSL")
    if caps & CLIENT_COMPRESS:
        raise Refused("client asked for compression")
    if not caps & CLIENT_PROTOCOL_41:
        raise Refused("pre-4.1 client")
    end = response.find(b"\0", 32)
    if end < 0:
        raise Refused("unterminated username")
    return response[32:end].decode("utf-8", "replace")


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _pipe_commands(client: socket.socket, upstream: socket.socket) -> None:
    """Client → server, one packet at a time: refuse COM_CHANGE_USER at a command start."""
    try:
        while True:
            seq, payload = read_packet(client)
            if seq == 0 and payload[:1] == bytes((COM_CHANGE_USER,)):
                print("relay COM_CHANGE_USER refused — closing", flush=True)
                break
            upstream.sendall(packet(seq, payload))
    except (Refused, OSError):
        pass
    finally:
        for s in (client, upstream):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _handle(client: socket.socket, addr) -> None:
    if ALLOW_FROM is not None and ipaddress.ip_address(addr[0]) not in ALLOW_FROM:
        print(f"relay {addr[0]} REFUSED (not in {ALLOW_FROM})", flush=True)
        client.close()
        return
    host, _, port = TARGET.rpartition(":")
    try:
        upstream = socket.create_connection((host, int(port)), timeout=10)
    except OSError as exc:
        print(f"relay {addr[0]} -> {TARGET} FAILED {exc}", flush=True)
        client.close()
        return
    try:
        for s in (client, upstream):
            s.settimeout(30)
        seq, greeting = read_packet(upstream)
        client.sendall(packet(seq, strip_ssl(greeting)))
        seq, response = read_packet(client)
        user = username_of(response)
        if not ALLOW_USER.fullmatch(user):
            raise Refused(f"user {user!r} not allowed")
        upstream.sendall(packet(seq, response))
    except (Refused, OSError, ValueError, struct.error) as exc:
        print(f"relay {addr[0]} -> {TARGET} REFUSED {exc}", flush=True)
        client.close()
        upstream.close()
        return
    print(f"relay {addr[0]} -> {TARGET} user={user}", flush=True)
    for s in (client, upstream):
        s.settimeout(IDLE_TIMEOUT)
    threading.Thread(target=_pipe_commands, args=(client, upstream), daemon=True).start()
    _pipe(upstream, client)
    client.close()
    upstream.close()


def main() -> int:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", LISTEN_PORT))
    srv.listen(64)
    print(f"mysql relay :{LISTEN_PORT} -> {TARGET} (users {ALLOW_USER.pattern}, from {ALLOW_FROM or 'any'})", flush=True)
    while True:
        client, addr = srv.accept()
        threading.Thread(target=_handle, args=(client, addr), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
