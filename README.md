# Agent PBX

**A runtime-grounded Agentic Engineering Control Plane.**

<p align="center">
  <img src="https://raw.githubusercontent.com/m4xx3d0ut/agent-pbx/dev/docs/assets/agent-pbx-tui.gif" alt="Agent PBX v2 showing an embedded native tmux and Codex runtime, managed Agent and Operator launch, campaigns, model configuration, WorkerBee status, project workflows, and Joplin reading mode" width="1200">
</p>

Agent PBX gives engineering operators one durable control surface for Agents,
Operators, Codex runtimes, projects, campaigns, handoffs, approvals, knowledge,
and lifecycle. It preserves native Codex interaction through PBX-managed tmux
sessions while keeping identity, workspace ownership, routing, policy, model
profiles, and audit under Agent PBX control.

Codex owns the reasoning and execution loop inside each attached session. Tmux
owns terminal persistence and scrollback. Agent PBX owns the durable system
around them. When WorkerBee is configured, runtime and infrastructure evidence
can close the loop from implementation through deployment and validation.

We call the resulting engineering practice **Agentic Application Stack
Operations**, or **Agentic StackOps**.

## What Agent PBX Operates

- **Durable runtimes:** preserve Agents, Operators, sessions, models, panes,
  workspaces, and execution evidence across TUI and CLI restarts.
- **Native terminals:** interact with a normal tmux client and Codex renderer
  inside the retained `Latest` tab.
- **Engineering coordination:** manage Operators, forks, campaigns, handoffs,
  reviews, alerts, approvals, and lifecycle operations.
- **Project systems:** connect GitHub, Joplin, the project editor, managed skill
  packs, and optional WorkerBee runtime truth.
- **Plugins and themes:** review Git catalog packages and palettes, configure
  managed Agent seats, and control their retained lifecycle from the TUI.
  See [Plugins and themes](docs/wiki/Plugins-and-Themes.md).
- **Multiple control surfaces:** use the local TUI, SSH-native attachment,
  scoped remote clients, HTTP/WSS, and MCP against the same durable state.

<p align="center">
  <a href="https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/diagrams/agent-pbx-control-plane.mmd">
    <img src="https://raw.githubusercontent.com/m4xx3d0ut/agent-pbx/dev/docs/assets/agent-pbx-control-plane.png" alt="Agent PBX control plane connecting an engineering operator to durable Agents and Operators, policy, control surfaces, managed tmux and Codex runtimes, and optional WorkerBee runtime truth" width="1200">
  </a>
</p>

The diagram's maintained [Mermaid source](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/diagrams/agent-pbx-control-plane.mmd)
is tracked with the repository.

### Interactive browser demo

The optional browser demo runs the real Agent PBX TUI against a fresh,
deterministic daemon, database, Git projects, integrations, and tmux server for
each visitor. It does not connect to workstation Agents, credentials, projects,
or runtime state.

```bash
python -m pip install "agent-pbx[web-demo]"
agent-pbx demo doctor
agent-pbx demo web --host 127.0.0.1 --port 8000
```

Source contributors can use `python -m pip install -e ".[web-demo]"` from a
checkout. See the [interactive browser demo guide](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/public-browser-demo.md) for the
rootless container, HTTPS reverse-proxy boundary, resource controls, public
origin policy, and versioned product-site contract.

| Layer | Owns |
|---|---|
| Agent PBX | Durable identity, workspace ownership, topology, routing, policy, approvals, lifecycle, campaigns, handoffs, and audit |
| Codex root | Reasoning, local task decomposition, tools, code execution, testing, and review |
| Codex subagents | Bounded work beneath one Codex root |
| tmux | PTYs, panes, sessions, persistence, attachment, geometry, and scrollback |
| WorkerBee | Optional application, infrastructure, simulation, deployment, and runtime truth |
| TUI | Operator interaction and rendering; closing it does not stop the managed runtime |

