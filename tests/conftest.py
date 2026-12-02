"""Test harness: load the plugin the way Hermes does (package from the repo root) and stub the
one Hermes import (`agent.browser_provider`) when Hermes itself is not on sys.path, so the
suite runs in plain CI."""

from __future__ import annotations

import abc
import importlib
import importlib.util
import socket
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _ensure_hermes_abc() -> None:
    try:
        import agent.browser_provider  # noqa: F401  (real Hermes checkout on sys.path)
        return
    except Exception:
        pass

    class BrowserProvider(abc.ABC):
        @property
        @abc.abstractmethod
        def name(self) -> str: ...

        @property
        def display_name(self) -> str:
            return self.name

        def get_setup_schema(self):
            return {"name": self.display_name, "badge": "", "tag": "", "env_vars": []}

        @abc.abstractmethod
        def is_available(self) -> bool: ...

        @abc.abstractmethod
        def create_session(self, task_id: str) -> dict: ...

        @abc.abstractmethod
        def close_session(self, session_id: str) -> bool: ...

        @abc.abstractmethod
        def emergency_cleanup(self, session_id: str) -> None: ...

    agent = types.ModuleType("agent")
    mod = types.ModuleType("agent.browser_provider")
    mod.BrowserProvider = BrowserProvider
    agent.browser_provider = mod
    sys.modules["agent"] = agent
    sys.modules["agent.browser_provider"] = mod


def _load_plugin():
    _ensure_hermes_abc()
    name = "hermes_obscura_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


PLUGIN = _load_plugin()
PROVIDER_MOD = importlib.import_module("hermes_obscura_under_test.provider")


@pytest.fixture
def plugin():
    return PLUGIN


@pytest.fixture
def prov(monkeypatch, tmp_path):
    """Provider module with config reads and the state dir isolated from the real Hermes home."""
    monkeypatch.setattr(PROVIDER_MOD, "_section", lambda: {})
    monkeypatch.setattr(PROVIDER_MOD, "_state_dir", lambda: tmp_path)
    for var in ("OBSCURA_BIN", "OBSCURA_CDP_URL", "OBSCURA_STEALTH"):
        monkeypatch.delenv(var, raising=False)
    return PROVIDER_MOD


@pytest.fixture
def fake_cdp_server():
    """A loopback HTTP server answering /json/version like `obscura serve`."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/json/version"):
                port = self.server.server_address[1]
                body = ('{"Browser": "Chrome/145.0.0.0", '
                        f'"webSocketDebuggerUrl": "ws://127.0.0.1:{port}/devtools/browser"}}').encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def dead_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
