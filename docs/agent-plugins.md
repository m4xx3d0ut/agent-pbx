# Daemon-scheduled agent plugins

Agent PBX stores scheduled plugin instances separately from Caller Agents and Operators. An instance has a reviewed artifact, project, configuration, approved providers and optional UTC schedule. Scheduled plugin registration confers no terminal mapping, credential or Operator identity. In 2.9 development, a local controller can separately enroll a managed Caller seat for a plugin.

The feature opt-in is `AGENT_PBX_AGENT_PLUGINS_ENABLED=1` on the daemon and local TUI. Startup remains passive by default. The daemon owner takes a lock beside the private database before recovery or scheduling. A TUI exit has no effect on the scheduler. The CLI and TUI use the same loopback, authenticated owner endpoints. Scoped and observer credentials cannot use these prototype routes.

## Administrator workflow

1. Stage a prebuilt pure Python wheel from a reviewed origin with `agent-pbx plugins install --source <wheel> --origin <stable-origin> --executor-sha256 <digest> --dependency-sha256 <digest>`. Inspect the disabled revision with `agent-pbx plugins inspect`.
2. Review the exact artifact and requested providers. Activate with `agent-pbx plugins activate <plugin-id> --digest <artifact> --expected <prior-artifact> --review-capability <provider>`. Initial activation omits `--expected`. The exact CAS prevents stale approvals. Rollback uses the same reviewed operation targeting a retained digest.
3. Create the instance with `agent-pbx plugin-agents create --plugin <plugin-id> --id plugin-<name> --project <exact-project> --config <json>`. Grant the active digest and providers explicitly with `plugin-agents grant`. Updating configuration or revision pauses future admissions. An upgrade invalidates old grants. In-flight jobs retain their snapshots.
4. Preview or install a schedule with `plugin-agents schedule plugin-<name> --cron '*/5 * * * *' --timezone UTC [--preview]`. Resume only when the exact revision and runner are qualified. Use `run-now --request-id <unique-key>` for a replay-stable manual request.
5. Open `/plugins` from the command palette to view the independent roster, package metadata, schedule and run history. The banner and F8 open the exact alert run. Text severity is always present, with a validated colored bar next to theme-default text. Core safety actions retain F8 precedence. Opening marks the alert seen. Acknowledgment is a separate action against the exact alert occurrence.
6. Inspect the runner and schedule with `agent-pbx plugins doctor`. Pause an instance before maintenance. The local plugin state root is named after the daemon database, with suffix `.agent-plugins`. Preserve the database and its state root together before upgrading. Restore the reviewed backup to roll back the daemon schema.

## Authority and qualification

Source staging accepts an owner-reviewed digest and a canonical configured source root. Local source captures the reviewed files. The Git adapter pins a full commit and reads verified regular blobs without checking out or executing repository hooks. HTTPS requires an independently approved fetch supervisor. Build and execution need separately qualified containment proving a private home, no runtime networking, bounded writable scratch, memory and process limits, and owned teardown. Python environments provide dependency separation. They never grant host isolation. The daemon ships no uncontained subprocess fallback.

The private implementation exposes supervisors through explicit application construction. The stock launcher leaves build/fetch/execution unavailable until a qualified host supervisor is supplied. The admitted fork's bubblewrap probe refused creation of a route netlink socket with EPERM. Inert supervisor tests prove the orchestration contract and status reporting. A physical operator must still qualify the implementation boundary before enabling a real worker.

A project input is read from the owner-private `inputs/<SHA-256 of project ID>/` under the plugin state root. The daemon requires a current matching project identifier and timestamp. `catalog-summary.json` supplies only a filtered, already-observed count. `opportunity-inbox.json` accepts synthetic or owner-authored batches. Keep these files private. Neither source discovers anything upstream. Generic events record IDs and outcomes without plugin config or result bodies.

## Scheduling and recovery

Cron accepts numeric minute, hour, month day, month and weekday fields with lists, ranges and wildcard or range steps. Weekday zero or seven means Sunday. Restricted month day and weekday combine with OR. Time is always UTC. Five minutes is the default admission grace. The daemon coalesces a missed range to the newest due occurrence and records the prior cursor. It skips expired, disabled and overlapping occurrences. Manual requests do not advance the cron cursor.