See [the architecture overview](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/architecture.md),
[the project wiki](https://github.com/m4xx3d0ut/agent-pbx/wiki),
[the stable v2.5.0 release notes](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/releases/v2.5.0.md),
[the v2.5 acceptance record](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/acceptance/v2.5-uat.md), and
[the accepted architecture decisions](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/adr/README.md) for the complete
control-plane and compatibility boundaries.

Owner-configured approvals for managed host operations are covered in the
[opt-in host scope permissions guide](docs/host-scope-permissions.md).

### Why PBX?

The name borrows from telephony. A PBX, traditionally a private branch exchange,
is a switchboard that routes calls between extensions and outside lines. Agent
PBX applies that pattern to engineering-agent runtimes: durable identities stay
addressable while sessions, Operators, forks, tools, and human control surfaces
connect through one governed exchange.

## Install

### Install from PyPI

Install the current Python package in a virtual environment with:

```bash
python -m pip install agent-pbx
agent-pbx --version
```

PyPI contains the Agent PBX wheel and source distribution. Use the GitHub
Release wheelhouse below when a checksummed offline dependency bundle is
required.

### One-line release install

When release artifacts are published, install the latest wheelhouse with:

```bash
curl -fsSL https://github.com/m4xx3d0ut/agent-pbx/releases/latest/download/install-agent-pbx.sh | sh
agent-pbx --version
```

Set `AGENT_PBX_INSTALL_BASE_URL` when hosting the same artifacts somewhere else.

### Install from downloaded artifacts

Download both release assets into the same directory:

```text
install-agent-pbx.sh
agent-pbx-wheelhouse.tar.gz
agent-pbx-wheelhouse.tar.gz.sha256
```

Then install from that local artifact directory:

```bash
chmod +x install-agent-pbx.sh
AGENT_PBX_INSTALL_BASE_URL="file://$(pwd)" ./install-agent-pbx.sh
agent-pbx --version
```

The installer uses the active virtual environment when `VIRTUAL_ENV` is set.
Otherwise it creates a standalone venv under
`${XDG_DATA_HOME:-~/.local/share}/agent-pbx` and writes an `agent-pbx` wrapper
and an `agent-pbx-tui` wrapper to `~/.local/bin`.

### Build and install from a local wheelhouse

```bash
scripts/build_wheelhouse.sh --out dist/agent-pbx-wheelhouse
python -m venv .venv
source .venv/bin/activate
python -m pip install --no-index --find-links dist/agent-pbx-wheelhouse agent-pbx
agent-pbx --version
```

The build script also writes `dist/agent-pbx-wheelhouse.tar.gz` and
`dist/agent-pbx-wheelhouse.tar.gz.sha256` plus `dist/install-agent-pbx.sh` for
release upload. The wheelhouse includes `SHA256SUMS`, `DEPENDENCIES.json`, and
an SPDX 2.3 SBOM. Set `AGENT_PBX_OFFLINE=1` during installation to forbid
package-index fallback.

Release bundles should include:

```text
install-agent-pbx.sh
agent-pbx-wheelhouse.tar.gz
agent-pbx-wheelhouse.tar.gz.sha256
```

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest
agent-pbx mcp serve --host 127.0.0.1 --port 8765
```

Bare `python -m pytest` remains the sequential diagnostic path. For the full
bounded parallel suite followed by the host-resource serial tail, run:

```bash
scripts/test_full.sh
AGENT_PBX_TEST_WORKERS=4 scripts/test_full.sh
```

The default local worker count is four and uses pytest-xdist work stealing so
the large Textual test module can be distributed by test instead of being
pinned to one worker. Run `scripts/test_full.sh --serial` for a complete
single-process parity check. Tests marked `serial` are excluded from all xdist
workers and run afterward in the controller process. See
[test execution and qualification](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/testing.md) for worker-count evidence,
resource-isolation rules, and failure reproduction.

The server defaults to localhost. LAN binding requires bearer authentication,
TLS, and explicit operator intent. V2 remote credentials support observer and
controller roles, audience and expiry, optional client/Agent binding, immediate
revocation, and audit. Agent-scoped controllers cannot use global legacy API,
credential-administration, audit, or MCP surfaces.

See [v2 installation and upgrade](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/install-v2.md) for Linux/macOS host
requirements, remote clients, verified/offline wheelhouses, migration, and
rollback. Maintainers should follow the
[Trusted Publishing release procedure](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/releasing.md) for TestPyPI and
production PyPI releases. Repository documentation and wiki source can be
checked without touching services by running `python scripts/check_docs.py`
and `agent-pbx wiki check --source docs/wiki`.

## Local Environment

Use `local.env.example` as the template for machine-specific MCP and client
defaults. From a source checkout, keep a repo-local config in `local.env`:

```bash
cp local.env.example local.env
$EDITOR local.env
source ./local.env
```

For a user/global install, copy the same file to the XDG user config path:

```bash
mkdir -p ~/.config/agent-pbx
cp local.env.example ~/.config/agent-pbx/local.env
chmod 600 ~/.config/agent-pbx/local.env
$EDITOR ~/.config/agent-pbx/local.env
```

The installed `agent-pbx` command automatically reads
`${XDG_CONFIG_HOME:-~/.config}/agent-pbx/local.env` before parsing command
defaults. Override the path with `AGENT_PBX_CONFIG=/path/to/local.env` or skip
it with `AGENT_PBX_NO_CONFIG=1`. Shell environment variables and explicit CLI
flags still take precedence over file values.

Both `local.env` paths are intentionally private because they may contain local
tokens, Joplin credentials, and absolute executable paths. Common values include
`AGENT_PBX_HOST`, `AGENT_PBX_PORT`, `AGENT_PBX_TOKEN`,
`AGENT_PBX_SERVER_URL`, `AGENT_PBX_DEBUG`, `AGENT_PBX_WORKERBEE_BIN`, and the
optional Pull Request, Issues, GitHub remote/SSH, and Joplin settings.
TUI operator and tmux launch defaults are configured with
`AGENT_PBX_TUI_OPERATOR_CWD`, `AGENT_PBX_TUI_CODEX_BIN`,
`AGENT_PBX_TUI_OPERATOR_TMUX_SESSION`, `AGENT_PBX_TUI_CALLER_TMUX_SESSION`,
`AGENT_PBX_TUI_OPERATOR_REVIEW_ROOT`, and
`AGENT_PBX_TUI_REVIEW_MCP_APPROVAL_SERVERS`.

For remote observer/controller TUIs, enable the v2 event stream and use a
short-lived, role-scoped credential issued through the authenticated
`/v2/remote/tokens` API. Non-loopback daemon binds require a bearer token and
TLS certificate/key pair unless the explicit insecure-LAN override is used.
Each TUI keeps independent server-side navigation state; prompt and document
drafts remain local. Full terminal fidelity uses SSH without exposing the tmux
socket:

```bash
export AGENT_PBX_TUI_EVENT_STREAM_V2=1
agent-pbx remote ssh-attach --host user@pbx-host --entity agent-id --read-only
```

See [Checkpoint 14 remote access](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/migrations/v2-checkpoint-14-remote.md)
for the credential, TLS, revocation, snapshot, and rollback model.

For the common local workflow:

```bash
source .venv/bin/activate
source ./local.env
agent-pbx mcp restart
agent-pbx mcp status
codex mcp add agent-pbx --url "$AGENT_PBX_MCP_URL" \
  --bearer-token-env-var AGENT_PBX_TOKEN
agent-pbx tui
```

`agent-pbx mcp restart` preserves the previous daemon host and port when
`--host`, `--port`, `AGENT_PBX_HOST`, and `AGENT_PBX_PORT` are not provided.
This avoids accidentally moving a LAN-bound daemon back to localhost during a
restart. Explicit flags and sourced `local.env` values still take precedence.

## Portable TUI Launcher

Use `agent-pbx-tui` for TUI-only clients on another local machine or small LAN
terminal. It reads a local dotenv-style config before launching, so the server
address and token do not need to be typed every time:

```bash
agent-pbx-tui --init-config
$EDITOR ~/.config/agent-pbx/tui.env
agent-pbx-tui
```

Set the MCP/API host by IP or DNS name and keep the token private:

```text
AGENT_PBX_SERVER_URL=http://192.168.29.111:8767
AGENT_PBX_TOKEN=dev-token
AGENT_PBX_TUI_LAYOUT=tiny
AGENT_PBX_TUI_THEME=cyberpunk
AGENT_PBX_TUI_LOW_POWER=1
AGENT_PBX_TUI_TMUX=0
```

The default config path is
`${XDG_CONFIG_HOME:-~/.config}/agent-pbx/tui.env`; override it with
`AGENT_PBX_TUI_CONFIG=/path/to/tui.env` or `agent-pbx-tui --config
/path/to/tui.env`. Environment variables override config values, and
`agent-pbx-tui --server ... --token ...` overrides both. The config parser
supports `KEY=value`, `export KEY=value`, shell-style quotes, comments, and
`${VAR}` references without executing the file as a shell script.

## Background MCP Daemon

Start the shared local MCP daemon in the background:

```bash
agent-pbx mcp start
```

The daemon stores its SQLite DB, metadata, and logs under
`${AGENT_PBX_HOME:-${XDG_DATA_HOME:-~/.local/share}/agent-pbx}` by default. Use
`agent-pbx mcp status`, `agent-pbx mcp restart`, and `agent-pbx mcp stop` for
lifecycle management. Use `agent-pbx mcp serve` or the compatibility command
`agent-pbx serve` only when you want a foreground/debug process.

`agent-pbx mcp status` prints the MCP URL, health URL, DB path, log path,
metadata path, and a Codex connection command. It also accepts `--token` as a
no-op compatibility flag, which keeps copied lifecycle commands symmetrical
with `start`, `restart`, `tui`, and UAT commands:

```bash
codex mcp add agent-pbx --url http://127.0.0.1:8765/mcp \
  --bearer-token-env-var AGENT_PBX_TOKEN
```

If the requested port is already in use, `agent-pbx mcp start` fails fast. Stop
the owning process or choose another port with `--port`. After an editable
reinstall, restart the daemon so it serves the new code:

```bash
agent-pbx mcp restart
agent-pbx mcp status
```

## Agent Instructions

Agent PBX can print or install the AGENTS.md wording that tells Codex-style
agents how to register, report, poll, and handle queued operator commands.

```bash
agent-pbx agent instructions
agent-pbx agent install --check --target AGENTS.md
agent-pbx agent install --append --target AGENTS.md
agent-pbx agent install --append --allow-create --target AGENTS.md
```

For deeper behavior guidance, print the runbook:

```bash
agent-pbx agent runbook
```

Connected agents can also call `pbx_agent_runbook` over MCP. The runbook is
intended for project-specific agent docs and for agents that need a refresher on
session-long PBX behavior.

Agent PBX has two operator-facing modes:

- `use Agent PBX`: report mode. Agents register with
  `metadata.pbx_mode="report"` and send meaningful `pbx_report_turn` updates.
  They must not call `pbx_poll_commands` or claim queued command pickup.
- `use Agent PBX nohup`: nohup mode. Agents register or update metadata with
  `pbx_mode="nohup"` and `pbx_nohup_explicit=true`, report status, poll queued
  commands, ack handled commands, honor pings, and open post-reply follow-up
  windows.

Registration still defaults `pbx_active=true`, which means Agent PBX visibility
is on. `pbx_active=false` means PBX is off for either mode. The guidance
requires `status="done"` reports for repository work to include whether changes
are clean, committed, staged, or unstaged. It also requires normally progressing
long-running work to check in with `status="working"` at least once every five
minutes.

In nohup mode, after a terminal reply, agents should open one bounded
post-reply follow-up window:

```python
pbx_poll_commands(
    agent_id="codex-main",
    wait_seconds=25,
    max_wait_seconds=600,
    interval_seconds=5,
)
```

That repeats long-poll cycles for up to ten minutes after `done`, `complete`,
`completed`, `failed`, `canceled`, or `blocked` reports, so follow-ups queued
after the reply can still be picked up by a live nohup-mode agent. If the 600s
window returns empty, the agent should stop polling until the next explicit PBX
action or new work.

Agents should open that post-reply window only after the operator explicitly
asked for `use Agent PBX nohup`. In report mode, including local tmux-direct
workflows, agents should send the terminal report and stop without long polling.

Use `Ping` in the TUI to intentionally keep a live nohup-mode agent polling
longer. Agents handle `ping` as a keepalive: reply with a `status="working"`
pong report, ack with `{"pong": true}`, then start another 300s bounded poll
window. Each ping extends polling in five-minute increments. In report mode,
`Ping`, `Request Detail`, `Send Input`, and queued plan replies wait in the PBX
queue until the agent polls; use tmux direct mode for no-poll local interaction.

When an operator asks an agent to stop using PBX, the agent should send a final
report, call `pbx_set_active(active=false)`, and stop PBX reporting and any
polling until a new PBX session starts. The TUI `PBX` column shows `report`,
`nohup`, or `off`.

The TUI `Use` column shows a rough PBX-visible usage gauge per agent for the
last hour: estimated tokens plus poll, report, and ping counts. Estimates use
payload text size and fixed weights for polling overhead; they are not exact
Codex billing, but they identify noisy agents and verbose check-ins.

## Operator Agents and Campaigns

Agent PBX supports two agent types. Existing sessions default to
`agent_type="caller"`. The TUI can also start an `agent_type="operator"` from a
caller by forking that caller's current Codex session with `codex fork`. A
logical operator can own a default/edit fork plus multiple read-only review
forks for the same caller. Review forks use `fork_track_id` values such as
`review-1`, `fork_purpose="review"`, `access_mode="review_readonly"`, and a
scratch `work_root` outside the caller's source checkout.

Caller sessions must register `metadata.cwd` and `metadata.codex_session_id`
before Agent PBX can create a fork. V1 fork creation is local-only: if a caller
session is on another host, Agent PBX records a blocked fork state instead of
guessing or using `codex fork --last`.

When a caller restarts its Codex session, Agent PBX can rebind one stale live
fork to the new `metadata.codex_session_id` if the logical operator, caller,
source cwd, host, and fork track match. If multiple candidates match, the fork
is left blocked so the operator can resolve the association explicitly.

Campaign state is stored in dedicated SQLite tables for fast TUI/API queries:
`operator_campaigns`, `operator_campaign_assignments`, and
`operator_campaign_events`. Fork state and optional planning DAG links are
stored in `operator_forks` and `operator_fork_edges`. Knowledge-link context is
stored in `operator_knowledge_links` and `operator_knowledge_turns`; executable
operator-to-operator handoffs are stored in `operator_handoffs`; durable
source-addressed terminal receipts are stored in
`operator_handoff_completion_deliveries`. Handoffs track
approval, required target fork launch, delivery evidence, receiver
acknowledgement, started/running state, TTL expiry, artifact summaries, and
terminal status without creating fork edges or changing source-session
ownership. Durable operator knowledge is stored in `operator_kb_entries`,
`operator_kb_sources`, and `operator_kb_events` after root-operator review;
manual seed-run provenance is stored in `operator_kb_seed_runs`. Full-text and
semantic-lite search state is maintained through `operator_kb_index_jobs`, the
SQLite FTS table, and hashed-signature chunk rows in `operator_kb_chunks`, so KB
search remains portable with the PBX database and does not require a vector
service.
Reports and commands still provide the audit trail and link back to
campaigns with report metadata and command payload fields such as
`campaign_id`, `assignment_id`, `operator_agent_id`, and `operator_fork_id`.

The operator loop is:

1. Call `pbx_operator_runbook`.
2. Start a campaign with title, objective, criteria, and one assignment per
   caller.
3. On first interaction with each caller, create or reuse the caller's default
   forked operator session, or create a dedicated review fork for read-only
   review work.
4. Dispatch and follow up through the fork session. `delivery="auto"` queues
   nohup forks and uses tmux for report-mode forks.
5. Review caller and fork threads, send follow-ups, and report each assignment as
   complete, blocked, or needing follow-up.
6. Finish the campaign when all assignments have explicit final states.

The TUI `Campaigns` tab shows operator-owned campaigns and generated report
detail. Use `View Report (R)` or `Shift+R` to inspect the selected campaign
report. Use `Copy Note (C)`, `Shift+C`, or `/campaign copy` to write the
selected campaign detail, including loaded generated reports, to a new Joplin
note when Joplin is configured.

The Operators pane keeps root operators and their fork sessions together. Use
`Review W`, press `W`, or run `/operator fork review` with a root operator or
its caller-scoped fork selected to create a read-only review fork in the
configured scratch work root. For a root operator, the review fork uses that
operator's default source caller first, then its active default/edit fork
source; stale Agents-pane cursor state is ignored. Use `Prev F6` and `Next F7`
to cycle the visible fork pane for the selected logical operator.

Review fork launch normally uses Codex transcript continuation so the review
operator inherits the source session context. If Codex rejects that continuation
with `invalid_encrypted_content`, Agent PBX restarts the review fork as a fresh
Codex session with the same PBX fork identity, source metadata, scratch
`work_root`, and preapproved review MCP tools. Fresh-context forks still start
at the ready prompt and receive no review task during creation, but operators
should provide needed domain context through the first prompt, KB context, or a
knowledge handoff. Set `AGENT_PBX_TUI_REVIEW_FORK_LAUNCH_MODE=fresh_context`
to skip transcript continuation for new review forks.

Linked Git worktrees receive one additional launch preflight for trusted
default/edit forks. Agent PBX validates the canonical checkout, `.git`
indirection and reverse backpointer, per-worktree admin directory, common object
database, attached local branch, ownership, symlink posture, and approved-root
boundary. A qualifying branch must use a dedicated namespace such as
`pbx-operator-N/<fork-id>` with no sibling refs in that namespace. For a simple
compatible base profile, the generated Codex permission profile adds write
access only to the active worktree admin directory, shared object database, and
that branch's dedicated ref/reflog directories. These are sandbox filesystem
grants, never Codex workspace roots or `--add-dir` inputs. The profile never
grants the common `.git` root, sibling worktree admin directories,
configuration, or hooks. Standalone repositories and non-Git projects retain
their existing behavior; review/read-only forks never receive this profile.

Codex 0.166 cannot safely compose those direct writes with a base profile that
contains split secret/read/deny filesystem rules. Agent PBX does not flatten or
weaken that policy. Instead, a stopped, inactive edit fork can use the local
TUI's root-confirmed `/operator git commit` action. The broker accepts an exact
enumerated leaf subset—never add-all—shows each leaf's state, mode, raw SHA-256,
raw Git blob OID, and prior index identity, then binds confirmation to the
transaction, branch, HEAD/tree/index, upstream, ref, and reflog receipt. It
commits the approved raw bytes without clean filters while leaving unapproved
dirty paths unenumerated and unopened. The fork remains stopped after commit.

The broker uses a private crash journal and object quarantine. Ref, index, and
reflog changes are compare-and-swap guarded and exactly completed or restored
when their recorded identities still match. A failed transaction can leave
only the journaled immutable Git objects derived from the approved blobs, tree,
and commit; they remain unreachable and are left for normal Git garbage
collection because deleting shared objects during rollback is unsafe. Use
`/operator git recover` after a TUI/process interruption. Ambiguous, detached,
bare, malformed, symlinked, unapproved, partial-clone/promisor, object-alternate,
external-config-include, staged, sparse/split-index, or unmerged topologies fail
before mutation. Broker execution is unavailable through HTTP, API, or MCP and
is never an alternate commit path for direct-compatible forks.

The broker validates Git indexes structurally rather than scanning arbitrary
index bytes for extension names. It parses supported `DIRC` v2-v4 entries using
the repository's SHA-1 or SHA-256 object-ID width, verifies pathname and padding
boundaries plus the trailing checksum, and then parses the actual extension
table. Ordinary path or object data containing `link` or `sdir` is safe; real
split/sparse extensions, unknown mandatory extensions, malformed layouts, and
ambiguous boundaries still fail closed.

Review forks should treat the source checkout as read-only and write only under
their configured `work_root`. If a finding requires edits in the source repo,
route it with `pbx_operator_route_review_escalation` so the root operator or an
idle default/edit fork can handle it. If review work needs a new sibling
project, call `pbx_operator_request_project_spawn` with the project name,
instructions, and `mode` of `empty` or `clone_source`. The TUI/root operator
inspects the oldest pending request with `/operator project spawn inspect`, can
cancel it without launching through `/operator project spawn cancel`, and
approves it with `Spawn P` or `/operator project spawn`. Agent PBX validates the
source and target before accepting the request and revalidates immediately
before approval. A non-empty target is never copied over or initialized; select
another empty sibling target or use the managed workspace launcher for an
existing canonical Git repository. `clone_source` requires the review source to
be the canonical Git root, and an explicit `metadata.repo_root` must match it.
After validation, Agent PBX creates the sibling project, starts a normal tmux
caller Codex session there, records its exact runtime mapping, and attaches it
to the Agents pane when it registers.

If review work needs to transfer domain context to another operator, the review
fork can call `pbx_operator_propose_knowledge_handoff` with the source review
fork agent, target operator agent, and handoff message. Metadata may include a
`target_caller_agent_id`, `allowed_mutation_scope`, `required_artifacts`,
redacted `artifact_bundle`, `expires_at`, `needs_ack`, and optional KB lookup
fields such as `kb_query`, `kb_project`, `kb_repo_root`, `kb_tags`, and
`include_kb_context=true`. When a KB query is present, Agent PBX attaches active
KB matches to the handoff metadata and delivered prompt before the receiving
operator starts. Review forks can list and inspect knowledge-link, handoff, and
KB context, but they cannot approve delivery or send unmediated knowledge turns.
The root operator/TUI uses
`/operator handoffs` to inspect pending handoffs and
`/operator handoff preflight` to dry-run pane readiness, queue/nohup routing,
required target-fork state, and attached KB context without sending anything.
Use `/operator handoff approve` to open the durable handoff approval center.
It lists pending requests by immutable handoff ID, preflights the selected IDs,
and requires an explicit confirmation before delivery. `Cancel selected`
withdraws source-owned `proposed`, `approved`, or `pending_launch` requests
without deleting their records. Cancellation requires a reason, records the
prior state and actor in handoff metadata and the event journal, and requires
replacement handoff IDs when the reason is `superseded`. It fails closed once
delivery, acknowledgement, or execution has started. The top banner reports
`APPROVALS N` until the underlying records leave a pending state; reading the
Operator's latest report does not clear this approval alert. If the
target operator needs a caller fork that has not been launched, the handoff
moves to `pending_launch`; use `/operator handoff launch` to launch the
required fork and retry delivery. Agent PBX then sends a normal `send_input`
command or tmux direct message to the target operator without creating a fork
edge, campaign assignment, or source-session association.

Receiving operators should acknowledge handoffs with
`pbx_operator_ack_handoff`. Use `status="acknowledged"` after reading the linked
context and `status="running"` only after the target workflow actually starts.
Use `pbx_operator_update_handoff` for `blocked`, `failed`, `complete`, or other
terminal states. Delivery evidence distinguishes tmux/queue delivery from
receiver acknowledgement and start, so a pane paste is not treated as workflow
success by itself. Tmux evidence records the resolved pane, target command,
paste/send-key steps, and whether the target looked Codex-like; `submitted` is
only true for a Codex-like target.

A terminal handoff update creates one idempotent completion receipt for the
exact source root Operator or source fork. The Operators pane keeps semantic
`State` and `Flow` separate from tmux `Live`: `State` is the projected PBX
workflow, `Flow` is its highest-priority durable route or action, `Camp` is the
active nonterminal campaign count, and `Live` is tmux/runtime liveness. Raw
Codex activity does not drive `State`, `Flow`, or `Camp`. Selecting an Operator
shows the projection reason, source, and durable subject identity in Latest
detail. Pending results appear as `⇠ REVIEW` with an `RCPT` marker. The top
banner reports `RECEIPTS N`, and F8 opens the completion center after pending
approvals and before guarded actions.
Reviewing and acknowledging a receipt stops retry/attention state without
changing the completed, failed, blocked, or canceled handoff. Nohup recipients
receive an exact queued command. Report-mode terminal injection requires an
exact managed runtime mapping or recorded pane; otherwise the durable receipt
remains pending rather than using global pane discovery.

New executable handoffs should also include a machine-readable
`execution_scope`. It records an `action_class`, `mutation_mode`, campaign and
workspace-set identity, allowed roots, exact paths, and explicit denied actions.
The `exact_git_commit_broker` class additionally requires the expected Git
parent and exact commit subject. An optional ordered `expected_git_parents`
list supports an exact merge commit; its first entry must equal the stopped
fork's HEAD, every entry must be a complete unique commit object ID, and the
broker verifies the order before and after writing the commit. Multi-parent
requests also require an `expected_git_tree`; the broker reconstructs that tree
from the approved raw-byte path set and refuses a mismatch before changing the
index or branch. Active merge, cherry-pick, revert, rebase, bisect, or sequencer
state is rejected. Requests that omit the list retain the original
single-parent behavior. Absolute or parent-traversing path entries are rejected.
The legacy free-form
`allowed_mutation_scope` remains readable but is never sufficient for delegated
approval.

The public/default broker flow remains guided: the TUI exposes one reviewed
stop, broker, resume, or validation step at a time. A dedicated single-user
host may enable root-supervised checkpoints. A root Operator can then create a
durable request for its own activated Trusted Workbench edit fork. The local
TUI revalidates the exact handoff and campaign, stops the managed fork, commits
only the pinned paths with the pinned parent and subject, resumes the same Codex
session, and returns an auditable receipt. Root validation remains a separate
step. Edit and review forks are not given the request tools, remote observers
cannot control it, and the executor endpoints accept only loopback clients.
The normal controller bearer remains an administrator credential and must not
be exposed to untrusted processes.

```bash
export AGENT_PBX_OPERATOR_BROKER_MODE="guided" # guided|root_operator|disabled
export AGENT_PBX_OPERATOR_BROKER_CONTROL_MODE="editable" # editable|read_only|hidden
export AGENT_PBX_OPERATOR_BROKER_REQUEST_TTL_SECONDS="900"
export AGENT_PBX_OPERATOR_BROKER_MAX_IN_FLIGHT="1"
```

`root_operator` is intentionally a local administrator choice; it is not the
committed default. Requests survive TUI replacement, use a bounded executor
lease, recover commit evidence from durable action receipts, and fail closed on
scope, workspace, session, pane, Git parent, or path drift. In root-supervised
mode, F8 first persists a deterministic request and an
`awaiting_broker_approval` needs-input report. A succeeded executor result is
not campaign completion: the root must validate the exact terminal action
transaction with `pbx_operator_validate_broker_checkpoint`, then acknowledge
the resulting handoff completion receipt. Assignment and campaign completion
fail closed while any request, transaction, actionable handoff, or completion
receipt is outstanding. If recovery is needed after terminal history exists,
`pbx_operator_create_campaign_successor` creates one idempotent successor
without reopening or rewriting the predecessor.

The committed default remains manual approval. On a trusted local workstation,
the approval center's `Trust & approve` action can grant a one-hour,
use-limited campaign lease and approve the selected structured handoffs. Source
and target Operators must share the same activated `trusted-workbench`
workspace-set digest. The lease is pinned to the selected source-owned
campaigns, targets, action classes, roots, and exact paths. Matching future
handoffs may then pass preflight and deliver without another modal. Legacy or
unstructured handoffs are rejected before the lease confirmation and remain
eligible for one-time `Approve selected`; create a structured successor when
future automatic approval is required. Agent PBX preflights every selected
handoff before creating the lease and revokes or rejects an incomplete lease
when activation fails.
Credentials, provider/cloud operations, deployment, publication, push, tag,
release, repository/worktree/fork creation, workspace expansion, authority
elevation, destructive mutation, and unstructured legacy requests always stay
manual. Leases are audited, expire automatically, have a bounded use count,
and can be revoked through the controller API.

When a knowledge link or handoff produces reusable operating guidance, review
forks and operators can propose KB entries with `pbx_operator_kb_propose` or
`pbx_operator_kb_propose_from_link`. Proposed entries stay scoped to the
creating logical operator until the root operator reviews and promotes them with
`pbx_operator_kb_promote`, `/operator kb promote`, or the `Promote` button in
the right-pane `KB` tab. Use `/operator kb proposed` or the `Proposed` filter to
inspect pending entries and select a row to review its body. Root operators can
edit entries with `pbx_operator_kb_update`, reject bad proposals with
`pbx_operator_kb_reject`, `/operator kb reject`, or `Reject`, and retire active
records with `pbx_operator_kb_retire`, `/operator kb retire`, or `Retire`.
Active KB entries are readable by other operators through
`pbx_operator_kb_search`, `pbx_operator_kb_context`, `pbx_operator_kb_get`, and
`/operator kb`. Handoff flows can request the same lookup by passing `kb_query`
or `include_kb_context=true` metadata. Context lookup defaults to project scope,
only narrows by repo path when `repo_root` or `kb_repo_root` is supplied, and
uses SQLite-local hybrid keyword/semantic retrieval unless `semantic=false` is
passed. Raw KB search remains keyword-first by default; pass `semantic=true` to
`pbx_operator_kb_search` or `/v1/operator/kb` when differently worded queries
should be considered. Returned entries include non-persistent retrieval evidence
under `metadata.retrieval`, including source type, score, and matched chunk
metadata.
KB lookups are also recorded as query history. Context responses and recorded
search results include `query_id` and per-entry `match_id` values so operators
can call `pbx_operator_kb_feedback` with `accepted`, `rejected`, `stale`,
`wrong_scope`, `unsafe`, or `miss`. Use `pbx_operator_kb_list_queries`,
`pbx_operator_kb_get_query`, `/operator kb history`, and `/operator kb misses`
to review prior searches, top matched chunks, feedback counts, and miss reports.
The TUI KB tab has a query box plus `Search`, `History`, `Misses`, `Useful`,
`Wrong`, and `Miss` controls for visual review.
Root operators can export portable
JSON-compatible KB bundles
with `pbx_operator_kb_export` and import them with `pbx_operator_kb_import`;
active import and promotion require clean redaction state or an explicit manual
override in metadata.

Operators can also compile proposed KB entries from normal working reports by
including report metadata under `operator_kb_candidates`, `kb_candidates`, or
`kb_proposals`. Each candidate is an object with `title`, `summary`, `body`, and
optional `scope`, `project`, `repo_root`, `git_remote`, `branch`, `tags`,
`stale_after`, `expires_at`, and `metadata`. The API and MCP report paths
auto-compile those candidates as proposed KB entries, dedupe them with a content
hash, attach the source report in `operator_kb_sources`, and keep promotion on
the root review path. Use `/operator kb compile` to manually retry compilation
for the selected operator's latest report, and `/operator kb reindex` to rebuild
the SQLite FTS and semantic chunk indexes.

Use `/operator kb seed` to manually ask the selected root operator or fork to
extract durable operating guidance from its current context. Agent PBX records a
seed run, delivers a normal `send_input` prompt by queue or tmux, and includes a
stable `seed_run_id` and `seed_sync_key` for future sync/dedupe. The receiving
operator searches existing KB entries, proposes small atomic entries with
`pbx_operator_kb_propose`, includes the supplied seed metadata, then marks the
run finished with `pbx_operator_kb_update_seed_run`. Seed runs create proposed
entries only; root promotion, rejection, retirement, import, and export stay on
the existing review path.

KB bodies and export bundles may contain private, proprietary, or personally
identifying context from operator handoffs. Keep exports under ignored local
paths such as `artifacts/`, `runs/`, or `state/`; repo ignore rules also exclude
root-level `*operator-kb*.json`, `*operator_kb*.json`, and
`agent-pbx-operator-kb*.json` bundle files.

Current semantic KB support is intentionally local and deterministic. It chunks
canonical KB text, stores hashed sparse term signatures, and combines those
scores with the existing keyword/FTS path. Retrieval feedback and query
observability are canonical SQLite records, while export/import continues to
move only reviewed KB entries. The practical roadmap from here is to tune
retrieval from accepted/rejected/miss history, then consider a true embedding
provider or graph edges only after retrieval quality gaps are visible in normal
operator work.

First use from a running tmux-mode TUI is: select the source caller, use
`Start O` or press `O` to ensure the logical operator exists and is bound to
that caller, select the logical operator in the Operators pane, use `Review W`
or press `W` to create a read-only review fork, then prompt that review fork.
The new review fork starts at a ready Codex prompt after registration and does
not receive a review task during creation. When the review fork requests a
sibling project, select the operator and use
`Spawn P` or `/operator project spawn`; the spawned project should then appear
as a normal caller in the Agents pane after its Codex session registers. When a
request is obsolete or points at pre-existing work, use
`/operator project spawn inspect` followed by
`/operator project spawn cancel`; cancellation is idempotent and does not touch
the target. Existing-workspace adoption remains the `F10` managed-launch path
rather than a project-spawn mode in this release candidate. When a
review fork proposes a knowledge handoff, select the logical operator and run
`/operator handoffs` to inspect workflow state, `/operator handoff preflight`
to verify the target route, `/operator handoff approve` to approve delivery,
and `/operator handoff launch` if the target operator needs a caller fork
before the handoff can run. When that exchange produces durable guidance, run
`/operator kb seed` against the operator or fork that holds the context, then
run `/operator kb proposed` to open the `KB` tab on proposed entries, select
proposals to review their bodies, and use `Promote` to publish clean proposals
or `Reject` to reject them. If the operator already reported explicit KB
candidates, use `/operator kb compile` first, then review the proposed entries
in the same tab.

## Planned Local Validation

WorkerBee is used to rebuild and run the containerized MCP/API service with simulated agents and clients. Repository-owned WorkerBee manifests live under `ops/workerbee/`.

```bash
docker build -t agent-pbx:workerbee .
docker run --rm -p 8765:8765 -e AGENT_PBX_TOKEN=dev-token agent-pbx:workerbee
agent-pbx sim-agent --token dev-token --once
agent-pbx sim-client --token dev-token --agent-id sim-agent-1 --message "Proceed"
```

For a bounded operator KB/handoff UAT run against a live daemon, use the
reusable harness. Synthetic agents and reports include suppressed TUI alerts,
and cleanup hides synthetic agents plus retires/rejects generated KB proposals.
Every run writes a private manifest under the Agent PBX state root so cleanup
can be retried if the process is interrupted:

```bash
agent-pbx uat operator-kb-flow --server http://127.0.0.1:8765 --token dev-token
agent-pbx uat operator-kb-flow --server http://127.0.0.1:8765 --token dev-token \
  --tmux-sink --tmux-session auto --output runs/operator-kb-flow.json
agent-pbx uat cleanup --run kb-sim-YYYYMMDDHHMMSS-xxxxxxxx --token dev-token
agent-pbx uat operator-kb-flow --ci --server http://127.0.0.1:8765 --token dev-token
agent-pbx uat operator-kb-flow --from-stage 6 --ci \
  --server http://127.0.0.1:8765 --token dev-token
agent-pbx uat compare --run kb-sim-old --run kb-sim-new
agent-pbx uat codex-operator-flow --codex-cli-version 0.169.0 --model gpt-6.2-sol
```

The tmux profile preflights server health, controlled cwd, tmux binary, and the
target tmux session before creating synthetic operators. `--tmux-session auto`
prefers `AGENT_PBX_TUI_OPERATOR_TMUX_SESSION`, then `agent-pbx`, then
`agent-pbx-operators`, and reports a warning if it has to fall back. The `--ci`
profile disables tmux delivery and forces cleanup, which keeps the harness
suitable for automated test jobs that only need API-level validation. Use
`--output path.json` to preserve the complete run evidence while keeping the
terminal summary compact.

Use `--stage N` to run one logical UAT stage plus required setup, or
`--from-stage N` to run the later-stage slice plus setup. `--skip-tmux` disables
tmux delivery even when a copied command includes `--tmux-sink`. Stage 6 covers
negative-path recovery checks: expired handoffs, missing target forks,
preflight timestamp readiness, non-Codex tmux evidence, and idempotent cleanup
expectations. Stage 7 covers a record-only multi-operator lifecycle where a
third operator resolves KB context, acknowledges, runs, completes, and avoids
unwanted fork/source-session associations. Stage 8 validates SQLite-native
semantic KB retrieval: keyword-only search misses a differently worded query,
hybrid search finds the promoted KB entry, and handoff metadata can attach that
semantic context. Stage 9 records accepted retrieval feedback, records a miss,
lists query history and miss reports, fetches match/chunk detail, and verifies
portable KB export still omits query-history and feedback observability records.

Successful cleanup is followed by an audit that checks for visible synthetic
agents, active UAT KB leaks, non-terminal UAT handoffs, and live UAT tmux
panes. `agent-pbx uat compare --run A --run B` reads persisted manifests and
reports check, failure, warning, duration, cleanup, and report-drift deltas.

The `codex-operator-flow` matrix is a live-operator checklist for Codex CLI and
model compatibility. For the 0.169.0 baseline, run it with the selected Sol 6.2
slug and use the cases to exercise caller-to-root operator spawn, default/edit
fork launch, review fork transcript continuation, review fork fresh-context
fallback, resume/restart session rebinding, native plan selector choices,
Escape/Ctrl+C hard-stop verification, and Joplin `/copy -> transcript -> tmux`
capture behavior.

The TUI handoff list shows the latest recorded delivery preflight age/warnings
and a lightweight ack monitor for sent handoffs. Approving a pending handoff
runs preflight first and records that preflight in the handoff metadata before
delivery.

## WorkerBee TUI Status

Set `AGENT_PBX_WORKERBEE_BIN` before starting the Agent PBX daemon to enable
the WorkerBee status tab in the TUI. The daemon runs WorkerBee status
commands; the TUI only renders the API result. When a versioned backend status
helper is configured, doctor and the tab also show backend provenance, endpoint
alignment, server identity, and PBX-host versus WorkerBee-visible project paths.

```bash
export AGENT_PBX_WORKERBEE_BIN="$HOME/git/k1s-workerbee/.venv/bin/workerbee"
export AGENT_PBX_WORKERBEE_TIMEOUT_SECONDS=20
agent-pbx mcp restart --token dev-token
agent-pbx tui --token dev-token
```

Agents must register with `metadata.cwd` set to their project directory. When
the selected agent is in a WorkerBee project, the tab shows the WorkerBee
project name, mode, running state, dashboard URLs, app readiness, latest
deployment metadata, ingress URLs, workloads, and validation findings. These
project-status views do not start, stop, deploy, or mutate WorkerBee projects.
`AGENT_PBX_WORKERBEE_TIMEOUT_SECONDS` defaults to `20` because `workerbee
projects` can take more than ten seconds on hosts with many projects. Agent PBX
also serializes same-agent WorkerBee checks and caches results briefly to avoid
WorkerBee project-lock collisions from repeated refreshes.

A valid PBX project reported missing by WorkerBee is treated as a path-
visibility diagnostic rather than evidence that the WorkerBee server needs a
patch. Omitted launch tools, unavailable endpoints, older servers, and path
mismatches produce distinct diagnostics. See the
[WorkerBee wiki guide](https://github.com/m4xx3d0ut/agent-pbx/wiki/WorkerBee-Integration).

When both versioned switch helpers are configured, the WorkerBee tab and
palette can preview a change between OSS and platform-debug MCP backends:

```bash
export AGENT_PBX_WORKERBEE_SWITCHER_STATUS_BIN="$HOME/.local/bin/wb-mcp-status"
export AGENT_PBX_WORKERBEE_SWITCHER_BIN="$HOME/.local/bin/wb-mcp-switch"
```

Agent PBX treats backend selection, access policy, workspace placement, and
appliance snapshot content as separate controls. Exactly one backend is
selected at a time:

| Backend | Workspace domain | Current posture |
|---|---|---|
| `oss` | The exact host Git root | Supported |
| `platform_debug` | A content-addressed import under the debug appliance workspace | Supported |
| `user_appliance` | A separate managed appliance volume | Contract reserved; live image qualification deferred |

Every TUI-launched or resumed Agent, Operator, edit fork, and review fork gets a
private gateway lease bound to the selected backend fingerprint, generation,
project, and workspace receipt. A backend change invalidates the old lease;
restart or resume the affected Codex session through Agent PBX to materialize
and verify a fresh binding. The daemon does not merge host OSS status into an
appliance-backed session.

Platform-debug needs the repository-installed materializer plus the private
WorkerBee staging contract:

```bash
export AGENT_PBX_WORKERBEE_WORKSPACE_HELPER_BIN="$(command -v agent-pbx-workerbee-workspace)"
export AGENT_PBX_WORKERBEE_DEBUG_STAGE_PYTHON="/path/to/k1s-workerbee-private/.venv/bin/python"
export AGENT_PBX_WORKERBEE_DEBUG_STAGE_SCRIPT="/path/to/k1s-workerbee-private/scripts/dev/stage_platform_debug_workspace.py"
export AGENT_PBX_WORKERBEE_DEBUG_CONTAINER="workerbee-mcp-debug"
export AGENT_PBX_WORKERBEE_DEBUG_IMPORT_ROOT="/workspace/imports"
```

Tracked files, including initialized submodule trees, are staged automatically.
If a session deliberately needs dirty or untracked submodule content, approve
only the required paths in private host configuration. The policy is bound to
both Agent ID and exact source root and is never read from Agent-controlled
registration metadata:

```bash
export AGENT_PBX_WORKERBEE_WORKSPACE_INCLUDES_JSON='{"agent-id":{"source_root":"/absolute/project","include_paths":["business-site/product-pages/agent-pbx","business-site/docs/agent-pbx-product-site.md"]}}'
```

The snapshot rejects `.git`, secret-sensitive paths, escaping links, special
files, commit-mismatched or nested submodules, and paths outside that explicit
allowlist. Ordinary tracked repository content requires no include policy.

The three access profiles are `observe-local`, `review-readonly`, and
`local-deploy`. Deployment authority requires durable entity metadata that
explicitly sets `workerbee_mcp_profile=local-deploy`; a launch candidate cannot
self-select that profile. Review forks always receive the read-only profile.
Gateway bearer tokens are passed only in the child process environment and are
not stored in Agent or Operator metadata.

Use `Access` in the WorkerBee tab or `/workerbee access` to select inspect-only
or bounded local build/deploy authority for one Agent or Operator. The change
is durable but takes effect only after a safe Agent PBX restart/resume. This
keeps authority changes explicit and prevents a running process from broadening
its own lease.

Operator coordination role is separate from execution authority. The
`/operator authority` palette command manages four server-enforced profiles:

| Profile | Intended use |
|---|---|
| `scoped-edit` | Safe public default for one working checkout |
| `trusted-workbench` | Exact, versioned multi-project workspace set with LAN network access and bounded WorkerBee local deployment |
| `full-access` | Exceptional local-only profile, available only when the administrator ceiling permits it |
| `review-readonly` | Immutable profile for review forks |

Trusted Workbench sets contain canonical Git toplevels. A collection such as
`~/git/k1s-wt` may discover candidate repositories, including linked
worktrees, but the reviewed snapshot stores each selected checkout explicitly.
The collection itself never becomes a wildcard writable root. Agent PBX
qualifies linked-worktree Git metadata, rejects shared branch collisions,
deduplicates exact administration paths, and resumes the Codex thread before
recording the new profile as active. Edit forks inherit the root Operator's
profile; review forks never do.

The public default remains `scoped-edit`. Dedicated single-user workstations
can select `trusted-workbench` as their local default while retaining an
administrator root ceiling:

```bash
export AGENT_PBX_OPERATOR_AUTHORITY_CONTROL_MODE="editable"
export AGENT_PBX_OPERATOR_AUTHORITY_PROFILE_CEILING="trusted-workbench"
export AGENT_PBX_OPERATOR_AUTHORITY_DEFAULT_PROFILE="trusted-workbench"
export AGENT_PBX_OPERATOR_AUTHORITY_ROOT_CEILING_JSON='["/home/user/git"]'
export AGENT_PBX_OPERATOR_AUTHORITY_WORKFLOW_LABEL="Trusted Workbench"
```

The complete profile, workspace-set, inheritance, and rollback contract is in
the [Operator authority wiki guide](https://github.com/m4xx3d0ut/agent-pbx/wiki/Operator-Authority-and-Workspace-Sets).

Workspace mobility is a separate daemon policy. The committed default is
`pinned` with controller approval: an Agent may refresh the content of its
current checkout but cannot silently bind WorkerBee to another repository.
The WorkerBee tab's `Workspace` action and `/workerbee workspace` palette
command show the effective policy, preview a canonical Git root and subpath,
apply an approved binding, review pending requests, and revert the latest
applicable transition.

| Policy | Allowed target |
|---|---|
| `pinned` | Current Git checkout only |
| `same-repository` | Worktrees and subdirectories sharing the same Git common directory |
| `scoped-workbench` | Git checkouts and subdirectories beneath controller-approved roots |

Request mode is independently `approval`, `automatic`, or `disabled`.
Changing a workspace never changes the lease token, selected WorkerBee
backend, generation, or tool profile. A `review-readonly` fork therefore
remains read-only after a move, while `local-deploy` remains limited to its
existing bounded tool allowlist. A supplied scenario label becomes a
deterministic, namespaced WorkerBee project.

Administrators can constrain or remove this UI without trusting client-side
settings:

```bash
export AGENT_PBX_WORKERBEE_WORKSPACE_CONTROL_MODE="read_only" # editable|read_only|hidden
export AGENT_PBX_WORKERBEE_WORKSPACE_POLICY_CEILING="same-repository"
export AGENT_PBX_WORKERBEE_WORKSPACE_ROOT_CEILING_JSON='["/srv/engineering"]'
export AGENT_PBX_WORKERBEE_WORKSPACE_REQUEST_MODE="approval"
```

The environment values are hard ceilings. A TUI or Agent cannot expand them.
Allowed roots and transition paths are stored by the daemon and are omitted
from ordinary status events. `agent-pbx doctor` reports the effective policy
without printing its host paths.

For appliance-backed sessions, `Content` or `/workerbee content` independently
selects `tracked`, explicit `approved-paths`, or a bounded
`safe-working-tree` snapshot. Safe working tree excludes common secret paths,
keys, links, special files, virtual environments, dependency caches, and
oversized content. It is intended for trusted single-user workstations;
high-assurance environments should use tracked or explicitly approved paths.
OSS direct-host sessions do not use appliance snapshot policy.

The setup assistant can install reviewed workflow defaults without selecting a
backend or granting deployment tools:

```bash
agent-pbx setup plan \
  --project-root "$HOME/git" \
  --workerbee-preset trusted-platform-workbench
```

Committed new-user behavior remains observe-only, pinned plus approval, and
tracked content. Administrators may independently constrain or hide Access,
Workspace, and Content controls. The complete preset and environment reference
is in the [WorkerBee wiki guide](https://github.com/m4xx3d0ut/agent-pbx/wiki/WorkerBee-Integration).

`/workerbee switch oss` and `/workerbee switch debug` always begin with the
switcher's real non-mutating `--dry-run` result. Apply requires an unexpired
private transaction, unchanged backend evidence, exact typed confirmation, and
an additional privileged confirmation for platform-debug. Agent PBX verifies
both backend provenance and WorkerBee MCP capabilities after apply, attempts
automatic restoration on failure, and provides `/workerbee switch rollback`
for the last verified transaction. Switching is blocked while a gateway
mutation is active. Existing generation-bound sessions fail closed with a
rebind diagnostic after a completed switch; Agent PBX never silently retargets
a running session to the new backend.

Platform-debug posture is a separate, host-owned setting. The committed
default remains loopback-only. A workstation whose qualified debug appliance
owns local LAN DNS and HTTPS may opt in explicitly:

```bash
export AGENT_PBX_WORKERBEE_PLATFORM_DEBUG_POSTURE="native_lan"
```

The setting is included in preview and rollback evidence and must agree with
the source-owned switcher's durable platform-debug profile. The normal
`switch-debug` transaction consumes that profile, and the observed posture must
match before Agent PBX marks the switch verified. Selecting the same backend no
longer hides a loopback/native-LAN posture drift.

This is an Agent PBX host-control setting. It does not select a different
WorkerBee appliance for clients, alter the OSS/PaaS protocol, or affect PaaS
users that do not run Agent PBX. A user-appliance rollout remains a separate
WorkerBee release decision.

## Pull Request Review

Set `AGENT_PBX_PR_ENABLED=1` before starting the daemon to enable the `PRs` tab
for selected agents whose `metadata.cwd` is inside a GitHub repository. Agent
PBX uses the authenticated `gh` CLI on the MCP host; remote TUI clients only see
Agent PBX API results.

```bash
export AGENT_PBX_PR_ENABLED=1
export AGENT_PBX_GH_BIN=gh
export AGENT_PBX_PR_ALLOWED_REPOS=m4xx3d0ut/agent-pbx,the-cm-collective/k1s-private,the-cm-collective/k1s-workerbee-private
# Optional, only when gh cannot infer the intended GitHub repository.
export AGENT_PBX_GITHUB_REMOTE=upstream
# Optional, only when GitHub access needs a specific SSH identity.
export AGENT_PBX_GITHUB_SSH_COMMAND="ssh -i $HOME/.ssh/github-key -o IdentitiesOnly=yes -o IdentityAgent=none"
agent-pbx mcp restart --token dev-token
agent-pbx tui --token dev-token
```

The `PRs` tab lists open pull requests, status checks, details, changed files,
and URLs for the selected agent project. `Review` asks the selected agent to
review the PR; `Validate` asks it to run appropriate WorkerBee checks and report
results. In tmux direct mode these prompts are sent straight to the Codex pane.
Otherwise they are queued as `send_input` commands, so the target agent must be
polling in `use Agent PBX nohup` mode before the request can produce a new
Latest/Thread report. Agents can call `pbx_pr_context(agent_id, pr_number)` for
read-only PR context, but there is no agent-side merge tool.

Merging is operator-only and disabled by default. To expose the TUI/API merge
button, set `AGENT_PBX_PR_MERGE_ENABLED=1`; the merge request still requires
the server token and exact confirmation text such as `merge PR #12`. Use
`AGENT_PBX_PR_ALLOWED_REPOS` as a comma-separated allowlist for LAN lab runs.
If the PR tab reports that a repository is not allowed, add that `owner/repo`
value to the list or leave the variable empty to allow any repo visible to
`gh` on the MCP host.

By default, Agent PBX lets `gh` infer the GitHub repository from the selected
agent's working directory. If a project has multiple remotes and `gh` would pick
the wrong one, set `AGENT_PBX_GITHUB_REMOTE` to the remote name that points at
GitHub. Agent PBX then resolves `owner/repo` from that remote and passes
`--repo owner/repo` to `gh`. If GitHub SSH needs a specific key, set
`AGENT_PBX_GITHUB_SSH_COMMAND`; for repository-specific keys, set
`AGENT_PBX_GITHUB_SSH_COMMAND_OVERRIDES_JSON='{"owner/repo":"ssh ..."}'`.
Per-repo overrides take precedence over the global SSH command. The daemon
status reports whether an SSH command is configured, but does not expose the
command string.

## GitHub Issues

Set `AGENT_PBX_ISSUES_ENABLED=1` before starting the daemon to enable the
`Issues` tab for selected agents whose `metadata.cwd` is inside an allowed
GitHub repository. Issues reuse `AGENT_PBX_GH_BIN`,
`AGENT_PBX_PR_TIMEOUT_SECONDS`, `AGENT_PBX_PR_ALLOWED_REPOS`, and the GitHub
remote/SSH settings from the PR integration.

The `Issues` tab lists open issues and shows issue body, labels, assignees,
milestone, URL, and recent comments. `Mitigate` asks the selected agent to
investigate and report a fix path. In tmux direct mode the prompt is sent
straight to the Codex pane; otherwise it is queued as `send_input` and requires
the target agent to poll in `use Agent PBX nohup` mode.

Clearing is operator-only and disabled by default. To expose the TUI/API clear
action, set `AGENT_PBX_ISSUES_CLOSE_ENABLED=1`; each clear still requires a
mitigation summary comment and exact confirmation text such as
`clear issue #12`. Agents can call `pbx_issue_context(agent_id, issue_number)`
for read-only context, but there is no agent-side close/comment tool.

## Joplin Notes Integration

Set `AGENT_PBX_JOPLIN_API_URL` and `AGENT_PBX_JOPLIN_TOKEN` before starting the
Agent PBX daemon to enable the optional `Joplin` tab and MCP document export
tools. Credentials stay server-side; remote TUI clients only read Agent PBX API
results.

```bash
export AGENT_PBX_JOPLIN_API_URL=http://127.0.0.1:41184
export AGENT_PBX_JOPLIN_TOKEN=<joplin-api-token>
export AGENT_PBX_JOPLIN_NOTEBOOK="Agent PBX"
export AGENT_PBX_JOPLIN_BIN="$HOME/.joplin-bin/bin/joplin"
export AGENT_PBX_JOPLIN_PROFILE="$HOME/.config/joplin-agent-pbx"
export AGENT_PBX_JOPLIN_SYNC_ON_WRITE=1
agent-pbx mcp restart --token dev-token
agent-pbx tui --token dev-token
```

Agent PBX writes notes through the local Joplin REST API. To queue WebDAV syncs
after writes, enable `AGENT_PBX_JOPLIN_SYNC_ON_WRITE=1` and provide a Joplin CLI
path/profile. After each create, edit, delete, COPY note, or LOG append, Agent
PBX records a durable SQLite sync job and a background worker runs
`joplin --profile <profile> sync`. Note writes return before WebDAV sync
finishes. In managed-profile mode the status surface reports the queued sync
before the worker briefly stops the Data API, preserves the locally saved note
in the Joplin tab, and restores the API after success or failure. Leave this off
if a separate Joplin client or background process already syncs the profile.
If WebDAV sync uses E2EE, the dedicated profile must have its master key loaded;
otherwise Joplin may exit successfully while reporting `Master key is not
loaded`, and Agent PBX will surface that as a sync failure.

When first used, Agent PBX lazily creates one top-level Joplin notebook, then
nests notes as `project > agent`. Note titles use
`session-id-YYYYmmddTHHMMSSZ-COPY|LOG|DOC`. `Copy Latest` writes the selected
agent's latest report to a new Markdown note. The `Campaigns` tab can also copy
the selected campaign and its generated report detail to a new Markdown note
with `Copy Note (C)` or `/campaign copy`. `Start LOG` creates a growing log
note and appends queued operator prompts plus terminal agent responses until
`Stop LOG` is pressed. In tmux direct mode, an active LOG appends prompts sent
through Agent PBX, waits for the tmux pane to settle, then asks Codex for
`/copy` and appends the copied response. The tab also lists scoped notes,
previews Markdown, and supports quick create, rename, delete, and save controls
inside the Agent PBX notebook scope only.

The project folder name comes from the caller's route-safe logical Agent PBX
project identity; its absolute `metadata.cwd` remains separate and cannot
replace that identity during a report refresh. Note list/get requests never
create missing project or Agent folders. Folder creation occurs only for an
explicit note-creation operation.

The Joplin tab reports targeted write health separately from whole-profile E2EE
validation, for example `Writes: ok | Profile: E2EE locked 17`. Press
`Validate` or use `/joplin validate profile` to run the strict whole-profile
check. `/joplin sync` remains a compatibility alias. Historical failures remain
in Agent PBX status/events for audit; they do not roll back a note write that
completed successfully. After correcting a remote write failure, use
`/joplin retry write` to requeue the selected Agent or Operator's latest failed
targeted write without creating a duplicate note or invoking strict
whole-profile E2EE validation.

Encrypted items are shown as `🔒 decryption pending`, never as empty notes.
Agent PBX does not return encrypted payloads through its API and blocks edit,
rename, delete, append, and overwrite actions until the configured Joplin
profile decrypts the item. A targeted write succeeds after its declared note is
verified as plaintext even when unrelated encrypted objects remain. Strict
profile validation requires zero pending encrypted notes, resources, and
folders; otherwise that validation job fails with `JOPLIN_E2EE_LOCKED` and the
status line shows the pending count.

Joplin-native conflict copies are shown as `⚠ LOCAL` and kept read-only
because they are local recovery records without normal remote sync items. Use
`Promote Local` twice within five seconds, or `/joplin promote conflict`, to
create a revision-checked, uniquely titled normal note containing the same
Markdown. Agent PBX preserves the readable conflict and its encrypted original;
the promoted copy follows the regular targeted-sync path without requiring a
whole-profile E2EE decrypt pass.

Joplin actions are available from the tab buttons and the local TUI
palette/slash commands: `/joplin` opens the tab, `/joplin refresh` reloads
scoped notes, `/joplin new` creates a scoped note, `/joplin rename` renames the
selected note, `/joplin delete` confirms and deletes the selected scoped note,
`/joplin promote conflict` safely promotes a selected local conflict copy,
`/joplin copy` copies the latest Codex response in tmux direct mode, `/joplin
copy report` copies the latest PBX report, `/joplin log start` and `/joplin log
stop` control the growing LOG note, `/joplin save` saves the selected note body,
and `/joplin validate profile` queues a strict profile validation. `/joplin
sync` is retained as an alias for the same strict operation.

The Joplin tab buttons show their shortcut key directly, such as `New n` and
`Copy c`. Press `Ctrl+G` then that key; when focus is outside an editable note
body, `j` can be used instead of `Ctrl+G`.

The rendered reading view is keyboard-focusable and keeps a revision-scoped
position for each note and preview. Arrow keys and Page Up/Page Down therefore
work over desktop, SSH, and Termux without unchanged refreshes snapping back to
the top. Explicit Copy actions can copy selected Markdown or the whole note.
Paste is edit-only, revalidates the selected note revision, and confirms large
or multiline clipboard payloads using metadata rather than echoing their text.

In tmux direct mode, `/joplin copy` first reads the active Codex transcript when
Agent PBX knows the session id. If transcript capture is unavailable, it uses
Codex `/copy` and a local clipboard helper such as `wl-paste`, `xclip`, `xsel`,
`pbpaste`, `termux-clipboard-get`, or `tmux show-buffer`, then falls back to
visible tmux capture only as a last resort. If Codex opens an interactive
numbered `/copy` selector, Agent PBX sends Escape before continuing with the
fallback path so the pane is not left blocked. The tmux LOG path records a
transcript boundary before the operator prompt and only accepts transcript output
written after that boundary.

Agents can call `pbx_joplin_status` and `pbx_joplin_create_document` when the
operator asks for a Markdown note or document. Mermaid diagrams should be passed
as fenced Mermaid blocks so Joplin can render them safely. Default tests use a
fake Joplin API; for end-to-end development, run a disposable Joplin profile.

Configure WebDAV and end-to-end encryption in Joplin itself, then keep Agent PBX
pointed at the local REST API. Do not persist WebDAV or E2EE decrypt passwords in
`local.env`; enter them interactively in the dedicated Joplin profile or use an
external secret helper outside Agent PBX. A headless profile can be run in tmux:

```bash
joplin --profile ~/.config/joplin-agent-pbx
# Inside Joplin: :config sync.target 6
# Inside Joplin: :sync
# If encrypted: :e2ee decrypt
# Inside Joplin: :server start
```

Joplin documents the terminal Data API server and terminal sync client as
separate profile users. They must not operate the same profile concurrently.
The safe committed default is:

```bash
AGENT_PBX_JOPLIN_PROFILE_OWNER_MODE=external
```

In `external` mode, Agent PBX refuses CLI sync while a validated same-profile
Data API server is running. A dedicated single-user workstation may opt into:

```bash
AGENT_PBX_JOPLIN_PROFILE_OWNER_MODE=managed_cli
```

With an explicit `AGENT_PBX_JOPLIN_PROFILE`, Agent PBX verifies the profile
server PID, process owner, executable, and command; stops that exact server;
runs one profile-locked sync and restarts the Data API server. Targeted writes
then verify only their declared note and do not invoke whole-profile decryption.
Strict profile validation additionally runs a non-interactive E2EE decrypt retry
before restoring the server and fails when decryption cannot complete. Agent PBX
never stops an ambiguous or foreign process. Unrelated encrypted items remain
visible as a separate profile-health warning without failing a verified targeted
write.

At daemon startup, `managed_cli` also verifies the configured profile's Data API
process and starts it when the recorded process is absent and the API is not
reachable. This restores Joplin after a host restart without a competing service
manager. An already-live server must pass the same PID, owner, executable,
command, and profile checks; an unverified listener or process fails closed and
does not block the rest of Agent PBX from starting. Do not run an independent
restart loop against the same managed profile because it could relaunch the Data
API server during Agent PBX's exclusive CLI sync window.

The managed decrypt pass uses only Joplin's own cached master-key credential.
Agent PBX does not receive or persist the E2EE password. If the credential is
missing or Joplin's crypto worker fails, the validated API server is restored
and the sync reports `JOPLIN_E2EE_PASSWORD_REQUIRED` or
`JOPLIN_E2EE_DECRYPT_FAILED`. Unlock the dedicated profile interactively before
retrying. If the master key already loads but the crypto worker still fails,
use a supported Joplin client/runtime that can decrypt the item and keep its
encrypted payload intact until recovery succeeds. Do not put the password in
`local.env` or a command-line argument.

For E2EE troubleshooting from a shell:

```bash
joplin --profile ~/.config/joplin-agent-pbx e2ee status
joplin --profile ~/.config/joplin-agent-pbx
# Inside Joplin: :e2ee decrypt
# Then retry: :sync
```

The Joplin API token is still sensitive. Store it only in
`${XDG_CONFIG_HOME:-~/.config}/agent-pbx/local.env` or repo-local `local.env`
with `chmod 600`, and treat the Joplin profile directory as private.

## Files TUI Browser

The TUI includes a `Files` tab for the selected agent project. Agents must
register with `metadata.cwd`; Agent PBX lists files relative to that directory
and rejects absolute paths, parent traversal, and symlink escapes. Generated or
noisy directories such as `.git`, `.venv`, `node_modules`, `artifacts`, and
`runs` are hidden by default. Sensitive names and suffixes such as `.env`,
`local.env`, private key files, token files, and credential files are excluded
from text copy, editor, search, and diagnostics actions.

Selecting a text file shows a bounded text preview. PNG images and GIF first
frames render as a terminal-native color block preview plus a grayscale text
fallback when Agent PBX can decode them; other binary files and unsupported
image formats show metadata such as size, MIME type, and image dimensions when
detectable. Install `agent-pbx[images]` to enable optional Pillow decoding for
additional formats such as JPEG and WebP. If `chafa` is installed on the host,
Agent PBX can use it as a best-effort fallback renderer. The preview avoids
terminal-specific image protocols, so it works across desktop terminals, SSH,
tmux, and Termux.

Use the Files tab search box to run a bounded ripgrep-style project search. If
`rg` is available on the daemon host, Agent PBX uses it with ignored and
sensitive paths excluded; otherwise it falls back to a Python text search. Search
results can be selected to preview a match. `Copy Path` copies the selected
project-relative path, and `Copy Text` copies the full bounded text document for
the selected file through the same guarded API.

The Files tab provides `Open Default`, `Open Text`, and `Open Native`. `Open
Default` follows `AGENT_PBX_EDITOR_DEFAULT_SURFACE`; the committed fallback is
`textual`. `Open Text` always loads the guarded Textual editor, while `Open
Native` routes the selected file directly into the managed terminal editor.

The Textual editor provides syntax highlighting when Textual has a language
parser available. Buffers are cached per Agent or Operator, so unsaved edits
survive moving between tabs during the TUI session. `Save` writes UTF-8 through
an optimistic lock using the loaded file hash or mtime and reports a conflict if
the file changed on disk. Returning from Neovim to a clean Textual buffer
refetches the file, so native-editor writes do not leave a stale editable copy.
A dirty Textual buffer must be saved or reverted before its project can open in
the native editor. `F9`, `Full F9`, or `/view fullscreen` toggles the complete
active right-side workspace full width while keeping the TUI title and footer
visible. The selected right tab and its terminal/editor state are preserved;
the compatibility command `/editor fullscreen` invokes the same layout action.

`Native` or `/editor terminal` starts or attaches a project-rooted managed
editor without requiring a file to be staged in Textual. `/editor workspace`
uses the configured default surface. When terminal is the configured default,
selecting the Editor tab or running `/editor workspace` lazily opens that empty
project workspace. Agent PBX discovers Neovim, Vim, and Nano, or reads
allowlisted structured argument profiles from
`AGENT_PBX_TERMINAL_EDITOR_PROFILES`. `workspace_argv` defines the fileless
startup command; older profiles derive a compatible prefix before `{line}` or
`{path}`. Agent PBX executes argv directly without a shell.

Neovim runtimes use a private RPC socket. Files selected through `Open Native`
or `/editor terminal open` use `tab drop`: the initial empty buffer receives the
first file, a new file opens in another tab, and a file already visible is
reused without disturbing other buffers or tabs. Paths still pass the same
project-root, sensitive-name, symlink, traversal, and regular-file checks as the
Textual editor. Review-readonly sessions may open a managed editor only when
their registered cwd is the explicit writable `metadata.work_root`.

Each editor runs on its own editor-only tmux server and cannot attach to, move,
stop, or reuse a Codex runtime pane. `/editor terminal close` stops only that
editor. Editor identity is stored in SQLite and validated against its tmux
socket, pane, PID/start time, project root, and RPC socket after daemon or TUI
restart. The default daemon shutdown policy is `detach`; set it to `stop` when
daemon shutdown should end editor runtimes. If identity validation marks a saved
mapping stale, `/editor terminal forget` removes the record only after the
daemon proves the recorded editor is no longer live; it never kills an
unverified process.

```bash
export AGENT_PBX_EDITOR_DEFAULT_SURFACE="terminal"
export AGENT_PBX_TERMINAL_EDITOR_PROFILES='{"nvim":{"label":"Neovim","argv":["nvim","+{line}","--","{path}"],"workspace_argv":["nvim"]}}'
export AGENT_PBX_TERMINAL_EDITOR_DEFAULT="nvim"
export AGENT_PBX_TERMINAL_EDITOR_SHUTDOWN_POLICY="detach"
```

`Check` runs best-effort diagnostics for the editor file through the daemon.
Agent PBX currently supports `ruff` and `mypy` when installed on the daemon host;
`auto` prefers the first available supported tool and returns a structured
unavailable result when neither is present. Diagnostics are bounded by timeout
and remain scoped to the selected agent's registered cwd.

The Agent PBX prompt composer can complete project paths with `@`. Type a
project-relative reference such as `@README` or `@src/ag` and press `Tab`;
Agent PBX loads the needed project directory before completing. In native tmux
mode, the embedded Codex terminal remains transparent and Codex owns raw `@`
input. Open `Ctrl+P`, choose `/joplin prompt`, and compose there when PBX must
expand a scoped reference before sending it to Codex.

Joplin project notes can be referenced with `@joplin:`. Type
`@joplin:Release` and press `Tab` to complete project note titles; if the
Joplin tab has not been opened yet, Agent PBX lazily loads the selected
project's note index first. On send, Agent PBX fetches each referenced note body
fresh and appends a `Joplin Note References` Markdown section to the prompt, so
`Review @joplin:weekly-updates-052926-060826 and @joplin:Release-Checklist`
gives Codex both note bodies in one message. If a referenced note cannot be
resolved inside the selected project scope, the prompt is not sent. Reference
tokens are exact note slugs; use `Tab` completion when title wording is unclear.
With a native Codex pane focused, use `Ctrl+P` → `/joplin prompt`; typing
`@joplin:` directly into Codex invokes Codex's own `@` behavior and is not
intercepted by Agent PBX.

Operator prompts can reference caller agents with `@caller:`. Select an
operator agent, type `@caller:project` or `@caller:Backend`, and press `Tab` to
complete known caller agents from the Agents table. When an operator prompt
uses `@caller:`, following `@joplin:` references resolve in that caller's
project note scope until another `@caller:` appears. For example,
`@caller:api @joplin:Runbook @caller:web @joplin:Runbook` can attach two
different Runbook notes from two caller projects. On send, a `@caller:`
reference creates or reuses that caller's fork, keeps the prompt on the root
operator session, and appends a `Caller Agent References` Markdown section with
the exact `agent_id`, project, PBX mode, status, active campaign count, active
fork identity, and tmux pane when known.

Operator prompts can also reference GitHub pull requests and issues with
`@pr:<number>` and `@issue:<number>`, or natural references such as `PR #7`,
`pull request #7`, and `issue #12`. These references scope to the nearest
preceding `@caller:` token. If the operator was started from a caller, that
caller is implied, so `Review PR #7 and assess issue #12.` loads context from
the source caller's repository without an explicit caller tag. If an operator
has no implied source and a prompt contains exactly one `@caller:`, PR or issue
references before that tag also use that caller, so `Review PR #7 for
@caller:api and assess issue #12` works as expected. Prompts may mix multiple
caller scopes; Agent PBX fetches read-only PR and issue detail before send and
appends a `GitHub PR and Issue References` Markdown section.

The `Joplin` tab lists notes from the selected project folder and its
descendants under the Agent PBX notebook. That means notes created directly in
Joplin under the project can be opened, edited, renamed, saved, deleted, and
referenced from Agent PBX. COPY and LOG actions still create agent/session
notes so response captures and growing logs remain attributable to a specific
agent run.

## Debug Runs

Use `--debug` on the foreground server or daemon for verbose PBX request and
MCP tool logs. Use `--transcript` on simulator commands to write JSONL CLI
transcripts:

```bash
agent-pbx mcp serve --debug --token dev-token
agent-pbx sim-agent --token dev-token --transcript runs/sim-agent.jsonl
agent-pbx sim-client --token dev-token --agent-id sim-agent-1 \
  --message "Proceed" --transcript runs/sim-client.jsonl
```

For a bounded TUI smoke feed, add `--debug-smoke` or set
`AGENT_PBX_DEBUG_SMOKE=1`. This registers `sun-tzu-smoke-1` through
`sun-tzu-smoke-3`, emits one or two short Sun Tzu quote reports immediately and
then every random 30-60 seconds, and stops after five minutes.

```bash
agent-pbx mcp start --debug --debug-smoke --token dev-token
```

## TUI Notifications

The TUI keeps visual flash and terminal bell notifications off by default for
the localhost workflow. Enable either at launch with environment variables:

```bash
AGENT_PBX_TUI_FLASH=1 agent-pbx tui --token dev-token
AGENT_PBX_TUI_BELL=1 agent-pbx tui --server http://192.168.1.25:8765 \
  --token dev-token
```

For a local container image, bake defaults in with build args:

```bash
docker build --build-arg AGENT_PBX_TUI_FLASH=1 \
  --build-arg AGENT_PBX_TUI_BELL=1 \
  --build-arg AGENT_PBX_TUI_AGENT_BLINK=1 \
  --build-arg AGENT_PBX_TUI_THEME=1337 \
  --build-arg AGENT_PBX_TUI_CUSTOM_THEME_NAME=1337 \
  -t agent-pbx:tui .
```

The same options are available from the TUI `Settings` screen with the `s`
hotkey. Alerts fire for new agent registrations, new reports, and command
acknowledgements. The Agents table also highlights unseen latest reports with
`NEW`, and the top alert bar blinks for unseen latest reports by default. Click
the blinking alert to jump directly to the first unseen agent's `Latest` tab.
Disable that with `AGENT_PBX_TUI_AGENT_BLINK=0` or the `Unseen blink` setting.

Press `F8` to review pending DM scopes, then host scope permissions, then
ordinary alerts. F8 visits the oldest pending item first within each group.
Approve or deny a scope using its review screen. Events show the
latest entries first. In the Agents and Operators action rows, `Tab` and
`Shift+Tab` scroll clipped buttons into view. Inspect the selected agent to
see its PBX reporting mode.

The TUI layout defaults to `adaptive`: wide terminals use a side-by-side
Agents/right-pane split, narrow terminals use compact full-width agent views,
and very small terminals use a tiny mode that shows only Agents or Events on
the home screen. Override with
`AGENT_PBX_TUI_LAYOUT=adaptive|split|compact|tiny` or the `Layout` setting.
Selecting an agent in compact or tiny mode opens a full-width view with
`Latest`, `Thread`, `Files`, `WorkerBee`, `PRs`, `Issues`, `Campaigns`, and
configured optional tabs such as `Joplin`; press `b` to return to the agent
list. In tiny mode, press `e` on the home screen for Events and `a` to return
to Agents.

For very low-power terminals where the TUI is mostly an alert board, enable
low-power watch mode. It keeps server event alerts active, slows periodic
safety refreshes, avoids rendering hidden Events in tiny mode, and skips hidden
selected-agent detail refreshes until you open an agent:

```bash
AGENT_PBX_TUI_LAYOUT=tiny \
AGENT_PBX_TUI_THEME=cyberpunk \
AGENT_PBX_TUI_TMUX=0 \
AGENT_PBX_TUI_LOW_POWER=1 \
AGENT_PBX_TUI_AGENT_REFRESH_SECONDS=15 \
AGENT_PBX_TUI_ATTENTION_BLINK_SECONDS=3 \
agent-pbx tui --server http://192.168.1.25:8767 --token "$AGENT_PBX_TOKEN"
```

In split layout, adjust the Agents/right-pane width with `[` and `]`; press
`0` to reset to the default 42% Agents width. The same controls are available
from Settings, and `AGENT_PBX_TUI_SPLIT_PERCENT=25..75` can set the launch
default. Mouse-drag splitters are intentionally deferred because the current
Textual version does not provide a native splitter and keyboard controls work
better over SSH and mobile terminals.

Use `g` followed by `1` through `9` to jump directly to the first nine visible
agents' `Latest` tabs; `g` then `0` jumps to the tenth visible agent. The
sequence is ignored while typing in follow-up inputs, avoiding terminal
`Alt+number` tab-switching conflicts.

Press `p` from the Agents table, or use `Star/Unstar`, to pin an agent near the
top of the Agents list. Starred agents are sorted by latest activity above
unstarred agents, which are also sorted by latest activity. Star selections
sync through the Agent PBX server so a workstation TUI and a remote watch TUI
show the same pinned agents; the TUI settings file keeps a local cache/fallback.
Press `h` or `Show Hidden` to include hidden agents in the Agents table; hidden
rows show a `Hidden` marker. Select a hidden row and press `H` or `Unhide` to
restore it without waiting for the agent to reconnect.

For high-volume cleanup, use `Prune` or `/agents prune` to preview a reversible
batch hide of old unstarred terminal caller sessions. The default preset keeps
starred agents, operators, operator forks, queued agents, active campaigns, and
agents involved in active operator forks, handoffs, knowledge links, or project
spawn requests. `/agents prune apply` applies the latest preview using fresh
live state, and `/agents prune undo` restores the latest unapplied batch.
`/agents prune stale` previews old stale nonterminal callers, and
`/agents prune forks` previews old operator forks only when they have no
recorded tmux pane and no active operator relationship. Bulk prune is hide-only;
bulk thread purge is intentionally not supported.

Press `Ctrl+P` to open the command palette. Agent PBX adds slash-style operator
commands such as `/detail`, `/ping`, `/esc`, `/ctrlc`, `/restart`, `/tmux`,
`/workerbee`, `/campaigns`, `/campaign report`, `/campaign copy`,
`/operator fork prev`, `/operator fork next`, `/operator fork review`,
`/operator handoffs`, `/operator handoff preflight`, `/operator handoff approve`,
`/operator handoff launch`, `/operator knowledge links`, `/operator knowledge send`,
`/operator kb`, `/operator kb detail`, `/operator kb proposed`,
`/operator kb proposed detail`, `/operator kb seed`, `/operator kb compile`,
`/operator kb reindex`, `/operator kb promote`, `/operator kb reject`,
`/operator kb retire`, `/operator project spawn`,
`/operator project spawn inspect`, `/operator project spawn cancel`,
`/codex update`, `/pr`, `/pr refresh`,
`/pr review`, `/pr validate`, `/pr url`, `/pr merge`, `/issue`, `/issue refresh`, `/issue mitigate`,
`/issue url`, `/issue clear`, configured `/joplin`, `/joplin new`,
`/joplin rename`, `/joplin delete`, `/joplin copy`,
`/joplin copy report`, `/agents prune`, `/agents prune apply`,
`/agents prune stale`, `/agents prune forks`, `/agents prune undo`,
`/show hidden agents`, `/unhide agent`, `/palette history`,
`/palette history clear`, `/navigation back`, `/navigation forward`,
`/editor terminal`, `/editor terminal close`, `/editor terminal forget`,
`/workerbee switch oss`, `/workerbee switch debug`,
`/workerbee switch rollback`,
`/theme minimal`, and `/layout compact`.
`/cancel` marks a stale or abandoned session canceled in PBX; it does not send
an Escape key. Use `/esc` when you need a real Escape key event. In tmux direct
mode, `/esc` sends `tmux send-keys Escape` to the selected Codex pane. Outside
tmux direct mode, it queues a `send_key` command with `key="escape"` for
nohup-mode agents that poll PBX. Use `/ctrlc` in tmux direct mode to send
`tmux send-keys C-c` to the selected Codex pane, for example to back out of a
`/side` chat. Use `/restart` or `/codex restart` in tmux direct mode to type
Codex `/quit`, wait briefly for Codex to exit (the containing shell may remain),
then relaunch the known Codex session when Agent PBX can recover its metadata.
If the retained Agent or Operator has no ready v2 runtime mapping, the same
explicit restart creates a fresh pane on the configured managed tmux server,
resumes the preserved Codex session, registers and verifies the new mapping,
and leaves the stale or absent pane reference behind. Agent PBX refuses to
create a pane when the daemon cannot verify mapping state, preventing an
unreachable runtime from being duplicated. Existing-pane stop, purge, restart,
and resume actions require an exact executable/socket/server/session/window/pane
match and never fall back to the process-default tmux server; colliding pane IDs
therefore fail safely. For a canceled, inactive edit fork, a durable mapping in
`missing` state is treated as historical local evidence only after a fresh
daemon probe agrees with the Agent's recorded server mode/ID, tmux session and
pane, and Codex session; the writer lease is empty; and the recorded process is
conclusively absent. A fresh local/outer tmux listing must also contain no pane
owned by that Agent. A same-number pane on another tmux server does not revive
that stale mapping. Unreadable process evidence, missing provenance, a live
process with matching start identity, an active writer, embedded-terminal
state, and every
non-missing runtime state continue to block reconciliation. A readable PID with
different start ticks proves that the registered process identity is gone;
an existing but unreadable or malformed `/proc/<pid>` remains ambiguous. Use
`/codex update` to ask the Agent
PBX daemon to run the allowlisted npm update for
`@openai/codex`, then use `/restart` or `/codex restart` to move long-lived
caller, root-operator, and fork panes onto the updated executable. TUI-owned
operators and forks can be relaunched automatically; caller panes require a known
Codex session id and restart through the current configured shell `codex` command
when no pinned command is stored.

In the Agent PBX prompt composer, type `/` and press `Tab` to complete slash commands inline,
or type `@` and press `Tab` to complete project paths. Type `@joplin:` and
press `Tab` to complete project-scoped Joplin note titles from cache, with lazy
loading on first use. In operator prompts, `@joplin:` completion uses the
nearest preceding `@caller:` scope when one exists. Type `@pr:` or `@issue:`
and press `Tab` to complete cached or lazily loaded source-repository pull
request and issue numbers; operator completion uses the nearest preceding
`@caller:` or the operator's implied source caller. Type `@caller:` while an
operator is selected to complete caller agent references. Repeated `Tab` cycles
matches; exact local commands such as `/esc` or `/theme minimal` execute
locally on `Enter` instead of being sent to the agent.

When `Latest` contains the native embedded Codex terminal, open the PBX command
palette with `Ctrl+P` and choose `/joplin prompt` for `@joplin:` completion and
expansion. Raw `/` and `@` typed in the terminal remain native Codex input.

Use `/plan` to toggle Codex plan mode for the selected agent. In tmux direct
mode, Agent PBX types `/plan` with tmux key events so Codex handles it as an
interactive slash command; outside tmux mode, it queues the same `send_input`
command for agents that poll PBX.

When a plan response presents choices, reply from the Latest input or palette
with `/plan:1 optional notes` or `/plan sel:1 optional notes`. Agent PBX turns
that into the normal `Selected plan option:` follow-up and preserves structured
choice metadata when the latest report or selected thread item includes
`plan_options`. Palette entries such as `/plan latest 2: ...` and
`/plan thread 1: ...` prefill the reply syntax for quick editing.
When tmux direct mode is enabled for the selected agent, the palette also
exposes git helpers:
`/gitstatus` sends `!git status`, `/gitdiff` opens an optional target prompt
and sends `!git diff`, `/gitpush` sends `!git push origin HEAD` by default or
`!git push origin <branch>` when given a branch/ref, and `/gitstageandcommit`
asks Codex to stage and commit the current changes. From the Latest input, use
`/gitpush` for the current branch or `/gitpush dev` for an explicit branch/ref.

Custom palette slash commands can be defined in
`${XDG_CONFIG_HOME:-~/.config}/agent-pbx/slash-commands.json`, or another file
set with `AGENT_PBX_TUI_COMMANDS_FILE=/path/to/slash-commands.json`. They are
local TUI shortcuts for tmux direct mode: Agent PBX sends the configured prompt
into the selected agent's Codex pane, but does not create MCP tools or PBX
queued commands. Reload them without restarting the TUI with `/commands reload`.

```json
{
  "commands": [
    {
      "name": "/review",
      "description": "Ask Codex to review current changes",
      "prompt": "review the current changes"
    },
    {
      "name": "/testfile",
      "description": "Run focused tests for a target",
      "prompt": "run focused tests for {arg}",
      "arg_label": "Target",
      "arg_placeholder": "tests/test_tui.py",
      "arg_required": true
    },
    {
      "name": "/shell",
      "description": "Run a Codex passthrough command",
      "prompt": "!{arg}",
      "arg_label": "Command",
      "arg_required": true
    }
  ]
}
```

Each command needs a slash-prefixed `name` and a non-empty `prompt`. Built-in
palette names win over custom names, and duplicate custom names are skipped.
`{arg}` is the only supported placeholder; commands that use it open a small
input prompt before sending.

The palette keeps a bounded, deduplicated history of selected command names.
Up and Down traverse that history only while the palette input owns focus.
Prompt bodies and command arguments are never recorded, sensitive command
classes are excluded, and persistence is off by default. Use `/palette history`
to inspect it, `/palette history clear` to erase it, and `/palette history
persistence on|off` to control private local persistence.

### Additional Theme Presets

The following presets are available alongside the original Cyberpunk,
Cyberpunk Accessible, Minimal, Cosmec Crisp, and dynamic custom themes.
Choose one in `Settings -> Theme`, use `/theme <selector>`, or set
`AGENT_PBX_TUI_THEME` for a launch.

| Theme | Mode | Selector |
|---|---|---|
| Dracula | Dark | `dracula` |
| Catppuccin Latte | Light | `catppuccin-latte` |
| Catppuccin Frappé | Dark | `catppuccin-frappe` |
| Catppuccin Macchiato | Dark | `catppuccin-macchiato` |
| Catppuccin Mocha | Dark | `catppuccin-mocha` |
| GitHub Light | Light | `github-light-default` |
| GitHub Dark | Dark | `github-dark-default` |
| Solarized Light | Light | `solarized-light` |
| Solarized Dark | Dark | `solarized-dark` |

![Nine additional Agent PBX theme presets](https://raw.githubusercontent.com/m4xx3d0ut/agent-pbx/b60b3efeca3aedf28418fe1d249e4a42ceeb5731/docs/assets/theme-pack.png)

```bash
AGENT_PBX_TUI_THEME=catppuccin-mocha agent-pbx tui
```

The original theme palettes and default selection are unchanged. Legacy
`github`, `github dark`, and `github-dark` selectors continue to select
Cyberpunk; use the explicit `-default` selectors for the new GitHub themes.
Custom themes keep their names and palettes. If a custom name matches a
preset, the custom theme takes precedence; rename the custom theme to use
that preset.

These presets style the PBX frame, controls, and status labels. They preserve
the layout, shortcuts, status meanings, and labels. Native terminal output
keeps an independent dark canvas, and the code editor retains its selected
syntax theme. Selection text and status foregrounds are adapted for readable
contrast without changing the source accent palettes.

Palette references: [Dracula](https://spec.draculatheme.com/),
[Catppuccin](https://catppuccin.com/palette/),
[GitHub Primer](https://github.com/primer/github-vscode-theme), and
[Solarized](https://ethanschoonover.com/solarized/).

### Custom Theme Creation Guide

The original theme choices include `cyberpunk`, the opt-in
deuteranopia-friendly `cyberpunk-accessible` with visibly distinct deep-teal
surfaces and stronger foreground contrast, `minimal`, the light Apple-inspired
`cosmec-crisp`, and the bundled custom `1337` theme. To create your own theme,
rename the custom theme, select it, then override the color slots with
environment variables. Keep personal palettes in your gitignored `local.env`
or shell profile.

```bash
AGENT_PBX_TUI_CUSTOM_THEME_NAME=aurora \
AGENT_PBX_TUI_THEME=aurora \
AGENT_PBX_TUI_CUSTOM_PRIMARY="#7dd3fc" \
AGENT_PBX_TUI_CUSTOM_SECONDARY="#c084fc" \
AGENT_PBX_TUI_CUSTOM_WARNING="#facc15" \
AGENT_PBX_TUI_CUSTOM_ERROR="#fb7185" \
AGENT_PBX_TUI_CUSTOM_SUCCESS="#4ade80" \
AGENT_PBX_TUI_CUSTOM_ACCENT="#f0abfc" \
AGENT_PBX_TUI_CUSTOM_FOREGROUND="#e5eefc" \
AGENT_PBX_TUI_CUSTOM_BACKGROUND="#050814" \
AGENT_PBX_TUI_CUSTOM_SURFACE="#0f172a" \
AGENT_PBX_TUI_CUSTOM_PANEL="#111827" \
AGENT_PBX_TUI_CUSTOM_BOOST="#1e293b" \
agent-pbx tui --token dev-token
```

Use `FOREGROUND` and `BACKGROUND` for normal text and the terminal base.
`SURFACE` and `PANEL` shape input boxes, modals, and panes. `PRIMARY`,
`SECONDARY`, and `ACCENT` drive active UI elements and borders. `SUCCESS`,
`WARNING`, and `ERROR` preserve operational meaning, so keep them distinct.
`BOOST` is a stronger contrast color used for highlights. After launching, use
`Settings -> Theme` or `/theme <name>` from the palette to switch back to your
custom theme if another theme is selected.

The Agent PBX frame theme and the Codex code/diff syntax theme are separate
surfaces. Install and select the managed Codex theme with:

```bash
agent-pbx codex theme install
agent-pbx codex theme status
```

The installer writes `agent-pbx-1337.tmTheme` under `$CODEX_HOME/themes`,
updates only `tui.theme` in Codex configuration, creates a configuration backup
when one already exists, and refuses to overwrite a drifted or unsafe theme
file unless `--force` is explicitly supplied after review. Existing Codex
processes must be restarted/resumed at a safe turn boundary before a corrected
process environment and startup theme are guaranteed to take effect. `doctor`
reports both managed-theme posture and a stale `NO_COLOR` retained by the
dedicated runtime tmux server.

### Managed Workspace Launch

The v2 project picker discovers Git repositories beneath daemon-approved roots.
Configure one or more roots in the daemon environment; use `:` between roots on
Linux and macOS:

```bash
AGENT_PBX_PROJECT_ROOTS="$HOME/git:$HOME/worktrees"
```

The daemon reads this value at startup, so restart the Agent PBX daemon after
changing it. Press `F10` or run `/workspace launch` to choose a repository and
launch either a caller Agent or a caller Agent plus its root Operator and
default edit fork. `/agent launch` remains an alias for the same picker, while
`/operator start` and `Shift+O` start an Operator for the selected registered
caller. Plain `F10` remains PBX-owned under embedded-terminal focus;
`Shift+F10` sends F10 to Codex.

Managed caller launch now includes a deterministic, audited registration
bootstrap in the initial Codex command. It disables the startup update check so
an upgrade interstitial cannot consume that prompt, exposes only the caller
registration/report Agent PBX tools, auto-approves those explicitly enabled
tools, and leaves unrelated approval escalation disallowed by the caller's
normal launch policy. Retries with the same Agent, repository, profile, runtime
mode, and source Codex session return the existing ready mapping rather than
creating a second pane. The source session identifier and bootstrap digest are
retained as launch provenance.

TUI-created root Operators, edit forks, and review forks launch on the selected
runtime tmux server and immediately register the exact server socket, session,
window, pane, process, Codex-session evidence, and outer-client provenance.
This avoids a manual reconciliation window before handoff preflight can address
the new pane.

Agent PBX v2 enables the native local tmux path by default when the TUI uses a
loopback daemon and `tmux` is available. `Latest` embeds a PTY-backed normal
tmux client attached to the selected PBX-managed runtime. Codex keeps its native
selectors, warning view, approvals, paste, mouse, resize, cursor state, and tmux
scrollback. The captured pane renderer and separate input remain available as a
compatibility fallback in Agent PBX 2.2.0. Legacy-path removal still requires
measured parity, a supported migration path, and published notice.

The committed runtime-server default is `dedicated`, which works whether or not
the TUI itself runs in tmux. Set
`AGENT_PBX_TUI_TMUX_RUNTIME_SERVER_MODE=outer_if_present` in a private
workstation config to reuse a validated outer tmux server and enable targeted
`switch-client` pop in/out over local or SSH clients. Same-server mode rejects
recursive attachment to the PBX TUI session, namespaces managed sessions, and
targets only the initiating client.

Set `AGENT_PBX_TMUX_BIN` to an absolute executable path when Agent PBX should
use a qualified tmux build without replacing the host package. The daemon,
TUI, embedded clients, managed launches, reconciliation, and doctor use the
same selection. Runtime mappings record the binary that created them so a
legacy server can retain its matching client during a staged migration.
Set `AGENT_PBX_TMUX_RUNTIME_SOCKET` to an absolute user-owned socket path when
separate Agent PBX installations or qualified tmux versions must use distinct
failure domains. The default remains the user-local
`$XDG_RUNTIME_DIR/agent-pbx/runtime-tmux.sock`.

`AGENT_PBX_TUI_TMUX=1` and `AGENT_PBX_TUI_EMBEDDED_TERMINAL_V2=1` explicitly
enable the native local path. Press `Ctrl+T` from `Latest` to toggle it
for the selected entity. Tmux controls are disabled when tmux is unavailable or
the API URL is remote. Use `agent-pbx remote ssh-attach` for full-fidelity remote
terminal access; the WSS client is the observer/control path.

Plain configured function keys remain global PBX navigation even under terminal
focus: `F1` Agents, `F2` Events, `F3` view, `F4` input, `F5` Operators,
`F6/F7` fork navigation, `F8` next alert, `F9` right-pane fullscreen, `F10` workspace launch,
and `F11/F12` navigation back/forward. Repeated F8 presses
focus and acknowledge one displayed Agent/Operator alert at a time. Approval
centers are single-flight: F8 never stacks duplicate modals. Pressing F8 while
the approval center is frontmost closes that reviewed center and advances to
the next unreviewed approval or report alert. An unresolved approval remains
durable and can be reopened after the alert cycle; a nested confirmation must
be completed or dismissed before cycling.
Shift+F1–F12 is translated to unmodified child F1–F12. Thus F2
always focuses Events while Shift+F2 opens Codex warnings. The input layer also
recognizes xterm F13–F24 aliases, and the key probe documents terminal-specific
SSH or Termux sequences.

After F3 focuses the right-side tab row, Shift+F1–F11 select the stable Latest,
Codex, Thread, Files, Editor, WorkerBee, PRs, Issues, Campaigns, KB, and Joplin
destinations. `1..9`, `0`, and `-` provide a portable fallback while the tab row
has focus. These shortcuts are focus-scoped: under Codex or Neovim focus,
Shift+F keys continue to reach the child terminal.

F11/F12 history is private to each TUI process and records stable entity/tab
identities, not row positions. It skips hidden, deleted, or unavailable
destinations safely. `/navigation back` and `/navigation forward` expose the
same traversal from the palette.

Managed sessions pin Enter to submit and `Ctrl+J` to editor newline. The
embedded terminal normalizes Shift+Enter, Alt+Enter, and Ctrl+Enter to that
portable newline when the client reports those combinations distinctly. Use
`/pbx keymap` for the combined ownership map and `/codex keymap` for Codex's
native keymap viewer.

The runtime tmux server owns scrollback; managed Codex profiles use
`alternate_screen = "never"`. The embedded client is disposable, and closing or
restarting the TUI does not stop Codex. Only one client receives the writer
lease; observers cannot inject input or control authoritative geometry.
With tmux-owned scrolling enabled, Page Up enters and scrolls copy mode; arrows
and Page Up/Page Down then navigate history. `/tmux scrollback` remains the
explicit Android/Termux and SSH fallback.

Each TUI process also records bounded, private lifecycle evidence under
`${XDG_DATA_HOME:-~/.local/share}/agent-pbx/tui-runtime`. `events.jsonl`
contains start, clean-exit, interrupted-exit, crash, and stale-run events;
`stderr/` contains a redacted per-run stderr capture; and `active/` contains a
PID/start-time-qualified marker while a client is alive. A hard-killed client
is recognized on the next launch and its marker is retained under `unclean/`.
This evidence is intentionally separate from managed tmux runtimes: recording
or recovering a TUI client never stops Codex or its runtime pane. Files are
user-private, bounded by rotation/retention, and redact the configured PBX
token plus common bearer/query credential forms. Set
`AGENT_PBX_TUI_RUNTIME_ROOT` only when a private alternate evidence directory
is required.

The retained capture fallback uses `AGENT_PBX_TUI_TMUX_CAPTURE_LINES` and
`AGENT_PBX_TUI_TMUX_REFRESH_SECONDS`. Set
`AGENT_PBX_TUI_COMPAT_TERMINAL_CAPTURE=0` only after native-terminal parity is
confirmed on that host. `AGENT_PBX_COMPAT_POLLING` and
`AGENT_PBX_TUI_COMPAT_THREAD` independently gate the other retained v2.0 paths.
Doctor and `/healthz` report this compatibility posture.

The daemon's read-only Codex event bridge associates structured subagent
threads and recent lifecycle items with the exact Codex thread already bound to
an Agent or Operator. The right-side runtime tree above `Latest` then shows the
bounded child lifecycle beneath that owner. It remains hidden until capability
is observed and excludes child prompts, paths, hidden reasoning, tool content,
and path-derived roles. `AGENT_PBX_CODEX_EVENT_BRIDGE=0` disables the bridge;
`AGENT_PBX_CODEX_EVENT_BRIDGE_TRANSPORT=sidecar` bypasses shared-daemon
probing. Qualification evidence is recorded in
[the v2.1.2 subagent activity note](https://github.com/m4xx3d0ut/agent-pbx/blob/dev/docs/acceptance/v2.1.2-subagent-activity.md).

On tiny terminals the existing compact controls remain available. Android
Termux can emit F8 with `Volume Up+8`; terminals that cannot distinguish shifted
function keys can use the configured PBX leader fallback. Touch focus debugging
remains available with `AGENT_PBX_TUI_MOUSE_DEBUG=1`.

For local tmux-direct testing, use report mode unless you specifically need PBX
queued follow-ups: tell the agent `use Agent PBX`, not `use Agent PBX nohup`.
The TUI will still show reports, plan alerts, and thread history, while
interaction goes directly through tmux and does not require poll or ping cycles.

TUI checkbox, layout, and theme selections persist between sessions in
`${XDG_CONFIG_HOME:-~/.config}/agent-pbx/tui-settings.json`. Set
`AGENT_PBX_TUI_SETTINGS_FILE=/path/to/tui-settings.json` to use a different
settings file. Explicit environment variables still override saved settings for
that launch.

The default TUI theme uses a cyberpunk palette with neon cyan, magenta,
yellow, and green over a dark terminal base. Use the `Theme` selector in
`Settings` or set `AGENT_PBX_TUI_THEME` to choose another built-in theme.
`minimal` uses a plain black/white terminal base while preserving semantic
highlight colors for alerts, status, and activity. `cyberpunk-accessible` uses
a deep-teal surface stack and high-contrast cool status colors so it remains
visibly different from the original navy/purple `cyberpunk` theme.
`cosmec-crisp` uses soft silver and white surfaces, dark text, blue focus
accents, and quiet rounded frame borders. Native terminal and code editor
colors remain independent. Select **Cosmec Crisp** in Settings, run `/theme
cosmec-crisp`, or launch with `AGENT_PBX_TUI_THEME=cosmec-crisp agent-pbx
tui`. `1337` keeps the black and bright-green terminal look. See the custom
theme guide above for user-defined palettes.

## TUI History Thread

Select an agent and open the `Thread` tab to review that agent's historical
reports, follow-up inputs, detail requests, and command results. The thread is
compact by default; selecting a row shows the full report detail or command
payload/result in the thread detail pane.

Use `Hide Agent` or press `d` from the Agents list to remove a stale agent from
the view while keeping its thread history. Use `Purge Agent` or press `D` to
hide the agent and delete its reports, queued commands, command history, and
poll stats. Hidden agents reappear when they register again, or when you enable
`Show Hidden` and use `Unhide`.

`/agents prune` is the safer bulk path for crowded Agent panes. It previews the
candidate list in the detail pane before making changes. `/agents prune apply`
hides the currently previewed class of agents in one batch and records a prune
batch; `/agents prune undo` unhides agents from the latest unapplied batch.
Single-row hide also preserves cursor position by moving to the nearest
remaining row after refresh.

When a report includes `plan_options`, the Latest and Thread tabs show a
plan-choice panel. Agents must set `needs_input=true` and
`plan_options=[...]`; writing choices only in report text creates history, but
the operator still replies with `/plan:N` syntax. In nohup mode, the reply is
queued as a normal `send_input` follow-up. In report mode with tmux direct
enabled, the same reply is sent directly into the local Codex pane without
requiring the agent to poll. Plan options may be strings or objects with `id`,
`label`, and optional `description`. Object options let the TUI include stable
choice metadata in the queued `send_input` payload while preserving the
human-readable `Selected plan option:` message.

Use `Space` on a Thread row to mark it, then export `Item`, `Marked`, or `All`
to Markdown under `artifacts/thread-exports/`. Set
`AGENT_PBX_TUI_EXPORT_DIR=/path/to/exports` to change the destination.

In the follow-up composer, `Enter` sends the input. The message field defaults
to 8 rows. Use `Shift+Enter` to add new lines for longer Markdown or code
snippets when your terminal reports that key distinctly. Use `Ctrl+J` or
`Alt+Enter` as terminal-safe newline fallbacks. Long lines soft-wrap, and the
input expands up to 15 rows with vertical scrolling when needed. The composer
hotkey strip lists editing controls such as `Ctrl+W` for delete previous word.

The thread is also available through the API:

```bash
curl -H "Authorization: Bearer $AGENT_PBX_TOKEN" \
  "http://127.0.0.1:${AGENT_PBX_PORT:-8765}/v1/agents/<agent-id>/thread"
```

Hide an agent from `/v1/agents` while retaining its thread:

```bash
curl -X DELETE -H "Authorization: Bearer $AGENT_PBX_TOKEN" \
  "http://127.0.0.1:${AGENT_PBX_PORT:-8765}/v1/agents/<agent-id>"
```

Add `?delete_thread=true` to purge that agent's thread data while hiding it.

## Agent PBX Session Semantics

When an agent is asked to use Agent PBX for a session, it should keep using PBX
until the operator explicitly asks it to stop or starts a new session. Default
`use Agent PBX` is report mode: the agent reports meaningful turn status with
`pbx_report_turn` and must not poll. `use Agent PBX nohup` is explicit queue
pickup mode: the agent reports, registers `pbx_nohup_explicit=true`, polls
queued commands with `pbx_poll_commands`, and acks handled commands with
`pbx_ack_command(agent_id=...)`. A command can be acknowledged only after it has
been delivered to, and is owned by, that agent.

`Request Detail` queues a `request_detail` command. A new detailed report appears
only after the target agent polls that command and responds with a new
`pbx_report_turn`, so it is intended for nohup-mode agents. For local
tmux-direct workflows, send the request directly to the Codex pane instead.

Agent status is last-reported state plus a derived effective state. If an agent
last reported `working` or `running` and has not checked in for ten minutes, the
API/TUI shows `stale-working` or `stale-running` while preserving the raw last
reported status. Use `Mark Canceled` in the Latest controls when an agent was
cancelled from its CLI session and can no longer report cleanup itself; this
writes a `status="canceled"` report to the thread and clears the working state.
Use `/esc` instead when the goal is to dismiss or back out of an active Codex
prompt, modal, or plan UI. Use `/ctrlc` in tmux direct mode when the Codex UI
expects Ctrl+C, such as returning from a `/side` chat.
