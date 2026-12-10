# WorkerBee Integration

> **Applies to:** Agent PBX 2.3.x
> **Last reviewed:** 2026-11-06

WorkerBee is an optional runtime-truth plane. Agent PBX remains the authority
for Agent/Operator identity, routing, lifecycle, policy, and audit. WorkerBee
adds project discovery, application and infrastructure status, simulation,
deployment evidence, ingress checks, and validation where configured.

## Enable status posture

Set the WorkerBee executable in private host configuration, restart the daemon,
and run doctor. The TUI never receives host credentials; the daemon invokes the
configured executable and returns normalized status.

```bash
agent-pbx doctor
agent-pbx mcp restart
```

The WorkerBee tab shows the selected Agent's project, mode, readiness, URLs,
workloads, latest deployment information, and validation findings. Refreshes
are serialized per Agent and cached briefly to avoid project-lock collisions.

## Backend and path diagnostics

Agent PBX reports:

- the configured WorkerBee executable and backend provenance;
- a versioned backend/switcher status when available;
- endpoint and server-identity agreement;
- the PBX host path, WorkerBee-visible workspace path, discovered repository
  root, and any mount/path translation;
- distinct states for an omitted tool allowlist, unavailable endpoint, and an
  older server.

A project that exists for Agent PBX but appears absent to WorkerBee is a path
visibility mismatch. Do not patch the WorkerBee server merely because a launch
allowlist omitted `workerbee_v1_session_start`. Correct the policy or path
mapping first.

## Durable selector cutover

The daemon holds exclusive ownership of its private WorkerBee selector state.
On first start, it imports an exact valid legacy selection, preserving the
instance and generation. The original selection file remains as migration
evidence. Subsequent selection and recovery use the transactional SQLite state.
The existing application database schema stays at its current version.

A global controller previews the change against the current generation and
the adapter's artifact, effective configuration, route, and transport evidence.
The daemon closes admission and drains catalog queries, tool calls, workspace
and lease changes, and controlled runs before invoking the adapter. Successful
publication advances the generation together with the journal entry. An exact
no-op preserves it. A verified rollback advances it again, so older leases
cannot regain access even if the endpoint and backend return to their prior
values. An explicit session rebind is necessary before continued use.

The legacy adapter can discover a backend and support existing bindings. An
effectful cutover requires a separately qualified host adapter. Its verification
must match the reviewed package or image, route, effective configuration, and
transport. Application-level transport metadata is checked on the connection
to the admitted endpoint. The qualified host adapter must also establish that
the route reliably binds that endpoint to the intended backend instance.

After an interruption, the controller either reopens the unchanged source
after exact readback, resumes a read-only verification, or finalizes a verified
publication without advancing it twice. Ambiguous adapter effects or orphaned
operations keep admission closed for reconciliation. Local status remains
readable. Preserve the journal and the active backend evidence for review.
Deleting selector state or restoring the legacy selection file could reuse an
old generation and would invalidate the lease isolation guarantee.

### Opt in to the managed edge

A daemon operator can supply one local JSON manifest with
`--workerbee-managed-edge-config /absolute/path/to/edge.json` on
`agent-pbx mcp serve`, `agent-pbx mcp start`, or `agent-pbx mcp restart`.
The managed parent passes only the path to its child. The manifest and TLS
private keys must belong to the daemon user with owner-only access. Use
absolute canonical file references. The loader rejects symlinks, duplicate
JSON keys, extra fields, invalid pins, and credential-store or inline secret
options. It validates each pinned digest against the supplied public server
certificate; live verification also checks the certificate and upstream on
the authenticated connection. If the option is absent, the daemon uses the
legacy adapter and holds an existing managed selection for recovery.

The stock daemon accepts `AGENT_PBX_WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED`
alongside the managed edge. Registering a WorkerBee development-resource
provider also requires a private adapter. Deployments that supply such an
adapter use a separate daemon configuration and state root for managed-edge
trials.

The manifest schema is `agent-pbx.workerbee-managed-edge-config/v1`. Its
top-level fields are `schema_version`, `oss`, `platform_debug`, optional
`initial_backend` (default `oss`), optional `manage_default` (default `true`),
and optional `projects`. Set `manage_default` to `false` to enroll projects
while keeping the existing daemon default. See the
[project route guide](WorkerBee-Project-Routes.md) for enrollment, switching,
and native tool access. Each backend supplies the following fields.

