# Plugin and theme Git catalogs

The opt-in local plugin host exposes `/plugins` and `/themes`. Each manager keeps its own repository URLs in the daemon database. Add a Git URL, select its row, and use **Refresh repo** to discover a new catalog revision. Removing a repository keeps installed items. A catalog with a refresh error needs a successful refresh before it can supply another installation.

Use HTTPS or an explicit SSH URL such as `ssh://git@gitea.example.test:32222/owner/catalog.git`. The daemon uses its owner's noninteractive SSH configuration and known hosts. Set up host trust and private repository access under that owner before adding the URL. Catalog URLs contain no credentials.

Discovery follows the repository's Git HEAD. If the server reports that HEAD is missing, Agent PBX reads `refs/heads/main`. Plugin package downloads still require the exact reviewed source tag and commit.

## Plugin Store

Choose `/plugin store` from the TUI command palette to open the store in your default browser. The local browser session expires after one hour. Browse or search configured catalogs, open plugin details to read the introductory README text from its exact reviewed source commit and public GitHub About description when available, and review the exact source and capabilities before installing. The store and TUI read the same installed roster. An installed package changes its action to Uninstall; turn any managed seat Off in the TUI first. The existing `/plugins` manager continues to handle repository configuration, seat setup and runtime controls.

## Plugin catalog

The root `catalog.json` has schema `agent-pbx.plugin-catalog/v1` and an `entries` array. Each entry declares `id`, `name`, `description`, and a PEP 440 `host` compatibility specifier. Its `source` object contains `url`, approved `tag`, and the full `commit`. Its `wheel` object contains the repository-relative `file`, exact `sha256`, and the reviewed `executor` and `dependencies` SHA-256 pins. Commit the reviewed wheel to the source repository, create the release tag, then update the metadata catalog. Optional `full_description` provides detailed plain text (up to 4,000 characters). Optional `icon` is an object containing `file` (a repository-relative PNG, JPEG or WebP, up to 64 KiB) and `sha256`. The store verifies the icon against the catalog snapshot and uses the locally bundled Cosmos Mechane header logo from the [Agent PBX website](https://agent.cosmec.co/) when no plugin icon is supplied. Existing catalogs require no changes.

1. Select a compatible entry and choose **Review package**. Agent PBX verifies the approved tag resolves to the declared commit, checks the wheel hash and plugin manifest, and presents the artifact and capabilities.
2. Choose **Install** to approve that exact artifact. For a managed Agent, choose **Create seat** to prepare a private workspace and retained Codex thread. **Use existing** links a verified owner-local pair. Apbx ships an AGENT-Z3R0 persona for a fresh workspace.
3. Use **On** or **Off** to start or stop the retained seat. Use **Verify transition** after inspecting an interrupted start or stop. A stopped seat stays enrolled for the next **On**.
4. Choose **Uninstall** twice on the selected disabled plugin. The operation removes the installed artifacts, plugin-owned runs and local seat state. It removes the exact retained rollout after verifying it and preserves Joplin notes, owner workspace files, and shared Operator handoff evidence. Settle outstanding work first. For Kronos, disable schedules and settle its runs before uninstalling.

Agents lists running managed seats. Off seats remain in the Plugin manager, and
a retired identity is absent from **Show Hidden**. A verified **On** makes a
newly enrolled seat visible without a separate Unhide step.

The managed Agent's manifest determines the available palette commands. Coordinating seats can expose an `acceptance` command that reads their own campaign, assignment, and receipt records. A configured Kronos host can expose `/kronos history` for its existing run history.

The manager lists each entry under its catalog URL with its package version.
Multiple catalogs may offer the same plugin ID. **Review package** shows the
source URL, tag, commit, artifact digest and capability lists for the selected
entry. Refresh existing catalogs to populate version labels. To switch a
managed seat to another package source, settle its outstanding work and turn
it Off. Review and activate the exact alternate package, then turn the seat
On to resume the retained thread. The alternate package must use the same
namespace and workspace contract.

## Theme catalog

The root `catalog.json` has schema `agent-pbx.theme-catalog/v1` and an `entries` array. Each entry contains `id`, `name`, `description`, a repository-relative JSON `file`, and its `sha256`. Theme contributions add the palette file and update this manifest in the same repository.

A theme has a boolean `dark` and a `palette` of RGB hex colors for `primary`, `secondary`, `warning`, `error`, `success`, `accent`, `foreground`, `background`, `surface`, `panel`, and `boost`. Preview before installing. **Use** selects an installed palette and persists its selection. Switch to another palette or use **Use built-in** before uninstalling the current one.
