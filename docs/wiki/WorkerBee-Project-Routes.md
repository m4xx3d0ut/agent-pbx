# Project-scoped WorkerBee routing

> **Applies to:** Agent PBX 2.7.x
> **Last reviewed:** 2026-11-26

An admitted PBX project has an immutable UUID. Display names, registration
slugs, checkout paths and the backend project name remain attributes, so a
rename or a move within the same bound checkout preserves the UUID. The
existing Agent registration project field can be supplied as a display slug or
derived from a path. It cannot by itself identify an authorized project.

The project route binds the UUID, a positive and monotonically increasing route
revision, the exact verified backend selection and the backend project name.
The selection carries backend kind, instance ID, fingerprint and backend
generation. Backend-specific owner and route attestations remain part of the
existing fixed managed adapter. A route revision belongs to a project. Moving
A onto the same Debug instance already used by B preserves B's route revision,
backend generation, binding and lease. Route revisions also make an old lease
stale when A returns to an exact previously used peer.

The daemon's existing default serves legacy callers and explicitly unbound
projects. A registered project with an explicit route must resolve under its
own owner and binding. Missing, closed, stale and mismatched project scopes
refuse before a project tool call. An explicit project lease cannot fall back
to the daemon default. Legacy lease serialization stays compatible.

To enroll projects while retaining the existing default WorkerBee service, set
`"manage_default": false` in the owner-private
`agent-pbx.workerbee-managed-edge-config/v1` manifest. The default retains
its existing gateway and selection. Existing manifests that omit this setting
continue to select managed mode for the default.

## Native project tools

A managed peer can set `"native_project_tools": "profile"` to offer native
MCP tools for an enrolled project through its owner connector. The gateway
intersects the owner's project catalog with the current WorkerBee profile and
the lease's tool ceiling. A scoped OSS peer can opt into
`"native_project_tools": "full"` for an effective Trusted Workbench lease
with the approved native-direct checkout. That lease carries the exact
owner-provided catalog into the Codex launch configuration. Lower profiles
still use the reviewed profile tools. Host-wide trust and cleanup,
remote deployment, publication and other high-risk operations retain their
existing authority paths, as do controlled runs. The default is `"off"`
for both peers.

The connector provides `NativeProjectHandlers` under the same upstream
ownership fence as the managed peer. Its catalog and preparation steps must
independently verify the enrolled checkout, workspace binding and runtime
scope. Preparation resolves and checks each tool's actual path, image,
namespace, workload or other destination before returning an action.
The owner supplies positive retirement evidence for the exact call, including
completion of its runtime work. Uncertain completion holds the affected
project for recovery. Discovery and calls use the pinned peer and a fresh
channel proof. A new catalog entry requires a fresh lease, and a route change
requires a new workspace binding and lease.

Managed Project Status continues to use the independent status producer,
including with native tools enabled. Stock status can alter ingress.
Existing scoped OSS Session Start and Exec remain on their dedicated path
when enabled. Deploying the scoped and default gateways against a shared
runtime still requires the backend owner to enforce project-specific
workload, image and ingress ownership.

## Source and API inventory

| Boundary | Existing primitive | Project integration |
| --- | --- | --- |
| Project authority | `Store` and managed caller registration in `store.py`, repository identity in `managed_runtime.py` | Store an owner-admitted UUID and bind it to the approved membership and checkout. Keep the human label and backend namespace separate. |
| Selection and readback | `workerbee_runtime.py`, `workerbee_cutover.py`, `workerbee_readback.py`, `api_routes/workerbee_cutover.py` | Resolve exactly one scoped owner from the authenticated project before opening admission. Publish the peer and project revision within the same CAS and journal. |
| Workspaces and leases | `workerbee_workspace.py`, `workerbee_gateway.py`, `api_routes/workerbee.py` | Resolve membership and the binding before dispatch. Persist the revision and stable project ID on new scoped leases. Check the existing binding and backend pins in the same gate. |
| Effect and recovery | `workerbee_durable_switch.py`, `workerbee_managed_adoption.py`, `workerbee_edge_composition.py` | Reuse close, drain, CAS, exact review, readback and recovery per project. Keep daemon default maintenance and legacy adoption separate. |
| Operator UI | `ui/controllers/workerbee_selector.py` and Agent status composition | Show selected project's route, observed peer and rebind state. Carry UUID and revision through confirmation so a focus change cannot authorize a different project. |