- `endpoint` as an explicit loopback IP HTTPS URL with a port and `/mcp` path.
- `server_sha256` as a lowercase SHA-256 certificate pin, with absolute
  `server_cert_file`, `ca_file`, `cert_file`, and `key_file` references. The
  two server identities and client certificate/key pairs must be distinct.
- `identity` with `backend`, `generation`, `posture`, and the lowercase
  SHA-256 fields `handle_sha256`, `artifact_sha256`, `effective_config_sha256`,
  `route_sha256`, and `runtime_sha256`. The edge derives those values from the
  observed upstream. The configured generation describes the prepared peer.
  Each admission also verifies the exact generation required by the daemon.

Managed leases retain their requested profile and expose only the reviewed
read tools the verified peer advertises at issuance and at use.
`workerbee_v1_capabilities` takes an empty argument object.
`workerbee_v1_project_status` accepts the lease's exact project, which the
gateway supplies when omitted. Capability output identifies the narrowed
surface and reports whether it covers the full requested profile. A tool that
appears after issuance requires a new lease. Managed Session Start and Exec
require the exact scoped OSS lease and owner witnesses. Interactive mutation,
logs, direct-bind, and controlled-run dispatch remain gated in managed mode.
Managed workspace stage and reviewed rollback use their separate typed effects.

For a reviewed scoped OSS effects owner, `oss.scoped_oss_effects` enables
admission of the owner's tested effects. To allow up to 60 seconds for
Session Start, set `oss.oss_session_start_completion_ms` to `60000` and
construct the pinned OSS responder with
`ManagedEdge(..., oss_session_start_completion_ms=60000)`. Omitting the
setting uses the 2,500 ms limit. The client and responder require matching
limits for Session Start. The one-use proof still allows 15 seconds from
issuance for dispatch. Once dispatched, the same absolute completion cutoff
bounds the native call and its positive retirement evidence. The owner must
still allow for retirement and teardown within its own deadlines. Exec has
its own 60-second completion limit.

Qualification for this configuration and read surface uses disposable mTLS
endpoints and a contained upstream executor. Host endpoint, production
effect, and actual OSS and Platform Debug release qualification remain held.

### Adopt a committed legacy Platform Debug selection

Opting in to the managed edge on a database with a committed legacy
selection holds admission. The RC4 maintenance transaction covers exactly
legacy Platform Debug generation 1 and the same physical Debug owner on the
reviewed managed transport at generation 2.

The entry point is in-process controller code through
`WorkerBeeSwitchService.durable.adoption`. It requires the existing selector
owner lock, a `ManagedAdoptionApproval` naming the controller and a unique
24-character lowercase hex transaction ID, the full committed source row, an
unexpired review window, and measured legacy and exact OSS/Debug peer pins.
It adds no HTTP, MCP, CLI, or manifest command. The controller supplies a
trusted `legacy_owner` context manager that independently measures the
actual legacy route and physical Debug owner. Its fence must prevent route
or owner replacement through publication while allowing authenticated peer
readback. The measurements include the committed route fingerprint, physical
process/start identity in the owner handle, artifact, effective config,
runtime, and posture. The route itself can differ between transports. When
the legacy adapter has a configured Debug posture, the observed posture
must also match it during legacy preparation and cancellation.

1. With the legacy selector owner running, the local controller calls
   `prepare(approval, controller=..., legacy_owner=...)`. The existing
   journal and gate record the exact g1 source and approval in the same
   transaction that closes new admission. In-flight work drains before the
   operation can become prepared. Uncertain work remains held.
2. The owner hands off to managed startup on the same state database. The
   owner calls `publish` with the exact prepared, still-valid approval and
   the independent owner fence. Fresh authenticated reads verify both
   reviewed peers. One compare-and-swap records managed g2 while admission
   stays closed. A separate fresh managed Debug readback verifies the
   published selection before admission reopens. The existing gateway
   generation and fingerprint checks deny g1 leases before dispatch.
   Existing bindings and receipts remain available for normal rebind.
3. A pre-publication restart stays closed. To finish an interrupted drain,
   the same controller resumes exact `prepare` in legacy mode. Before
   publication it can also explicitly call
   `cancel(transaction_id, controller=..., legacy_owner=...)` in legacy mode
   after exact source readback and a clean drain, including after approval
   expiry. A post-publication managed restart only re-verifies and finalizes
   the exact g2 receipt. It never repeats publication. Missing or drifted
   evidence leaves admission closed. Ordinary switch rollback cannot use an
   adoption receipt.

