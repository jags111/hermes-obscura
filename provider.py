"""Obscura browser provider.

Select with ``browser.cloud_provider: obscura``. Two modes:

* **spawn** (default): each Hermes browser session starts its own ``obscura serve`` on a free loopback
  port and ``browser_exec`` drives it over CDP. The process is killed when the session closes, is reaped
  for inactivity, or Hermes exits.
* **attach**: set the ``url`` setting (or ``OBSCURA_CDP_URL``) to an already running server, e.g.
  ``http://127.0.0.1:9222``. Hermes connects to it and never stops it.

Settings are plugin settings (``plugins.entries.obscura.settings.*``, declared in ``plugin.yaml``'s
``config_schema``; edit with ``hermes plugins config obscura`` or Desktop Settings → Plugins). Env vars
override, handy for one-off runs: ``OBSCURA_BIN``, ``OBSCURA_CDP_URL``, ``OBSCURA_STEALTH``.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from agent.browser_provider import BrowserProvider

logger = logging.getLogger(__name__)

_IS_WIN = os.name == "nt"
_EXE = "obscura.exe" if _IS_WIN else "obscura"
_EXTERNAL_PREFIX = "obscura-ext-"


# ── config ───────────────────────────────────────────────────────────────────────────────────────────

SETTING_KEYS = ("binary", "url", "stealth", "allow_private_network", "proxy", "user_agent", "extra_args",
                "ready_timeout")

# Set by register(): ``key -> value`` reader over this plugin's settings (``ctx.get_config``).
_settings_getter = None


def set_settings_getter(getter) -> None:
    global _settings_getter
    _settings_getter = getter


def _section() -> dict[str, Any]:
    """Current plugin settings (re-read on every session, so edits apply without a restart)."""
    if _settings_getter is None:
        return {}
    out: dict[str, Any] = {}
    for key in SETTING_KEYS:
        try:
            value = _settings_getter(key)
        except Exception as exc:  # config unreadable must never break the provider
            logger.debug("obscura: could not read setting %s: %s", key, exc)
            continue
        if value not in (None, ""):
            out[key] = value
    return out


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _opt(cfg: dict[str, Any], key: str, env: Optional[str] = None, default: Any = None) -> Any:
    if env and os.environ.get(env, "").strip():
        return os.environ[env].strip()
    value = cfg.get(key)
    return default if value in (None, "") else value


def _binary_candidates() -> list[Path]:
    home = Path.home()
    cands = [
        home / "scoop" / "apps" / "obscura" / "current" / _EXE,  # real exe, not the Scoop shim
        home / "scoop" / "shims" / _EXE,
        home / ".cargo" / "bin" / _EXE,
        home / ".local" / "bin" / _EXE,
        home / ".obscura" / _EXE,
    ]
    try:
        from hermes_constants import get_hermes_home
        cands.append(Path(get_hermes_home()) / "bin" / _EXE)
    except Exception:
        pass
    if not _IS_WIN:
        cands += [Path("/usr/local/bin/obscura"), Path("/opt/homebrew/bin/obscura")]
    return cands


def find_obscura_binary(cfg: Optional[dict[str, Any]] = None) -> Optional[str]:
    cfg = _section() if cfg is None else cfg
    explicit = _opt(cfg, "binary", "OBSCURA_BIN")
    if explicit:
        path = Path(os.path.expandvars(os.path.expanduser(str(explicit))))
        return str(path) if path.is_file() else None
    found = next((str(c) for c in _binary_candidates() if c.is_file()), None)
    return found or shutil.which("obscura")


def build_serve_argv(binary: str, cfg: dict[str, Any], port: int, stealth: bool) -> list[str]:
    """argv for one `obscura serve` bound to 127.0.0.1:<port>. Global flags go before the subcommand."""
    argv = [binary]
    if stealth:
        argv.append("--stealth")
    if _truthy(cfg.get("allow_private_network", False)):
        argv.append("--allow-private-network")
    argv += ["serve", "--host", "127.0.0.1", "--port", str(port)]
    if cfg.get("proxy"):
        argv += ["--proxy", str(cfg["proxy"])]
    if cfg.get("user_agent"):
        argv += ["--user-agent", str(cfg["user_agent"])]
    extra = cfg.get("extra_args") or []
    if isinstance(extra, str):
        extra = extra.split()
    argv += [str(a) for a in extra]
    return argv


# ── process bookkeeping ──────────────────────────────────────────────────────────────────────────────

@dataclass
class _Server:
    session_id: str
    port: int
    proc: subprocess.Popen
    log_path: Path

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


_servers: dict[str, _Server] = {}
_lock = threading.Lock()


def _state_dir() -> Path:
    try:
        from hermes_constants import get_hermes_home
        base = Path(get_hermes_home()) / "cache" / "browser-use" / "obscura"
    except Exception:
        base = Path.home() / ".hermes" / "cache" / "browser-use" / "obscura"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_base(url: str) -> str:
    """ws://h:p/devtools/browser or http://h:p[/...] → http://h:p"""
    from urllib.parse import urlparse
    p = urlparse(url if "://" in url else f"http://{url}")
    scheme = "https" if p.scheme in ("https", "wss") else "http"
    return f"{scheme}://{p.netloc}"


