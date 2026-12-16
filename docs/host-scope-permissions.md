# Opt-in host scope permissions

Agent PBX ships with host scope permissions disabled. An authenticated local
deployment can enable them for named managed callers, Operators, and edit forks.
The owner reviews requests in `/scope permissions`. Each standing rule is bound
to the requester, project, work root, operation, and exact configured target.

## Configure one host

Use the daemon's local environment configuration and an owner-only directory
outside the repository. The daemon must use a controller token and a loopback
bind. Managed messaging and dynamic resources must be enabled for the scope
service to initialize. Set the same scope enable flag and requester list in
the local TUI environment so its menu and managed launch catalog are consistent.

```sh
export AGENT_PBX_SCOPE_PERMISSIONS_ENABLED=1
export AGENT_PBX_SCOPE_REQUESTERS=codex-my-project,operator-my-project
export AGENT_PBX_MESSAGING_ENABLED=1
export AGENT_PBX_DYNAMIC_RESOURCES_ENABLED=1
export AGENT_PBX_SCOPE_LOOPBACK_PROFILE="$HOME/.config/agent-pbx/scope-loopback.json"
export AGENT_PBX_SCOPE_REVIEW_SHA256="$(sha256sum "$HOME/.config/agent-pbx/scope-review.key" | cut -d ' ' -f1)"
```

Create `scope-review.key` with a distinct random review key and mode `0600`.
Store its exact bytes with no trailing newline. Type that key into the masked
review field in the owner's local TUI. The key stays in memory for that TUI
session, so you can close the review with Escape and reopen it without typing
the key again. Restarting the TUI or an authorization rejection requires
unlocking again. A controller token and the owner key are required to review
or change a grant. Configure each fork by its own managed ID if it needs to
request access. The older
`AGENT_PBX_MICROK8S_SCOPE_REQUESTERS` name can supply the list when the new
requester variable is absent.

Set `AGENT_PBX_SCOPE_REVIEW_PERSISTENCE` in the local TUI environment to
`off`, `session` (default), or `file`. Off requires unlocking each modal.
File mode lets the TUI unlock across restarts using
`AGENT_PBX_SCOPE_REVIEW_KEY_FILE`. Point it to the absolute path of the
existing owner-only key file. Put the path in the local launcher and keep the
key in a mode `0600` file under a private directory. The file must be a
regular file owned by the TUI user. The TUI checks the configured key against
the daemon's existing owner-review permission on every reopen.

The loopback profile is optional. Create it as a mode `0600` regular file with
one stable operation name per exact target. This example authorizes requests to
read two fields from a local Agent PBX health endpoint.

```json
{
  "version": 1,
  "operations": {
    "local_pbx_health": {
      "scheme": "http",
      "host": "127.0.0.1",
      "port": 8767,
      "path": "/healthz",
      "fields": ["status", "version"]
    }
  }
}
```

The broker sends a single GET to the exact route on an IPv4 or IPv6 loopback
literal. HTTPS uses the daemon's trusted certificates. The broker omits
credentials and redirect following, bounds the JSON read, and returns only
the named top-level scalar fields on a successful response. Use an empty
field list if only the status code is needed. Configure routes whose GET is
appropriate for the requester and whose projected fields are safe to share.
The approval controls this brokered operation. Access from a process launched
in an agent's own sandbox remains governed by that runtime's policy.

An owner who has the qualified MicroK8s executor can also configure
`AGENT_PBX_MICROK8S_SCOPE_CA_SHA256` with the expected local cluster CA digest.
This adds the fixed `horizon_metadata`, `horizon_release`, and
`horizon_workloads` operations for the existing Horizon deployment. Refresh
the managed tool catalog at an idle boundary after enabling the service.
Owners upgrading from a private canary with a host-specific Horizon target
label should review a fresh request for the released `local-microk8s` target.

## Request, review, and revoke

1. From an admitted managed session, call `pbx_scope_operations` to see the
   configured capabilities. Use `pbx_scope_request` with the operation name,
   a UUID, and a short purpose. A proposed operation with an unconfigured
   name appears in owner review. If a provider is later configured, request
   the operation again so the new request contains the exact enforceable
   scope.
2. The owner TUI displays a persistent scope review banner while requests are
   pending. Press **F8** or select `/scope permissions`, then unlock review. Inspect the
   target and requester before choosing **Approve once**, **Approve for
   campaign**, **Approve (until revoked)**, or **Deny**. A revision displays the
   previous and proposed scopes before the owner replaces the rule.
3. The requester can call `pbx_scope_wait` for a bounded same-turn wait, or
   `pbx_scope_status` to check a request without waiting. Consume an approved request
   with `pbx_scope_read`. Each request authorizes a single read within five
   minutes. A standing rule supplies a fresh authorization for subsequent
   exact matching requests.
4. Use **Audit** to review activity and **Revoke** to stop future uses of a
   grant. A read that already started can finish. A change to the configured
   endpoint, projection, requester, or workspace requires a new matching
   approval.

Keep host-specific settings and review material in the owner's local state.
The shared package and example documentation preserve the disabled default.

## Owner-managed host commands

An owner can configure `AGENT_PBX_SCOPE_HOST_PROFILE` with an absolute path to
an owner-only JSON file. Commands run with the local daemon's OS principal.
They use host executables, host networking and the real working directory.
Use this provider only for identities the owner has admitted to host work.

```json
{
  "version": 1,
  "operations": {
    "local_dev_command": {
      "working_roots": ["/path/to/approved/worktree"],
      "executables": ["/usr/bin/git"],
      "requesters": ["codex-my-project"]
    }
  }
}
```

Use explicit executable paths. The owner can set `executables` to `"any"`
in a private profile when the intended scope is broad host execution.
Working roots describe where processes start. The operating system governs
which files, services and network destinations those processes can reach.
Scope review displays the effective operation and the exact argv and cwd.
The requester includes them in `pbx_scope_request`, waits for a decision,
and uses `pbx_scope_execute` with the approved request ID. Each approved
request runs at most once. A standing command rule authorizes future
arguments for the approved executable and working directory. Use **Approve
once** to authorize only the displayed arguments. A new executable or working
directory needs a separate request. To revise a command grant, review a fresh
exact request and revoke the old rule in the same menu. A read-only review fork
can still use its approved read operations.

The owner-authorized process receives a small standard environment and
bounded output and runtime. Keep credentials out of command arguments and
results. Changes to WorkerBee backend selection do not change the local
host approval ledger. Verify the session's managed request tools after any
launch or credential change.

An operation can limit access to named managed IDs with `requesters`. Omit it
to continue using the daemon's requester list for that operation. Owners can
enroll a managed plugin seat by adding its exact Agent ID to those lists.
The seat must be On and have its retained thread bound. Host command grants
for plugin seats include the active package digest. Review a fresh request
after a plugin package changes. Public plugin installations start with host
execution unconfigured.
