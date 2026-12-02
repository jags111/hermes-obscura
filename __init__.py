"""Obscura browser backend for Hermes Agent."""

from __future__ import annotations


def register(ctx) -> None:
    # Imported lazily so this file also imports cleanly outside its package (pytest collects it as a module).
    from .provider import ObscuraBrowserProvider, set_settings_getter

    set_settings_getter(ctx.get_config)
    ctx.register_browser_provider(ObscuraBrowserProvider())
