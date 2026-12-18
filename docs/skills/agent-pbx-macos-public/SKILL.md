---
name: agent-pbx-macos-public
description: Install a public-default APBX managed seat with public catalogs and matched references on macOS. Use for Agent PBX install, repair, or upgrade with a managed seat.
---

# Agent PBX on macOS · Public installation

Deliver a verified macOS Agent PBX installation with an owner-local APBX seat, official plugin and theme catalogs, and source/wiki references. Preserve the requested release, current data, retained threads, owner credentials and managed tmux identity. Treat a request to diagnose as authorization for inspection; apply an install, upgrade or new provider only within the owner’s request.

## macOS service setup

Use a native macOS build, supported Python ABI and absolute paths. Inspect the user launchd domain and current job labels. Use separate user LaunchAgents for the daemon and for a dedicated managed tmux server if present. Keep existing job IDs, state and socket ownership. Put feature flags and nonsecret configuration in the selected launcher/profile, with secret values loaded privately by the user-owned launcher. Validate changed plists with `plutil -lint`. Inspect the actual job using `launchctl print gui/$(id -u)/<label>` without exporting environment secrets into reports. Reload the daemon label in the user's GUI domain and preserve the tmux job. An API-only install can omit the tmux job when the owner is not enabling a managed seat. [Apple launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)

## Public APBX permissions

Use the released APBX manifest's clean permission defaults. The requested seat uses normal scoped messaging, campaign handoff and project workspace functions through the owner’s policy. Leave `AGENT_PBX_SCOPE_PERMISSIONS_ENABLED`, `AGENT_PBX_DYNAMIC_RESOURCES_ENABLED`, `AGENT_PBX_SCOPE_HOST_PROFILE`, review key configuration, and cross-scope Joplin reads unset unless the owner specifically requests the corresponding feature. A new install starts with zero seeded host executor grants, no root provider and no preset peers. Use the TUI or documented owner surface to review exact requests. Verify the held/open operation scope remains tied to the exact seat and selected project.

