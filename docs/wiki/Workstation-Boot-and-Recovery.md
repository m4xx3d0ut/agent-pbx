# Workstation services and recovery

> **Applies to:** Agent PBX 2.9.x
> **Last reviewed:** 2026-12-16

Run the Agent PBX daemon and its dedicated tmux server as separate services under
the same workstation account. They share one private socket and a persistent
Agent PBX state directory. Codex history remains in that account's Codex home.
The TUI is a client and can open from any terminal after daemon authentication
and tmux adoption pass. Start optional WorkerBee providers through their own
supervisors when a project needs them.

## Before installing services

- Install the same Agent PBX build for daemon and TUI. Use absolute paths for
  Agent PBX, tmux, and Codex. The examples bind the daemon to loopback.
- Run the guided setup. Provision a strong private controller bearer and
  supply it as `AGENT_PBX_TOKEN` to the daemon and TUI through the account's
  protected configuration. Keep the TUI server address on the chosen loopback
  port. Pin the Codex executable with `AGENT_PBX_CODEX_BIN` in the service
  environment and `AGENT_PBX_TUI_CODEX_BIN` for the TUI when their PATHs differ.
- Use the existing durable state root when migrating a workstation. First
  follow the drain and backup sequence below and stop the previous manager.
  Give one daemon and one tmux server exclusive ownership of the selected state
  root and socket.
- Use a local persistent filesystem for the database, Codex history, and project
  checkouts. Use a private runtime directory for the socket. Preserve the
  account's existing credential storage and restrict service configuration to
  the workstation owner.

## Linux with systemd user services

Place these two units in `~/.config/systemd/user`. Adjust binary and state paths
to match your installation. Load the bearer and any other private environment
settings from a mode `0600` systemd `EnvironmentFile=` in a user drop-in. Keep
the TUI on the same controller credential.

`agent-pbx-tmux.service`

```ini
[Unit]
Description=Agent PBX managed tmux

[Service]
Type=exec
RuntimeDirectory=agent-pbx
RuntimeDirectoryMode=0700
ExecStart=/usr/bin/tmux -D -f /dev/null -S %t/agent-pbx/runtime-tmux.sock
Restart=on-failure
```

`agent-pbx.service`

```ini
[Unit]
Description=Agent PBX
Requires=agent-pbx-tmux.service
After=agent-pbx-tmux.service

[Service]
Type=exec
Environment=AGENT_PBX_TMUX_BIN=/usr/bin/tmux
Environment=AGENT_PBX_TMUX_RUNTIME_SOCKET=%t/agent-pbx/runtime-tmux.sock
Environment=AGENT_PBX_TUI_TMUX_RUNTIME_SERVER_MODE=dedicated
Environment=AGENT_PBX_MANAGED_TMUX_ADOPT=1
ExecStartPre=/bin/sh -c 'for n in 1 2 3 4 5 6 7 8 9 10; do /usr/bin/tmux -S %t/agent-pbx/runtime-tmux.sock display-message -p "#{pid}" >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'
ExecStart=%h/.local/agent-pbx/bin/agent-pbx mcp serve --host 127.0.0.1 --port 8765 --state-root %h/.local/state/agent-pbx
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now agent-pbx.service
systemctl --user status agent-pbx.service agent-pbx-tmux.service
journalctl --user -b -u agent-pbx.service -u agent-pbx-tmux.service
/usr/bin/tmux -S "${XDG_RUNTIME_DIR}/agent-pbx/runtime-tmux.sock" list-sessions
```

Enable lingering with the host administrator when the user service must start
before login. Verify with `loginctl show-user "$(id -u)" -p Linger`. Check the
machine's storage and login requirements for that account first. For a control
plane restart, use `systemctl --user restart agent-pbx.service` after draining
writers. Restarting the tmux unit ends its PTYs.

## Apple silicon macOS with LaunchAgents

This is an installation template based on Apple launchd documentation.
Validate it on your macOS release and account before relying on it for recovery.
Run Agent PBX, Codex, and tmux natively in the logged-in user's GUI domain. A
user LaunchAgent starts at sign-in. Encrypted-home access and Docker Desktop
startup also depend on the account's login and settings.

Create two plists in `~/Library/LaunchAgents` with the following keys. Replace
`ACCOUNT` and the executable paths with absolute values. Launchd
`ProgramArguments` contains one string per argument and performs no shell
tilde expansion.

| Key | `org.example.agent-pbx.tmux` | `org.example.agent-pbx.daemon` |
| --- | --- | --- |
| `Label` | `org.example.agent-pbx.tmux` | `org.example.agent-pbx.daemon` |
| `ProgramArguments` | `/opt/homebrew/bin/tmux`, `-D`, `-f`, `/dev/null`, `-S`, `/Users/ACCOUNT/.apbx/run/tmux.sock` | `/Users/ACCOUNT/.local/agent-pbx/bin/start-pbx` |
| `RunAtLoad` | Boolean true | Boolean true |
| `KeepAlive` | Boolean true | Boolean true |
| `ThrottleInterval` | Integer 5 | Integer 5 |

Create the socket directory with mode `0700`. Save this executable wrapper as
`start-pbx`, replacing the installation paths. Provision the controller bearer
through the account's protected configuration before the wrapper starts the
daemon. If a wrapper reads it from a file, restrict the file to mode `0600` and
export only the value needed by the daemon. The wait joins the daemon to the
tmux service even when launchd starts the jobs concurrently.