The isolated checkpoint supplies the owner fence and observations through
synthetic fixtures. Real workstation provisioning still needs a reviewed
controller binding to a trusted live owner observer and fence, including
proof of Debug LAN custody and qualified OSS and Debug peers. The legacy
selection schema does not store historical posture. The owner measurement
and the legacy adapter policy provide the posture checks during maintenance.
There is no supported production invocation until that owner integration
is qualified.

### Read selector evidence

The WorkerBee view separates the committed backend, instance and generation
from the last admitted probe. On a mismatch or a recovery hold, the daemon and
Doctor present local selector evidence. Readback does not initialize selection,
prepare a workspace, reconcile Agent binding metadata or issue a lease.
An authorized workspace launch can bootstrap an unselected, ready backend
through its existing daemon admission path.

Configured targets are distinct from probed identities and qualified cutover
previews. Scoped controllers can read their Agent's gateway and controlled-run
generation evidence. Global controllers can review candidate details and their
own switch transaction. A legacy binding with incomplete identity needs a
reviewed rebind even if its generation number matches.

After a client restart the journal can present the reviewed transaction and
target. The original preview token is issued only in the preview response.
Create a fresh preview if that token is unavailable. Rollback review uses the
current publication's controller-owned transaction and exact selected
generation. A held selector remains readable while its actions stay closed.

### Provider-free qualification

The selector integration test drives all six ordered transitions among OSS,
platform-debug, and a synthetic user appliance through the Agent PBX daemon's
controller API and mounted MCP gateway. It uses distinct in-process route and
transport identities, disposable SQLite state, and synthetic workspace
materializers. OSS uses a temporary checkout directly. The platform-debug
fixture returns a snapshot receipt through the normal materializer parser. The
managed-clone and console receipts exercise a synthetic appliance contract.
The harness denies network access and never starts a backend image.

Preview and apply accept the host-qualified `user_appliance` extension only
through global controller authorization, an exact preview, explicit privileged
confirmation, and the durable adapter's qualification and verification.
The published target enum remains OSS and platform-debug. The shipped legacy
adapter cannot perform effectful durable cutover. The standard user appliance,
its real managed volumes, and its console require separate qualification.

Qualification includes rollback generation changes, obsolete lease rejection,
scope filtering, route or transport drift, competing controllers, admitted
gateway and controlled-run work draining, and interrupted recovery. Application
tests prove local readback while the gate is closed and reopening after exact
verification. Production backend, appliance image, external route, and provider
compatibility require separate evidence.

## Choose a workflow posture

Agent PBX 2.3.0 keeps four runtime-authority axes independent:

1. **Backend** selects OSS, platform-debug, or a future managed user appliance.
2. **Source mode** selects `native-direct`, `snapshot-import`,
   `trusted-direct-bind`, or `managed-clone` without changing the backend or
   tool authority.
3. **Access profile** selects `observe-local`, `review-readonly`,
   `local-deploy`, or `trusted-workbench`. A local display label preserves the durable
   profile ID `trusted-workbench`.
4. **Execution lane** selects the ordinary generation-bound gateway or the
   separately authorized immutable controlled-run lane.

Workspace mobility and snapshot-content policy remain independent constraints
inside the selected source mode. Selecting any axis never silently changes
another one. The committed public policy is `snapshot-import` source,
`local-deploy` access, and the ordinary gateway lane. Backend selection is
still explicit. Review forks always resolve to `review-readonly`, and
`trusted-direct-bind` remains an explicit platform-debug administrator action,
never a default.

Host admission for that mode is disabled unless all of the following typed
daemon settings are present together:

- `AGENT_PBX_WORKERBEE_WORKSPACE_HELPER_BIN`;
- `AGENT_PBX_WORKERBEE_TRUSTED_DIRECT_RECEIPT_ROOT`;
- `AGENT_PBX_WORKERBEE_TRUSTED_DIRECT_APPROVED_ROOTS_JSON`;
- `AGENT_PBX_WORKERBEE_TRUSTED_DIRECT_RUNTIME_PREFIX`; and
- `AGENT_PBX_WORKERBEE_TRUSTED_DIRECT_ADMINISTRATOR_CEILING=true`.

The default ceiling is false and the approved-root set is empty. Doctor and
access-policy readback expose only configured/enabled booleans and the approved
root count, never host paths or receipt content. A partially configured posture
remains disabled and reports remediation. Changing these daemon settings takes
effect only after a separately reviewed daemon restart; it does not alter the
selected backend, source policy, access profile, or execution lane by itself.