A transaction inserts the exact occurrence and advances the cursor. A separate claim admits one run per instance. The daemon persists a supervisor identity before starting any worker. A crash before start admission permits a new claim. A crash after it holds the instance with an interrupted receipt until the exact supervisor's cleanup is proven. Results from obsolete claims are refused. Existing history remains visible and broad automatic history deletion stays held pending a separate retention policy.

## Author contract

The independent skeleton shows a JSON manifest adjacent to a module and a single entry from the `agent_pbx.agent_plugins.v1` distribution entry-point group. Ship your own reviewable repository, normal wheel metadata and unit tests. Run the packaging backend only from reviewed source and hash-pinned build dependencies inside the qualified build boundary. Artifacts are immutable. A changed origin requires separate owner review.

| Document | Schema |
| --- | --- |
| Manifest | [Manifest v1](plugin-contract/manifest-v1.schema.json) |
| Run request | [Request v1](plugin-contract/request-v1.schema.json) |
| Run result | [Result v1](plugin-contract/result-v1.schema.json) |

The daemon additionally enforces finite JSON, bounded depth and size, plain text free of controls, unique keys, a finite configuration schema subset and the exact request/result versions. External schema references and unknown requested capabilities are refused. New contracts need independent review and may not silently fall back.

An optional managed-Agent descriptor declares a versioned command namespace,
workspace kind, requested capabilities and host-rendered command views.
It describes the package for host review. Installing or inspecting a descriptor
confers no execution, messaging, project or filesystem authority.

A package may include a `help` object with a plain-text `summary` and up to
eight `examples`. Each example contains a `prompt` and a `description`.
Review a repository wheel and choose **Help** in `/plugins` to see its guide
before activation. For a newly enrolled managed seat, the TUI shows the guide
after it verifies the first startup. Subsequent resumes preserve the same
introduction receipt. Use `/<namespace> help` from the Agent PBX composer or
palette to reopen it. The examples are reference text for the operator.
Agent PBX displays the commands routed by the current host.


## Conditional continuations in 2.9 development

A loopback owner can arm an exact workflow using
`POST /v1/plugins/continuations`. The plan binds a revision digest, occurrence
and check step, three retained Agent threads, a typed predicate, one DM scope
and deadline. The arm response contains the deterministic message ID. Use that
ID when requesting a Once scope with `pbx_message_scope_request`.

For a scheduled check, the recipient reports the exact occurrence through
`pbx_scheduler_report` with the workflow ID and typed check fields. The
scheduled terminal receipt is written before the condition is evaluated.
An identical report can be replayed to finish the join after restart. A changed
report or a changed schedule revision is refused. An external check marks its
source separately and reports through `pbx_plugin_record_check`.

The reviewed sender calls `pbx_plugin_dispatch_handoff` once the condition and
DM grant are satisfied. The daemon commits its unique send claim before
submitting through Agent PBX. The sender and recipient can read the recorded
outcome with `pbx_plugin_handoff_status`. An uncertain claim can be reconciled
against the same message receipt. The daemon never issues a second send for
that occurrence. Delivery and recipient acknowledgment are separate states.

In the opt-in Kronos integration, `/kronos show` opens the schedule, run history
and plan editor. The local controller reviews schedules and approvals there.
The Kronos banner and F8 show outstanding actions below owner DM and host-scope
reviews in priority. Scheduling and continuations stay opt-in.

## Managed plugin seats in 2.9 development

### Read a named Joplin note across approved scopes

On a local controller with Joplin configured, the owner can set
`AGENT_PBX_PLUGIN_JOPLIN_READ_SCOPES` to a JSON object. Leave it unset to keep
the tool disabled. Each outer key is a managed plugin Agent ID. Each entry
maps a source Agent ID to `project:<exact project>` for a Caller or `operator`
for a root Operator. Set this only in the owner-controlled daemon profile.