The controller routes are
`GET /v1/projects/{project_id}/workerbee/route` and
`POST /v1/projects/{project_id}/workerbee/route/{preview,apply}`.
The TUI resolves the focused Agent through
`GET /v2/agents/{agent_id}/workerbee/route`.
Resolve membership before looking up the route and require controller write
scope for each effect. Preview and confirmation bind the project UUID,
expected revision and exact journal receipt. Status returns durable selection,
independent observed posture and recovery or rebind reason. Existing Agent
bind/lease endpoints derive the project from authenticated membership and the
stored binding. An external request cannot supply an endpoint, peer pin,
backend project name or route revision for a new lease. The lease ID and
bearer continue to authorize MCP with the project and binding recovered from
durable storage.

Verify uses the existing channel proof for the named backend instance and
generation. Capabilities and project status retain their reviewed allowlist.
Project status is an independently measured read for the backend project
already in the binding. Treat a missing observation as unavailable. Calling the
stock WorkerBee project_status endpoint can register a project or change
ingress, so the managed read surface uses the fixed read-only producer.
Exec authority is supplied by the selected peer's explicitly enabled,
project-scoped tool contract.

## Checkpoints

1. Prove the internal project gateway scope with the landed gateway, binding
   and cutover primitives and in-process fixed peers. Test concurrent A OSS and
   B Debug reads, A's switch to the same Debug peer as B, stale A rejection
   before peer contact, unchanged B lease bytes and revision-only rejection.
   The fixture composes scoped journals and an in-memory route view. It
   exercises no public project route API or live endpoint.
2. Add the durable project authority and controller wiring. A scoped cutover
   state can reuse the existing single-owner journal and drain under the
   registered project root. Persist its project route revision and exact
   backend selection together with the transport pin. The current global
   `advance()` checks backend generation +1. The scoped CAS must compare
   the stored revision and advance it once while verifying the target peer's
   independently owned generation, including a generation already in use by
   another project. Include admission, lease issuance and A-only rebind.
3. Qualify clean restart, interruptions before and after publication,
   uncertain effects, exact rollback and rebind records. Reopen only after
   qualified independent readback. Keep gate closed on ambiguity and perform
   publication once. Rebind only leases of that scoped project. For legacy
   A/B adoption, explicitly map each project to its approved old bindings and
   default identity before the scoped transition. Keep the default journal and
   the global manual fixture separate.
4. Join project selection, preview, confirmation and recovery UI to the new
   routes. Check focus change, stale revision, alternate operator and displayed
   default compatibility with private fixtures before rollout is considered.

## CP2 implementation

An owner may supply `ServerConfig.workerbee_project_scopes` with the
configured fixed managed peers. Each declaration names a UUID, an exact
canonical checkout, its admitted Agent IDs and an initial backend. This
checkpoint uses the programmatic daemon configuration. The UI and a
deployment configuration loader are separate checkpoints.

Each UUID owns its own SQLite journal and admission lock. The route revision,
complete selection and transport pin publish under one SQLite transaction
using the reviewed journal as the CAS operand. The writer checks preview
expiry again immediately before the atomic publication. The selected peer generation
comes from fresh fixed-peer verification. A route may move from Debug g2 back
to a held OSS g1 while the project revision advances. Other projects continue
using their own gates, even when the destination peer is shared.