Old durable state is migrated additively rather than reinterpreted as a new
public choice. An omitted pre-RC2 source mode keeps its legacy backend-equivalent
behavior: OSS `direct_host` becomes `native-direct`, platform-debug
`content_addressed_import` becomes `snapshot-import`, and a managed-appliance
volume becomes `managed-clone`. Fresh policy readback continues to report the
public `snapshot-import` preference until an explicit source-mode choice is
stored.

The setup assistant offers backend-neutral presets:

| Preset | Intended use | Workspace | Appliance content |
|---|---|---|---|
| `standard-oss` | New local user or direct-host OSS | Pinned, approval | Tracked |
| `personal-appliance` | Single-user appliance | Pinned, approval | Tracked |
| `trusted-platform-workbench` | Trusted engineering workstation | Scoped roots, automatic | Safe working tree |
| `high-assurance-platform` | Controlled or multiuser environment | Pinned, approval | Tracked; approved paths are the ceiling |

```bash
agent-pbx setup plan \
  --project-root "$HOME/git" \
  --workerbee-preset trusted-platform-workbench
agent-pbx setup apply \
  --project-root "$HOME/git" \
  --workerbee-preset trusted-platform-workbench
```

The preview must be reviewed before apply. A preset never switches the active
backend and never grants `local-deploy`. Use `Access` for explicit per-entity
authority and restart/resume that Codex session at a safe turn boundary after a
change. Administrators can make Access, Workspace, or Content read-only or hide
them while the daemon continues to enforce the configured ceilings.

## Runtime domains and session binding

The selected backend, source mode, access profile, and execution lane are
stored and read back separately. A workspace receipt then binds the exact
source revision, backend generation, and path visible to that backend. A
WorkerBee receipt supplies backend, source, mount, and helper evidence; it does
not select or assert an Agent PBX access profile.

Only one backend endpoint is selected at a time. Dormant state may remain in
each backend's private domain, but Agent PBX does not run a second backend as a
fallback or merge its project registry into the active backend.

| Backend | Legacy-equivalent source | Fresh supported sources | Availability |
|---|---|---|---|
| `oss` | `native-direct` | `native-direct` | Qualified |
| `platform_debug` | `snapshot-import` | `snapshot-import`; explicit `trusted-direct-bind` after helper qualification | Snapshot qualified; direct bind activation held |
| `user_appliance` | `managed-clone` | `managed-clone` | Reserved and unavailable until its image is qualified |

At launch or resume, Agent PBX prepares a workspace receipt, issues a private
gateway lease, and configures the Codex process to use that lease endpoint. The
lease records backend instance, generation, fingerprint, project, profile, and
workspace binding. The raw bearer token exists only in the child process
environment. Entity metadata stores nonsecret IDs and provenance.

A completed backend switch advances the generation. Calls from an older lease
then fail with `WORKERBEE_BACKEND_REBIND_REQUIRED`; Agent PBX does not silently
retarget the session. Restart or resume the affected Agent or Operator through
the TUI at a safe turn boundary to create a fresh workspace and lease.

For a stopped session with an unavailable provider, Agent PBX 2.8 adds
`/resume without workerbee` on the dedicated runtime. Once the approved peer
is ready, use `/workerbee rebind` at a safe turn boundary and verify the fresh
scope and generation. See [Workstation Services and Recovery](Workstation-Boot-and-Recovery.md).

For platform-debug, configure the materializer in private host configuration.
Use paths and an appliance name supplied by your own Debug installation.

```bash
export AGENT_PBX_WORKERBEE_WORKSPACE_HELPER_BIN="$(command -v agent-pbx-workerbee-workspace)"
export AGENT_PBX_WORKERBEE_DEBUG_STAGE_PYTHON="/path/to/debug-stager/.venv/bin/python"
export AGENT_PBX_WORKERBEE_DEBUG_STAGE_SCRIPT="/path/to/debug-stager/stage_workspace.py"
export AGENT_PBX_WORKERBEE_DEBUG_CONTAINER="workerbee-mcp-debug"
export AGENT_PBX_WORKERBEE_DEBUG_IMPORT_ROOT="/workspace/imports"
```

Initialized Git submodules are flattened into the content-addressed snapshot
without copying `.git` metadata. Tracked submodule files are automatic. Dirty
or untracked submodule files require a private, host-owned allowlist bound to
the Agent ID and exact source checkout:

```bash
export AGENT_PBX_WORKERBEE_WORKSPACE_INCLUDES_JSON='{"agent-id":{"source_root":"/absolute/project","include_paths":["docs/generated"]}}'
```

Keep entries narrow. The controller rejects traversal, `.git`, malformed
selection, source-root drift, and more than 64 configured paths before it asks
WorkerBee to stage or replace a Codex process.

The staging helper records the source commit, dirty state, status digest,
content digest, backend generation, and appliance path. Reusing a binding is
allowed only when the appliance marker exactly matches that evidence. The
helper refuses the user-appliance backend until its separate image and volume
contract pass qualification.

### Refresh source without restarting Codex

A `local-deploy` session may update its source checkout after launch. Before a
build, manifest preparation, deployment, restart, or ingress mutation, repeat
`workerbee_v1_session_start`. Agent PBX compares the current checkout and its
host-approved includes with the lease's content-addressed binding. When content
changed, it stages and verifies a new platform-debug snapshot, then atomically
updates that same lease before forwarding `session_start` to WorkerBee.

The refresh preserves the Codex process and thread, gateway URL, bearer token,
backend selection, generation, project, and access profile. The prior binding
is retained for recovery. An unchanged checkout is a no-op. If staging or PBX
metadata reconciliation fails, the prior lease binding remains authoritative.

Other mutating tools never refresh implicitly. If the checkout changed since
the last binding, they return `WORKERBEE_WORKSPACE_REFRESH_REQUIRED` and direct
the caller to repeat `workerbee_v1_session_start`. This prevents a deployment
from silently using an older appliance snapshot. Observe and review profiles
remain fixed to their existing read-only snapshot, and OSS `direct_host`
sessions continue to use the exact host checkout without snapshot staging.

Source refresh does not authorize backend, generation, or access-profile
changes. Source-root and WorkerBee project changes are governed separately by
the daemon-owned workspace-mobility policy below.

## Appliance content policy

Appliance-backed sessions need a bounded rule for content that Git does not
carry in the tracked tree. `Content` in the WorkerBee tab and
`/workerbee content` expose that rule without exposing host secrets or changing
the selected backend.

| Policy | Snapshot behavior |
|---|---|
| `tracked` | Stage tracked repository and initialized submodule content only. |
| `approved-paths` | Also stage explicit host-approved relative paths. |
| `safe-working-tree` | Discover untracked and ignored files, exclude secret-sensitive names, links, special files, virtual environments, dependency caches, and oversized content, then stage the bounded remainder. |

`safe-working-tree` is intended for a trusted single-user engineering
workstation where generated site output, manifests, or other build inputs are
part of routine work. It remains bounded by file-count, total-byte, per-file,
source-root, and policy ceilings. High-assurance and multiuser installations
should retain `tracked` or explicit `approved-paths`.

The daemon owns the policy. Remote TUIs do not read local environment include
lists, and Agent-provided paths cannot expand the daemon-approved selection.
The legacy `AGENT_PBX_WORKERBEE_WORKSPACE_INCLUDES_JSON` allowlist remains a
compatibility input and is merged under the same limits.

```bash
export AGENT_PBX_WORKERBEE_SNAPSHOT_CONTROL_MODE="read_only" # editable|read_only|hidden
export AGENT_PBX_WORKERBEE_SNAPSHOT_POLICY_CEILING="approved-paths"
export AGENT_PBX_WORKERBEE_SNAPSHOT_ROOT_CEILING_JSON='["/srv/engineering"]'
export AGENT_PBX_WORKERBEE_SNAPSHOT_MAX_BYTES="$((256 * 1024 * 1024))"
export AGENT_PBX_WORKERBEE_SNAPSHOT_MAX_FILES="20000"
export AGENT_PBX_WORKERBEE_SNAPSHOT_MAX_FILE_BYTES="$((64 * 1024 * 1024))"
```

The `user_appliance` backend remains unavailable until its managed-volume
contract is qualified. A configured platform-debug helper cannot accidentally
turn that deferred backend into a generic staging attempt.

## Workspace mobility and workbench policy

Agent PBX separates tool authority from workspace placement. Moving an Agent
or Operator to another approved checkout does not grant new WorkerBee tools.
The public default is `pinned` plus `approval`; it preserves the historical
single-checkout behavior until a controller deliberately changes policy.