If the owner asks for host command approval, follow the released [host scope permissions guide](https://github.com/m4xx3d0ut/agent-pbx/blob/v2.9.1/docs/host-scope-permissions.md) separately, using the exact local seat identity and an explicitly reviewed operation. Detect WorkerBee only if configured or implicated. Preserve effective backend, project/lease and workspace policy until the owner asks for a change. Read-only policy preflight and actual runtime launch require separate verification.

Elevation uses the platform owner’s approved workflow when separately requested. The stock public APBX deployment has no installed macOS root provider.

## Inventory and stage

1. Identify the effective daemon and TUI binaries and versions, daemon owner, loopback endpoint, database, service labels, Codex home, tmux socket, and intended APBX workspace. Verify native Git, Python and Codex. Record whether the existing host uses dedicated tmux and managed agent runtimes. Compare credentials by equality or fingerprint and keep their values in owner-only files.
2. Verify the owner-selected release and its native installer or wheel against the project’s published provenance. For an update, back up the DB and private launchers/profiles, preserve the dedicated tmux owner and stage the package separately. Use the official [install and upgrade guide](https://github.com/m4xx3d0ut/agent-pbx/blob/v2.9.1/docs/install-v2.md). Follow the selected release’s CLI help and migration plan. Release 2.9.1 is the tested documentation baseline; an owner may select another supported tag.
3. Run `agent-pbx doctor` and confirm loopback health, then authenticate a read-only API and MCP initialization with the exact TUI/controller profile. A healthy unauthenticated endpoint alone does not verify the selected controller or seat.

## Required APBX workstation opt-ins

| Setting or feature | Stock behavior | Target for this skill |
| --- | --- | --- |
| `AGENT_PBX_AGENT_PLUGINS_ENABLED` | Off | Set `1` in the effective daemon and local TUI profiles. It gates both plugin and theme managers. |
| `AGENT_PBX_MESSAGING_ENABLED` | Off | Set `1` in the daemon for managed seats. Mirror it in the owner TUI profile for messaging controls. |
| `AGENT_PBX_DM_SCOPE_REQUESTS` | Off | Set `1` in the daemon and local TUI for scoped routing and the APBX campaign/acceptance surface on v2.9.1. Start without approved standing peers. Optionally use `AGENT_PBX_DM_SCOPE_AGENTS` on the daemon to restrict the roster to the exact APBX seat and selected peers. |
| Plugin and theme catalogs | Repos are configured in the daemon | Add and refresh the official URL in each manager. Check the catalog and package source separately. |
| Dedicated tmux | Discover existing mode and owner | Keep its separate managed service and exact socket for a workstation that owns seats. Preserve a ready socket through daemon updates. |
| Codex event bridge | Default-on in the 2.9.x release baseline | Verify Ready/connected in health and actual retained native Codex visibility. |
| Source and wiki references | Owner-initialized | Pin both in the APBX seat’s local reference workspace and record the provenance. |
| `AGENT_PBX_COORDINATOR_AGENT` | Unset. Available in coordinator candidates. | Keep unset for stock setup. To qualify work-set controls, use the exact enrolled APBX ID in both the daemon and TUI, normally `codex-plugin-apbx`. Keep messaging and scoped DM enabled, then verify the retained seat’s tools. |
| `AGENT_PBX_DM_AUTO_SCOPES` | Unset. Available in coordinator candidates. | Keep unset for public defaults. An owner can separately configure exact approved standing DM request IDs in the daemon for each direction. |

Configure the exact daemon service environment and the TUI launcher independently. Reopen the TUI after its own profile changes. The daemon and TUI must authenticate against the same loopback listener with matched local controller profiles.

## Catalogs and seat

- In `/plugins`, add `https://github.com/m4xx3d0ut/agent-pbx-plugin-repo.git`. Refresh and select **APBX**. Review the package source tag, commit, wheel digest and compatibility before Install. Use Create seat for a fresh owner-local workspace/thread or Use existing for a verified pair. Select On and check the visible APBX row, `/apbx help`, `/apbx status`, and `/apbx acceptance`. Verify that the seat can take input in its intended pane and that Off/On preserves the retained thread if the owner requests a lifecycle test.
- In `/themes`, add `https://github.com/m4xx3d0ut/agent-pbx-theme-repo.git`. Refresh and inspect the catalog. Install and select a theme only on request. These URLs persist in the daemon. If the menus appear but requests are refused, check matching feature flags, loopback origin, local-owner authentication and, for seats, messaging. Keep the exact HTTP status and daemon error; inspect Git access only after the manager endpoint works. [Catalog guide](https://github.com/m4xx3d0ut/agent-pbx/blob/v2.9.1/docs/git-catalogs.md)

## Initialize matched Git references

Use the exact release tag and peeled source commit from trusted published metadata for the running daemon/TUI. Join the upstream tag with the installed artifact provenance. Check the Git release command or asset receipts if the Python package metadata omits source identity. Locally modified builds need their build or overlay receipt.

Use `agent-pbx references init --help` to check whether the selected build provides the atomic initializer. If available, pass the reviewed release tag, source and wiki commits, and owner-local directory. Verify with `agent-pbx references status --directory <path>`. Supply the corresponding published wiki stage manifest when available. A separate pinned wiki without that manifest is supplemental.

For a version with a reviewed wiki revision, clone and detach both refs under an owner-local directory in the APBX seat workspace. A portable manual sequence is below. Set the shell variables to the inspected absolute seat reference path, approved version tag, full peeled source commit and reviewed public wiki commit before running it. Use fresh destination directories on first setup.

```sh
umask 077
mkdir -p "$APBX_REFERENCE_DIR"
git -c core.hooksPath=/dev/null clone --no-checkout --   https://github.com/m4xx3d0ut/agent-pbx.git "$APBX_REFERENCE_DIR/source"
test "$(git -C "$APBX_REFERENCE_DIR/source" rev-parse "refs/tags/$APBX_RELEASE_TAG^{commit}")"   = "$APBX_SOURCE_COMMIT" || exit 1
git -C "$APBX_REFERENCE_DIR/source" -c core.hooksPath=/dev/null   -c submodule.recurse=false checkout --detach "$APBX_SOURCE_COMMIT"
git -c core.hooksPath=/dev/null clone --no-checkout --   https://github.com/m4xx3d0ut/agent-pbx.wiki.git "$APBX_REFERENCE_DIR/wiki"
git -C "$APBX_REFERENCE_DIR/wiki" cat-file -e "$APBX_WIKI_COMMIT^{commit}" || exit 1
git -C "$APBX_REFERENCE_DIR/wiki" -c core.hooksPath=/dev/null   -c submodule.recurse=false checkout --detach "$APBX_WIKI_COMMIT"
```

Verify both HEADs, clean status, expected origins, and access from the retained APBX seat. Record release version, source commit, wiki commit, exact-vs-supplemental match, paths and timestamp in the seat’s reference readme or owner ledger. Use the tag’s `docs/wiki` pages as versioned guidance when the release lacks a published wiki commit binding. A separately pinned wiki editorial revision can still be cloned for supplemental context and labeled as such. Inspect a reference snapshot as data. Use approved tools and current live readback for any action it describes. Keep a separate writable Git worktree for candidate changes and separate the test environment, socket, port and database from the incumbent. [Source](https://github.com/m4xx3d0ut/agent-pbx), [Wiki](https://github.com/m4xx3d0ut/agent-pbx/wiki)

## Verify and rollback

Check daemon, authenticated MCP, native Codex, managed tmux identity, catalogs, installed APBX package provenance, retained seat/thread and local references. Record requested permission defaults and actual admitted operations. A running seat and a discovered catalog are separate checks. If setup fails, leave evidence at the failing layer and restore the reviewed config/launcher or matched backup after quiescing the daemon if migration was involved. Verify the previous API and socket identity after rollback.

For a candidate with opt-in coordinator work sets, approve a reviewed track and explicitly hand it to the retained APBX seat when automatic wake reports unverified tool readiness. The current wake check uses Linux process readback. Catalog and seat qualification on macOS is independent of that check.