The controller can inspect a route, preview an exact target at a revision,
and apply that preview through the project endpoints above. Returning to the
former still-held peer uses a fresh preview/apply. Workspace and lease
endpoints continue using Agent IDs. Admitted membership and the binding are
resolved before admission. A scoped checkout uses `pbx-<project UUID hex>`
as its backend project namespace. Explicitly scoped and legacy lease
endpoints remain separate and each current lease keeps its own scope.
Existing Agent status and access-policy readback use the persisted route.
The ordinary source-mode policy endpoint can prepare a fresh binding after
a project changes peers. Scoped project status stays on the authenticated
managed gateway. Global switch
effects are held when projects share the fixed peers, so the daemon default
is a compatibility route in that mode.

A restart with exact declarations verifies the committed peer before
admission. An interrupted pre-publication attempt can reopen the old
selection after exact readback. An interrupted published attempt keeps
the persisted revision and reopens only after exact committed peer readback.
Uncertain pre-existing admitted work stays fenced. Removing a persisted
scope declaration refuses startup before the daemon can fall back to its
default. Changing the canonical checkout for an existing UUID requires a
separate maintenance decision.

## CP3 operator workflow

Select the Agent for the project in the TUI and choose **Switch** in its
WorkerBee pane. The preview shows the project's UUID, current route revision,
and target peer. Confirm the reviewed preview while that Agent remains
selected. If the focus or route changes, open a fresh preview. Returning to a
former peer also uses a fresh project preview.

After a switch, the Agent status shows the binding needs rebind. Review the
source mode under **Access** for the new backend, then select **Rebind** and
confirm the displayed project, revision, and peer. The normal
managed session restart prepares the workspace and obtains a fresh lease
against that exact route. If the scoped route or peer is unavailable, the
project action stops. Another project's route and lease continue independently.

For an isolated UAT use `python -m pytest tests/test_workerbee_project_tui.py`.
The tests connect the TUI controller to a private ASGI app with fixed OSS and
Debug peers. They exercise A's preview, switch and explicit rebind, B's
unchanged lease, and loss of A's peer. They also render the rebind confirmation
in Textual. The test substitutes the pane restart boundary.


## Opt in from the daemon CLI

Add a `projects` array to the owner-private
[managed edge manifest](WorkerBee-Integration.md#opt-in-to-the-managed-edge).
For example, with both reviewed peers declared in the same file:

```json
"projects": [
  {
    "project_id": "00000000-0000-4000-8000-000000000001",
    "source_root": "/absolute/private/checkout-a",
    "agent_ids": ["agent-a"],
    "initial_backend": "oss"
  },
  {
    "project_id": "00000000-0000-4000-8000-000000000002",
    "source_root": "/absolute/private/checkout-b",
    "agent_ids": ["agent-b"],
    "initial_backend": "platform_debug"
  }
]
```

Use the same private manifest and database when starting or restarting the
daemon. The TUI connects normally and uses the Agent's scoped route.

```sh
agent-pbx mcp start --host 127.0.0.1 --port 18765 \
  --state-root "$lab/state" --db "$lab/state/lab.sqlite" \
  --workerbee-managed-edge-config "$lab/edge.json"
agent-pbx mcp restart --host 127.0.0.1 --port 18765 \
  --state-root "$lab/state" --db "$lab/state/lab.sqlite" \
  --workerbee-managed-edge-config "$lab/edge.json"
```

Set the existing daemon bearer authentication in the private lab environment.
Each project UUID, canonical checkout and admitted Agent ID must be unique
across projects. Checkout roots cannot overlap. Source directories must exist
when the daemon starts. Endpoint and TLS identity pins come from the two peer
entries. Project declarations cannot supply their own endpoint.

A project's initial backend seeds a new scope. Restart uses the persisted
revision and exact backend, even if the initial backend differs. The
top-level initial backend remains the separate default for unbound projects.
A manifest without `projects` retains existing managed-default behavior on a
database without durable project scopes. A missing declaration or a moved
checkout for an existing UUID refuses managed restart before stopping the
daemon. A live peer mismatch is handled by the existing project admission
and recovery checks. Committed legacy ownership requires its separately
reviewed adoption before managed activation on that database.
