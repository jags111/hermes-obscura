"""Integration: spawn a real `obscura serve`, talk CDP over a websocket, tear it down.

Skipped unless an Obscura binary is found (OBSCURA_BIN, PATH or the usual install dirs)."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
import urllib.request
from urllib.parse import urlparse

import pytest

CRLF = "\r\n"
# Captured at import: the `prov` fixture clears OBSCURA_BIN to isolate unit tests.
_OBSCURA_BIN = os.environ.get("OBSCURA_BIN", "")


@pytest.fixture
def real_binary(prov):
    binary = prov.find_obscura_binary({"binary": _OBSCURA_BIN})
    if not binary:
        if os.environ.get("OBSCURA_REQUIRE_INTEGRATION"):
            pytest.fail(f"OBSCURA_REQUIRE_INTEGRATION set but no obscura binary (OBSCURA_BIN={_OBSCURA_BIN!r})")
        pytest.skip("obscura binary not installed")
    return binary


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class _CDP:
    """Minimal RFC 6455 CDP client (stdlib only)."""

    def __init__(self, ws_url: str):
        u = urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode()
        request = CRLF.join([
            f"GET {u.path} HTTP/1.1", f"Host: {u.netloc}", "Upgrade: websocket", "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13", "", ""])
        self.sock.sendall(request.encode())
        end = (CRLF * 2).encode()
        buf = b""
        while end not in buf:
            buf += self.sock.recv(4096)
        head, self.rest = buf.split(end, 1)
        assert b" 101 " in head.split(CRLF.encode(), 1)[0], head[:200]
        self.next_id = 0

    def _read(self, n: int) -> bytes:
        while len(self.rest) < n:
            self.rest += self.sock.recv(65536)
        out, self.rest = self.rest[:n], self.rest[n:]
        return out

    def call(self, method: str, session_id: str | None = None, **params) -> dict:
        self.next_id += 1
        frame = {"id": self.next_id, "method": method, "params": params}
        if session_id:
            frame["sessionId"] = session_id
        payload = json.dumps(frame).encode()
        mask = os.urandom(4)
        n = len(payload)
        header = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        while True:
            b0, b1 = self._read(2)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            data = self._read(length)
            if b0 & 0x0F == 1:
                msg = json.loads(data)
                if msg.get("id") == self.next_id:
                    return msg

    def close(self) -> None:
        self.sock.close()


def test_spawn_eval_close(prov, real_binary, monkeypatch):
    monkeypatch.setenv("OBSCURA_BIN", real_binary)
    p = prov.ObscuraBrowserProvider()
    info = p.create_session("it")
    pid = info["features"]["pid"]
    try:
        assert info["bb_session_id"] in prov._servers
        with urllib.request.urlopen(info["cdp_url"] + "/json/version", timeout=5) as r:
            browser_ws = json.loads(r.read())["webSocketDebuggerUrl"]
        # Same flow Puppeteer/Playwright/browser-use use: browser endpoint + flattened target session.
        cdp = _CDP(browser_ws)
        try:
            target = cdp.call("Target.createTarget", url="about:blank")["result"]["targetId"]
            sid = cdp.call("Target.attachToTarget", targetId=target, flatten=True)["result"]["sessionId"]
            msg = cdp.call("Runtime.evaluate", session_id=sid, expression="6 * 7", returnByValue=True)
        finally:
            cdp.close()
        assert msg.get("result", {}).get("result", {}).get("value") == 42, msg
    finally:
        assert p.close_session(info["bb_session_id"]) is True
    for _ in range(50):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    assert not _pid_alive(pid)
    assert info["bb_session_id"] not in prov._servers


def test_stealth_flag_starts(prov, real_binary, monkeypatch):
    monkeypatch.setenv("OBSCURA_BIN", real_binary)
    monkeypatch.setenv("OBSCURA_STEALTH", "true")
    p = prov.ObscuraBrowserProvider()
    info = p.create_session("stealth")
    try:
        assert info["features"]["stealth"] is True
        assert prov._cdp_ready(info["cdp_url"])
    finally:
        p.close_session(info["bb_session_id"])