| Policy | Meaning |
|---|---|
| `pinned` | The current canonical Git root; subdirectories are permitted. |
| `same-repository` | Any worktree whose Git common directory matches the current checkout. |
| `scoped-workbench` | Any canonical Git checkout beneath one of the daemon-owned allowed roots. |

Each policy has an independent request mode: `approval`, `automatic`, or
`disabled`. Under approval, the first `workerbee_v1_session_start(cwd=...)`
records a pending request and returns an actionable transition ID. A controller
can review and apply it from `Workspace` in the WorkerBee tab, after which the
Agent retries normally. Under automatic, an allowed request stages and binds
in the same tool call. Disabled mode refuses target changes.

Agent-supplied host paths never become appliance paths directly. The gateway
resolves the requested directory, discovers its canonical Git root and Git
common directory, calculates a root-relative `working_subpath`, applies owner,
symlink, policy, and administrator-ceiling checks, then sends only the selected
binding's runtime path to WorkerBee. A supplied project value is treated as a
scenario label and converted to a deterministic project namespace.

Every move records prior/new bindings, source/subpath, project namespace,
policy, request mode, actor, status, and timestamps. The previous receipt is
retained. Revert is allowed only when that transition still owns the active
binding and the old root remains permitted by current administrator policy.
Agent PBX never prunes these records as a side effect of binding.

The WorkerBee tab and `/workerbee workspace` or `/workerbee policy` expose
policy, preview, bind, pending approval, and revert controls. Environment
posture remains authoritative:

```bash
export AGENT_PBX_WORKERBEE_WORKSPACE_CONTROL_MODE="editable"
export AGENT_PBX_WORKERBEE_WORKSPACE_POLICY_CEILING="scoped-workbench"
export AGENT_PBX_WORKERBEE_WORKSPACE_ROOT_CEILING_JSON='["/srv/engineering"]'
export AGENT_PBX_WORKERBEE_WORKSPACE_REQUEST_MODE="approval"
```

`CONTROL_MODE` may be `editable`, `read_only`, or `hidden`. A root ceiling is
a JSON list of existing directories. `REQUEST_MODE`, when set, overrides every
stored global and per-entity value. The daemon enforces these settings even if
a client hides or modifies its own TUI state.

## Tool policy

### RC2 catalog contract

Capability families expand through a fixed Agent PBX registry. The selected
profile's required tools must all be advertised by the selected backend. A
backend may add only reviewed backend-optional tools to the callable surface.
Every other advertised name is quarantined: it is absent from `allowed_tools`
and the effective surface, direct invocation is denied, catalog readback is
non-nominal (`catalog_fully_reviewed=false`), and doctor reports remediation.
Unknown extensions do not make a complete required profile callable beyond its
reviewed surface, but they also do not make a platform-debug appliance unusable
when the required profile remains complete.

`tests/fixtures/workerbee_tool_catalogs_rc2.json` is the reviewed Agent PBX RC2
contract fixture. It records the required OSS catalog and the reviewed
platform-debug optional registry. OSS and private WorkerBee implementations
must advertise every fixed required name used by the selected profile; any
backend-only addition intended to become callable must match the reviewed
optional registry. Live OSS/private catalog comparison is a separate
post-review integration gate. It is not performed by source-only tests and does
not authorize Agent PBX to inspect or mutate either WorkerBee repository.

The trusted-direct adapter has a separate byte-exact source fixture at
`tests/fixtures/workerbee_trusted_direct_bind_adapter_v2.json`. Agent PBX
validates its 2,768-byte SHA-256 contract, exact verify/release field sets,
canonical WorkerBee receipt identity, source/runtime/mount/private-group and
helper evidence, protected-mask count/digest, expiry, and zero-residue cleanup.
Only `verify-direct-bind` receives `--expires-at`; neither operation accepts an
arbitrary command or `--json` extension. Live private-helper comparison is an
activation gate and does not broaden the public source-mode default.

The access-policy API exposes the selected backend, required tools, reviewed
optional tools, and the quarantine policy. `agent-pbx doctor` probes the
selected runtime catalog and reports requested, effective, missing, and
quarantined tools. A missing required tool remains incompatible and includes
remediation; quarantined additions remain unavailable even when the required
surface is otherwise compatible.

Direct Agents, root Operators, edit forks, and review forks can receive
`workerbee_v1_capabilities` and `workerbee_v1_session_start` when available.
Review forks retain read-only restrictions and do not receive mutation tools.
WorkerBee planner guidance should be used for runtime, manifest, ingress,
database, queue, security, deployment, and validation work.