```json
{"codex-plugin-coordinator":{"caller-example":"project:example","operator-example":"operator"}}
```

After an ordinary managed restart, a configured Agent can call
`pbx_plugin_read_joplin_note` with `source_agent_id` and the exact note `title`.
The daemon uses the current managed credential and same retained thread.
Discovery can occur during launch. Reads wait for the seat to be active.
Access inherits neither operator handoff attachments nor general controller rights.
Duplicate titles and locked or conflicting notes are refused. Long notes return
bounded pages. Pass the returned `next_offset` and exact `revision` to continue
reading after checking the note identity. Treat note contents as reference data.
Remove a source mapping from the owner profile and restart the daemon to revoke future reads.

Open `/plugins`, select a managed plugin, and use **Review package** and
**Install** to approve its exact revision. Choose **Create seat** to prepare a
private workspace and save a blank Codex thread under the daemon owner's Codex
home. If the reviewed wheel ships a starter persona, setup writes it to
`AGENTS.md` in the new workspace. The seat is enrolled Off. Choose **On** to
launch its managed runtime and see its introduction, if supplied.

Choose **Use existing** when you already have a workspace and a retained Codex
thread. Enter the verified pair under **Enroll existing**. The owner API for
that path is `POST /v1/plugins/seats`. It checks the exact active revision, the
owner-controlled directory and the thread's recorded working directory. A Git
checkout is optional.

The catalog shows the saved workspace and Codex thread for an enrolled seat.
For a compatible upgrade, turn the installed seat **Off**, review and install
the new revision, and turn it **On** again. The host keeps the existing
workspace and thread. A change of namespace or workspace kind requires a
separate migration.

Open `/plugins` to control enrolled seats. **On** resumes the retained thread
through the ordinary managed Codex launcher. In visible-idle tmux mode, select
the running plugin agent and press **F4** to open Latest and take input on its
managed terminal. Use **Return to View** after clearing or submitting a draft.
From the plugin guide, **Show in Codex** prepares the welcome as an editable
draft in the exact managed pane. Review it and press **Enter** when you want a
visible response in the conversation. Opening help alone starts no turn.
**Off** requires an idle composer and released writer. It stops the managed runtime, revokes that seat's
messaging credentials and hides its row. On restores the same thread on its
new pane. Active plugin seats are listed above ordinary Callers. A namespace
can declare a host-rendered status command in the palette. Finish an interrupted
transition with **Verify transition** after inspecting the current runtime.
Purge is a separate selected-Agent action available only once the seat is
confirmed stopped.

### Campaign and workspace approval

After an exact handoff is acknowledged by its intended recipient, an owner can
approve `POST /v1/plugins/campaign-grants` with the workflow, requester thread,
root Operator, target Caller threads, tasks, criteria and expiry. The requesting
thread uses `pbx_plugin_start_campaign`. The tool starts one ordinary Operator
campaign under that exact grant. `pbx_plugin_campaign_status` returns the
campaign reference and assignment evidence. Before acting on a reported
completion, review the assignment receipts. Revocation fences later dispatch
and preserves any campaign and receipts already recorded.

A managed seat starts without a default WorkerBee binding. Use
`pbx_plugin_workspace_request` to request an already configured project.
Under an owner-reviewed `local-deploy` and `native-direct` posture, the
controller approves one project through `POST /v1/plugins/workspace-grants`.
Pin the OSS runtime fingerprint, provider artifact, transport identity, route
revision, expiry and individual tool names. Use `pbx_plugin_workspace_open`
and `pbx_plugin_workspace_call` from the same live seat. The daemon uses the
configured project's checkout and gateway. The Agent receives no provider
credential. Stop the test workload and verify it is idle before revoking
the grant. Revoke via `POST /v1/plugins/workspace-grants/{grant_id}/revoke`.
One seat can hold one pending preparation or active lease at a time.

The controller leaves uncertain startup and effects in their recorded phase.
Before retrying, join the record against the exact runtime or gateway
evidence and reconcile any outstanding work. Keep the plugin database and
sidecar state with the daemon rollback snapshot.
