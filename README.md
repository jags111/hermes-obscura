# hermes-obscura

Hermes Agent browser backend for [Obscura](https://github.com/h4ckf0r0day/obscura), a headless Rust/V8
browser with a CDP endpoint. `browser_exec` drives Obscura instead of Chromium or a paid cloud browser.

* **Spawn mode** (default): every Hermes browser session starts its own `obscura serve` on a free
  127.0.0.1 port. The process is killed when the session closes, when it is reaped after
  `browser.inactivity_timeout`, or when Hermes exits. On Windows the process tree is killed with `taskkill /T`.
* **Attach mode**: set `browser.obscura.url` (or `OBSCURA_CDP_URL`) to a running server
  (`http://127.0.0.1:9222` or `ws://127.0.0.1:9222/devtools/browser`). Hermes never stops a server it attached to.

## Install

Needs Hermes Agent and an Obscura binary ([releases](https://github.com/h4ckf0r0day/obscura/releases);
on Windows `scoop` works too).

```bash
hermes plugins install jags111/hermes-obscura --enable
hermes config set browser.cloud_provider obscura      # "local" switches back to Chromium
```

Manual install: clone into `$HERMES_HOME/plugins/obscura`, then `hermes plugins enable obscura`.

The binary is looked up in this order: the `binary` setting / `OBSCURA_BIN`,
`~/scoop/apps/obscura/current`, `~/scoop/shims`, `~/.cargo/bin`, `~/.local/bin`, `$HERMES_HOME/bin`, then `PATH`.

## Settings

Plugin settings live in `plugins.entries.<plugin-id>.settings` and are declared in `plugin.yaml`, so they
show up in `hermes plugins config <plugin-id>` and in the Desktop app under Settings → Plugins. Changes
apply to the next browser session; no restart needed.

| key | env override | default | effect |
|---|---|---|---|
| `binary` | `OBSCURA_BIN` | auto | path to `obscura` |
| `url` | `OBSCURA_CDP_URL` | "" | non-empty = attach mode |
| `stealth` | `OBSCURA_STEALTH` | false | `--stealth` (TLS impersonation needs a `stealth` feature build) |
| `allow_private_network` | | false | `--allow-private-network` |
| `proxy` | | "" | `--proxy` |
| `user_agent` | | "" | `--user-agent` |
| `extra_args` | | [] | extra `obscura serve` flags, e.g. `["--quiet"]` |
| `ready_timeout` | | 15 | seconds to wait for `/json/version` |

```bash
hermes plugins config hermes-obscura     # interactive editor (id = install dir name; `obscura` for a manual install)
OBSCURA_STEALTH=1 hermes                 # one-off override
```

## Notes

* LAN/localhost URLs still open in Hermes' local Chromium sidecar while
  `browser.auto_local_for_private_urls` is true (the default).
* Obscura is not Chromium. Layout and Web API coverage are partial. Switch back with
  `browser.cloud_provider local` for sites that render wrong.
* Per-session logs: `$HERMES_HOME/cache/browser-use/obscura/<session>.log`.
* `--stealth` on the default (render) build gives a consistent fingerprint only. TLS impersonation and
  tracker blocking need a `*-stealth` release asset. Respect site terms and `robots.txt`.

## Tests

```bash
python -m pip install pytest
python -m pytest                       # unit tests, no Hermes or Obscura needed
OBSCURA_BIN=/path/to/obscura python -m pytest tests/test_integration.py   # real server, CDP round trip
```

CI runs the unit tests on Linux and Windows and the integration tests against the latest Obscura
release (render and stealth builds).

## License

MIT. Obscura itself is Apache-2.0.