```sh
#!/bin/sh
set -eu
export AGENT_PBX_TMUX_BIN=/opt/homebrew/bin/tmux
export AGENT_PBX_TMUX_RUNTIME_SOCKET="$HOME/.apbx/run/tmux.sock"
export AGENT_PBX_TUI_TMUX_RUNTIME_SERVER_MODE=dedicated
export AGENT_PBX_MANAGED_TMUX_ADOPT=1
# Set AGENT_PBX_CODEX_BIN to the installed Codex executable when needed.
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if "$AGENT_PBX_TMUX_BIN" -S "$AGENT_PBX_TMUX_RUNTIME_SOCKET" display-message -p '#{pid}' >/dev/null 2>&1; then
        exec "$HOME/.local/agent-pbx/bin/agent-pbx" mcp serve \
            --host 127.0.0.1 --port 8765 --state-root "$HOME/.local/state/agent-pbx"
    fi
    sleep 1
done
exit 1
```

```sh
install -d -m 0700 "$HOME/.apbx/run"
domain="gui/$(id -u)"
for service in tmux daemon; do
    plist="$HOME/Library/LaunchAgents/org.example.agent-pbx.$service.plist"
    plutil -lint "$plist" && launchctl bootstrap "$domain" "$plist" || exit 1
done
launchctl print "$domain/org.example.agent-pbx.daemon"
/opt/homebrew/bin/tmux -S "$HOME/.apbx/run/tmux.sock" list-sessions
```

Use `launchctl bootout "$domain/org.example.agent-pbx.daemon"` to stop that
job for migration. Use `launchctl kickstart -k` with the full daemon service
target after draining when a daemon-only restart is needed.

For a local WorkerBee OSS provider, use a supported runtime and confirm
provider readiness independently. Docker Desktop offers a start-at-sign-in
setting. With a remote PaaS appliance, configure the approved endpoint and
trust material. A macOS container runtime involves a separate Linux VM
boundary. Qualify WorkerBee storage, network, and socket behavior on that
runtime before selecting it for service startup.

[Apple LaunchAgent job documentation](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) ·
[Docker Desktop settings](https://docs.docker.com/desktop/settings-and-maintenance/settings/) ·
[Apple container technical overview](https://github.com/apple/container/blob/main/docs/technical-overview.md)

## Verify before opening the TUI

Run the matching installed binary and check that the daemon and TUI versions
agree. Read `/healthz` on the configured origin for the daemon version and
check `/v1/auth/check` with the same private bearer the TUI uses. With managed
tmux adoption enabled, confirm `managed_tmux_startup.state` is `ready` in that
health response. Compare the server and socket identity across a daemon-only
restart. Run `list-sessions` against the explicit managed socket as shown above. A successful
empty list is a ready server. Run `agent-pbx doctor` with the same state root
and port to check the managed tmux executable. A missing credential, version
mismatch, or wrong socket must be resolved before touching any retained
session. Give the TUI the matching controller bearer, dedicated mode, and
`AGENT_PBX_TMUX_RUNTIME_SOCKET` through its private configuration, then open
it on that address.

```sh
"$HOME/.local/agent-pbx/bin/agent-pbx" tui --server http://127.0.0.1:8765
```

## Planned reboot

1. Finish or save work at a known turn boundary. Return managed terminals to
   View. Verify zero writers and zero stopping mappings in the controller's
   managed runtime inventory. Settle protected requests and uncertain delivery
   or deployment operations before stopping the associated services.
2. If a provider or project needs consistent rollback state, drain it through
   its supported supervisor and capture its checkpoint. For a daemon upgrade,
   follow the database and package snapshot sequence in
   [Packaging, Releases, and Upgrades](Packaging-Releases-and-Upgrades.md).
3. Use the normal operating-system reboot. After login, confirm expected
   storage is mounted and writable. Verify the configured service manager,
   daemon version and authentication, and the configured managed tmux socket.
   A fresh managed tmux server can have zero sessions.
4. Open one TUI in View. Check the roster, then verify the retained thread and
   new live pane mapping as you resume each identity. Pane numbers can change
   after a reboot. Outer tmux layouts may be restored independently.

## Unexpected power loss or unavailable WorkerBee

1. Repeat the host, daemon, and managed socket checks above. Use current-boot service
   logs when a component is missing. Restart only the affected component.
   Preserve the current database and any incomplete-operation evidence.
2. Select the retained Caller or Operator and inspect its Codex thread and
   current mapping. Use ordinary `/restart` when the selected path is ready.
   If its provider is unavailable and the daemon verifies a missing or foreign
   runtime mapping, use `/resume without workerbee`. The command checks the
   retained thread, dedicated socket, writer lock, and any fork's recorded
   work root. Confirm the same thread opens in the newly mapped pane. Resolve
   an unknown mapping, live writer, or unavailable history before retrying.
3. The fallback opens Codex with the WorkerBee MCP disabled for that launch.
   When you need a workspace, start or select the approved provider and verify
   its current scope, route, generation, authentication, and idle state.
   Follow the supported route recovery procedure if drift or uncertain work is
   reported. Then use `/workerbee rebind` and verify the selected session has
   the fresh binding and expected tool access.
4. If the prior boot ended abruptly, inspect the provider's durable inventory
   and receipts before starting work. A fresh workspace is appropriate once
   the prior effects are reconciled and the route is healthy. Reuse a saved
   checkpoint when its identities and owners match. Preserve unresolved
   operations for owner reconciliation.

See [WorkerBee Project Routes](WorkerBee-Project-Routes.md) for project-level
recovery and [Runtime and tmux Operations](Runtime-and-Tmux-Operations.md) for
managed pane boundaries.
