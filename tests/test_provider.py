"""Unit tests: no Obscura binary needed."""

from __future__ import annotations

import os
import sys

import pytest


class FakeCtx:
    def __init__(self, settings=None):
        self.providers = []
        self.settings = settings or {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_browser_provider(self, provider):
        self.providers.append(provider)


def test_register_adds_one_obscura_provider(plugin):
    ctx = FakeCtx()
    plugin.register(ctx)
    assert [p.name for p in ctx.providers] == ["obscura"]


def test_settings_come_from_ctx_get_config(plugin, monkeypatch):
    import importlib
    prov = importlib.import_module("hermes_obscura_under_test.provider")
    monkeypatch.setattr(prov, "_settings_getter", None)
    plugin.register(FakeCtx({"stealth": True, "proxy": "", "extra_args": ["--quiet"], "bogus": 1}))
    assert prov._section() == {"stealth": True, "extra_args": ["--quiet"]}


def test_settings_reader_errors_are_swallowed(prov, monkeypatch):
    monkeypatch.undo()  # drop the fixture's _section stub
    def boom(key):
        raise RuntimeError("config unreadable")
    monkeypatch.setattr(prov, "_settings_getter", boom)
    assert prov._section() == {}


def test_setup_schema_has_no_secrets(prov):
    schema = prov.ObscuraBrowserProvider().get_setup_schema()
    assert schema["env_vars"] == [] and schema["badge"] == "free"


@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:9222", "http://127.0.0.1:9222"),
    ("http://127.0.0.1:9222/json/version", "http://127.0.0.1:9222"),
    ("ws://127.0.0.1:9222/devtools/browser", "http://127.0.0.1:9222"),
    ("wss://obscura.example:443/devtools/browser", "https://obscura.example:443"),
    ("127.0.0.1:9222", "http://127.0.0.1:9222"),
])
def test_http_base(prov, url, expected):
    assert prov._http_base(url) == expected


def test_argv_minimal(prov):
    assert prov.build_serve_argv("obscura", {}, 5555, False) == [
        "obscura", "serve", "--host", "127.0.0.1", "--port", "5555"]


def test_argv_full(prov):
    cfg = {"allow_private_network": True, "proxy": "http://p:8080", "user_agent": "UA/1",
           "extra_args": "--quiet --workers 2"}
    argv = prov.build_serve_argv("obscura", cfg, 5555, True)
    serve = argv.index("serve")
    # global flags precede the subcommand
    assert set(argv[1:serve]) == {"--stealth", "--allow-private-network"}
    assert argv[serve:] == ["serve", "--host", "127.0.0.1", "--port", "5555", "--proxy", "http://p:8080",
                            "--user-agent", "UA/1", "--quiet", "--workers", "2"]


def test_argv_extra_args_list(prov):
    argv = prov.build_serve_argv("obscura", {"extra_args": ["--quiet", 3]}, 1, False)
    assert argv[-2:] == ["--quiet", "3"]


def test_binary_from_env(prov, monkeypatch, tmp_path):
    exe = tmp_path / "obscura-custom"
    exe.write_text("")
    monkeypatch.setenv("OBSCURA_BIN", str(exe))
    assert prov.find_obscura_binary({}) == str(exe)


def test_explicit_missing_binary_is_none(prov, monkeypatch, tmp_path):
    monkeypatch.setenv("OBSCURA_BIN", str(tmp_path / "nope"))
    assert prov.find_obscura_binary({}) is None


def test_config_binary_beats_search(prov, tmp_path):
    exe = tmp_path / "ob"
    exe.write_text("")
    assert prov.find_obscura_binary({"binary": str(exe)}) == str(exe)


def test_unavailable_without_binary_or_url(prov, monkeypatch, tmp_path):
    monkeypatch.setattr(prov, "_binary_candidates", lambda: [])
    monkeypatch.setattr(prov.shutil, "which", lambda *_a, **_k: None)
    assert prov.ObscuraBrowserProvider().is_available() is False


def test_available_with_url_only(prov, monkeypatch):
    monkeypatch.setattr(prov, "_binary_candidates", lambda: [])
    monkeypatch.setattr(prov.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setenv("OBSCURA_CDP_URL", "http://127.0.0.1:9222")
    assert prov.ObscuraBrowserProvider().is_available() is True


def test_missing_binary_raises_value_error(prov, monkeypatch, tmp_path):
    monkeypatch.setenv("OBSCURA_BIN", str(tmp_path / "nope"))
    with pytest.raises(ValueError, match="binary not found"):
        prov.ObscuraBrowserProvider().create_session("t")


def test_attach_mode(prov, monkeypatch, fake_cdp_server):
    port = fake_cdp_server.rsplit(":", 1)[1]
    monkeypatch.setenv("OBSCURA_CDP_URL", f"ws://127.0.0.1:{port}/devtools/browser")
    monkeypatch.setenv("OBSCURA_STEALTH", "1")
    p = prov.ObscuraBrowserProvider()
    info = p.create_session("task")
    assert info["cdp_url"] == fake_cdp_server
    assert info["bb_session_id"].startswith(prov._EXTERNAL_PREFIX)
    assert info["features"] == {"obscura": True, "attached": True, "stealth": True}
    assert set(info) >= {"session_name", "bb_session_id", "cdp_url", "features"}
    assert p.close_session(info["bb_session_id"]) is True
    assert prov._cdp_ready(fake_cdp_server)  # attached server is left running


def test_attach_to_dead_server_raises(prov, monkeypatch, dead_port):
    monkeypatch.setenv("OBSCURA_CDP_URL", f"http://127.0.0.1:{dead_port}")
    with pytest.raises(RuntimeError, match="not answering"):
        prov.ObscuraBrowserProvider().create_session("t")


def test_close_and_cleanup_never_raise(prov, monkeypatch):
    p = prov.ObscuraBrowserProvider()
    assert p.close_session("obscura-unknown") is True
    monkeypatch.setattr(prov, "_stop", lambda _sid: (_ for _ in ()).throw(OSError("boom")))
    assert p.close_session("obscura-x") is False
    p.emergency_cleanup("obscura-x")  # must not raise


def test_spawn_failure_reports_log_tail(prov, monkeypatch, tmp_path):
    """A binary that exits immediately: create_session must kill/raise with the log tail, not hang."""
    script = tmp_path / "fake_obscura.py"
    script.write_text("import sys; print('fake obscura failed to bind'); sys.exit(3)\n")
    if os.name == "nt":
        exe = tmp_path / "fake.cmd"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        exe = tmp_path / "fake.sh"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        exe.chmod(0o755)
    monkeypatch.setenv("OBSCURA_BIN", str(exe))
    monkeypatch.setattr(prov, "_section", lambda: {"ready_timeout": 5})
    with pytest.raises(RuntimeError, match="fake obscura failed to bind"):
        prov.ObscuraBrowserProvider().create_session("t")
    assert prov._servers == {}