Without a configured backend selector, direct callers preserve the user's
global WorkerBee configuration. With a selected runtime, Agent PBX injects the
generation-bound gateway configuration. For bounded local deployment work,
Agent PBX can assign the caller metadata profile
`workerbee_mcp_profile=local-deploy`. That explicit profile approves
project discovery, image builds, manifest preparation and validation, local
manifest deployment, ingress route operations and probes, status/log access,
and project security review. It excludes remote k1s deployment, CA
regeneration, generic execution, and unrelated destructive operations.

The profile is part of the durable caller record. Restarting or resuming that
caller through the TUI re-emits the same narrow WorkerBee policy together with
the caller's Agent PBX report policy, identity, token environment, Codex thread,
cwd, and model profile. Unknown profile names fail closed. Removing the
metadata value returns future restarts to the normal global-config behavior.

Controllers can inspect or change this durable profile through `Access` in the
WorkerBee tab or `/workerbee access`. `Inspect` stores `observe-local`; `Build +
Deploy` stores `local-deploy`. The daemon can constrain or hide the control:

```bash
export AGENT_PBX_WORKERBEE_ACCESS_CONTROL_MODE="read_only" # editable|read_only|hidden
export AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING="observe-local" # or local-deploy
```

### Owner admission for caller OSS tools

On an authenticated loopback deployment, set
`AGENT_PBX_WORKERBEE_CALLER_ADMISSIONS_FILE` in the daemon environment to the
absolute path of a mode `0600` owner-only JSON file. The option is disabled
when the path is unset. An entry qualifies a registered `local-deploy` caller
for the verified native OSS catalogue, including Exec where advertised. The
daemon must have a `trusted-workbench` access ceiling. The caller must use a
project-scoped OSS route with full native tools and a native-direct binding
under the unconstrained scoped-workbench workspace policy.

```json
{
  "version": 1,
  "callers": {
    "caller-id": {
      "project_id": "00000000-0000-4000-8000-000000000001",
      "project": "registered-project-name",
      "work_root": "/absolute/canonical/project/worktree",
      "workspace_policy_digest": "effective digest from the caller workspace policy"
    }
  }
}
```

Use the caller's exact project route ID and workspace policy digest from the
owner readback. Resume the caller at an idle boundary to issue the lease.
Existing gateway and backend restrictions still apply, including separate
administrator controls for higher-risk OSS tools. Removing or changing the
entry revokes an elevated lease on its next use. Update the owner file
atomically and use a fresh lease after a change.

Root Operators have a separate, Operator-only launch default. Its committed
value is `local-deploy`; a private host overlay may opt newly created root
Operators into Trusted Workbench only when the independent WorkerBee ceiling
and workspace policy permit it:

```bash
export AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING="trusted-workbench"
export AGENT_PBX_OPERATOR_WORKERBEE_DEFAULT_PROFILE="trusted-workbench"
```

The daemon-resolved access posture is authoritative. A TUI reads that posture
and the effective workspace-policy root-set digest before it writes a durable
launch intent; a different TUI environment cannot elevate the selection.
The posture reports requested default, effective default, and whether a
narrower ceiling constrained it. Thus the implicit public `local-deploy`
request becomes effective `observe-local` under an observe-only ceiling;
an explicitly configured default above its ceiling is a configuration error.
Precedence is: an explicit durable entity profile, then the daemon Operator
default for a new root Operator. A new edit fork inherits its root Operator's
effective profile. Caller Agents remain `local-deploy`, and review forks are
always `review-readonly`. Trusted Workbench fails closed when the daemon
ceiling, backend, generation, allowed-root-set digest, or binding evidence is
missing, stale, constrained, or incompatible.

This WorkerBee authority is independent from Codex filesystem authority and
from Git staging, broker, approval, and commit receipts. Reusing the effective
workspace-policy digest identifies only the WorkerBee project/root set; it
does not grant Git authority.

Changing the host default does not rewrite existing live records. Migrating an
existing root/edit Operator requires a separate reviewed activation that
updates only an exact ready, non-review mapping. Mappings in `stale`,
`server_lost`, `missing`, `ambiguous`, or `transitioning` state are excluded.
Rollback removes the private default (returning new Operators to
`local-deploy`); existing explicit durable profiles remain unchanged until a
separate reviewed metadata update.

The new profile takes effect only after an Agent PBX restart/resume of that
entity. Agent PBX does not rewrite a running Codex process or mint broader tools
inside the current lease.