def _cdp_ready(base: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"{base}/json/version", timeout=timeout) as resp:
            return bool(json.loads(resp.read().decode("utf-8", "replace")).get("webSocketDebuggerUrl"))
    except Exception:
        return False


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if _IS_WIN:
            # /T takes obscura-worker children (and a Scoop shim's real exe) down with it.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=10, check=False)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except Exception as exc:
        logger.debug("obscura: kill pid %s failed (%s); falling back to proc.kill", proc.pid, exc)
        try:
            proc.kill()
        except Exception:
            pass


def _stop(session_id: str) -> bool:
    with _lock:
        server = _servers.pop(session_id, None)
    if server is None:
        return False
    _kill(server.proc)
    return True


@atexit.register
def _stop_all() -> None:
    for sid in list(_servers):
        _stop(sid)


# ── provider ─────────────────────────────────────────────────────────────────────────────────────────

class ObscuraBrowserProvider(BrowserProvider):
    """Local Obscura engine exposed to Hermes through the cloud-provider slot."""

    @property
    def name(self) -> str:
        return "obscura"

    @property
    def display_name(self) -> str:
        return "Obscura (local)"

    def is_available(self) -> bool:
        cfg = _section()
        return bool(_opt(cfg, "url", "OBSCURA_CDP_URL")) or find_obscura_binary(cfg) is not None

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": self.display_name,
            "badge": "free",
            "tag": "Local Rust/V8 headless engine over CDP, optional --stealth",
            "env_vars": [],
        }

    # -- lifecycle --

    def create_session(self, task_id: str) -> dict[str, object]:
        cfg = _section()
        stealth = _truthy(_opt(cfg, "stealth", "OBSCURA_STEALTH", False))
        session_name = f"hermes_{task_id}_{uuid.uuid4().hex[:8]}"

        url = _opt(cfg, "url", "OBSCURA_CDP_URL")
        if url:
            base = _http_base(str(url))
            if not _cdp_ready(base, timeout=3.0):
                raise RuntimeError(f"Obscura server at {url} is not answering /json/version. "
                                   "Start it with `obscura serve --port 9222` or clear browser.obscura.url.")
            logger.info("obscura: attached session %s to %s", session_name, base)
            return {"session_name": session_name, "bb_session_id": f"{_EXTERNAL_PREFIX}{uuid.uuid4().hex[:8]}",
                    "cdp_url": base, "features": {"obscura": True, "attached": True, "stealth": stealth}}

        binary = find_obscura_binary(cfg)
        if binary is None:
            raise ValueError("Obscura binary not found. Install it (https://github.com/h4ckf0r0day/obscura/releases) "
                             "and put it on PATH, or set browser.obscura.binary / OBSCURA_BIN.")

        port = _free_port()
        sid = f"obscura-{port}-{uuid.uuid4().hex[:6]}"
        state = _state_dir()
        log_path = state / f"{sid}.log"

        argv = build_serve_argv(binary, cfg, port, stealth)
        popen_kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT}
        if _IS_WIN:
            popen_kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw["start_new_session"] = True

        log_fh = open(log_path, "wb")
        try:
            proc = subprocess.Popen(argv, stdout=log_fh, **popen_kw)
        except OSError as exc:
            log_fh.close()
            raise RuntimeError(f"Failed to start Obscura ({binary}): {exc}") from exc
        log_fh.close()  # child keeps its own handle

        server = _Server(sid, port, proc, log_path)
        deadline = time.monotonic() + float(cfg.get("ready_timeout") or 15)
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if _cdp_ready(server.cdp_url, timeout=0.5):
                with _lock:
                    _servers[sid] = server
                logger.info("obscura: session %s → %s (pid %s, stealth=%s)", session_name, server.cdp_url,
                            proc.pid, stealth)
                return {"session_name": session_name, "bb_session_id": sid, "cdp_url": server.cdp_url,
                        "features": {"obscura": True, "stealth": stealth, "pid": proc.pid}}
            time.sleep(0.1)

        _kill(proc)
        tail = ""
        try:
            tail = log_path.read_text("utf-8", "replace")[-1500:]
        except OSError:
            pass
        raise RuntimeError(f"Obscura did not expose CDP on port {port} (exit={proc.poll()}). Log tail:\n{tail}")

    def close_session(self, session_id: str) -> bool:
        if str(session_id).startswith(_EXTERNAL_PREFIX):
            return True  # attached server is not ours to stop
        try:
            stopped = _stop(session_id)
            if not stopped:
                logger.debug("obscura: close for unknown session %s", session_id)
            return True
        except Exception as exc:
            logger.warning("obscura: failed closing %s: %s", session_id, exc)
            return False

    def emergency_cleanup(self, session_id: str) -> None:
        try:
            self.close_session(session_id)
        except Exception:
            pass
