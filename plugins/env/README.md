# Environment status

The Rust plugin exposes `environment_status`. Bind an installation to the original
Manager socket through the `YUKI_ENV_MANAGER_SOCKET` environment allowlist.
The tool checks its host-bound operation before dispatch and before returning
the result. Only the readiness flag crosses the plugin boundary. The Manager's
list of other runs and services remains private. A missing Manager yields
`manager_unavailable` on this call; other Host tools remain online.

Commands, the screen, the browser and file copies are not in this program.
`python/src/yuki/sandbox/host_bridge.py` offers them to the Rust Host; the
deployment image installs it from `python/deploy/yuki-plugins.toml`.
`python/src/yuki/emoji/host_bridge.py` is a second plugin of the same image: it keeps
Yuki's stickers in that environment and picks one when the Host asks.
The independent Manager/execd source lock lives in `backend/source.lock.json`.