With a selected runtime, ordinary Agents and root/edit Operators receive
`observe-local`, review forks receive `review-readonly`, and only entities with
the durable `workerbee_mcp_profile=local-deploy` policy receive the bounded
deployment profile. Pre-registration launch candidates may obtain observe or
review access; they cannot obtain deployment authority. The gateway excludes
remote k1s deployment, CA regeneration, generic execution, and tools outside
the selected profile.

Backend switching remains a separate live operation. Inspecting provenance and
path visibility is safe. To enable the guarded switch controls, configure both
versioned helpers in private host configuration:

```bash
export AGENT_PBX_WORKERBEE_SWITCHER_STATUS_BIN="$HOME/.local/bin/wb-mcp-status"
export AGENT_PBX_WORKERBEE_SWITCHER_BIN="$HOME/.local/bin/wb-mcp-switch"
agent-pbx mcp restart
```

Use `/workerbee switch oss` or `/workerbee switch debug` to open a preview. The
preview runs the switch helper's real `--dry-run`, binds the target and active
backend fingerprint to a private expiring transaction, and shows the exact
confirmation requirement. Platform-debug requires an additional privileged
confirmation. Agent PBX verifies backend provenance and MCP capabilities after
apply and attempts to restore the prior backend when verification fails.

`/workerbee switch rollback` reviews and rolls back the last verified
transaction. A switch is rejected while any gateway mutation is active. It
does not rewrite a running Codex process, but the generation change invalidates
its old lease so the process cannot accidentally mutate the newly selected
backend. Operators should restart or resume affected sessions through Agent PBX
after reviewing active work.

Run `agent-pbx doctor` after configuration or a switch. The
`workerbee-runtime-binding` check reports the selected backend generation,
instance, workspace strategy, and platform-debug materializer prerequisites.

The status helper and switch helper are separate contracts. Do not substitute
a command named `precheck` unless its implementation is proven observational;
the Agent PBX preview path intentionally calls only the switcher's true
non-mutating `--dry-run` mode.

## PBX-controlled validation runs

A trusted root Operator may need one isolated runtime comparison that is wider
than its interactive Codex sandbox but much narrower than a host shell. Agent
PBX represents this as a durable `workerbee_controlled_run`; it does not add
generic execution to `local-deploy`.

The selected WorkerBee appliance must advertise all five narrow methods:

```text
workerbee_v1_controlled_run_preflight
workerbee_v1_controlled_run_start
workerbee_v1_controlled_run_status
workerbee_v1_controlled_run_cancel
workerbee_v1_controlled_run_receipt
```

The request binds the root Operator, owned edit fork, running campaign,
workspace-set digest, WorkerBee backend instance, fingerprint, and generation, workspace
binding, profile digest, immutable baseline/candidate commits, fixed recipe,
and pinned tool-manifest digest. A review fork cannot request or approve a run.
The appliance, rather than Agent PBX or Codex, owns the disposable standard
workspace and runtime isolation.

Committed defaults use `guided` mode. F8 opens a specialized exact-ID review,
where the user can approve one run, issue a bounded campaign/profile lease, or
reject it. `/workerbee run` opens the same review, `/workerbee run status`
shows recent transitions, `/workerbee run cancel` opens active runs for safe
cancellation, and `/workerbee run leases` reviews or revokes bounded campaign
trust. Administrators may set the control to `read_only` or `hidden` without
changing persisted run and receipt records.

Profiles are private TOML files under
`~/.config/agent-pbx/controlled-runs.d` by default. They must be regular files
that are not writable by group or other users. The initial profile contract
requires immutable committed-tree exports, disposable scratch, loopback TCP
and pathname Unix sockets, denied DNS/non-loopback egress, no ambient
credentials or host control sockets, pinned tools, explicit resource bounds,
and mandatory cleanup. Agent PBX records success only after the appliance
returns a cleanup-complete receipt with no residue.

If the adapter loses contact after the run may have started, state becomes
`recovery_required`; a replacement daemon may observe the existing appliance
run and complete collection/cleanup, but it never starts the recipe again.
Host fallback remains disabled unless both host policy and the exact private
profile explicitly allow a separately approved fallback.

An approved or executing controlled run reserves its exact WorkerBee backend
identity. Backend switch preview, apply, and rollback are blocked until the run
reaches a terminal state; this closes the approval-to-executor race without
preventing an unapproved pending request from being rejected or canceled.
