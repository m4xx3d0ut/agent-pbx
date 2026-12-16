# Plugins and themes

> **Applies to:** Agent PBX 2.9.x
> **Last reviewed:** 2026-12-16

## Enable the local plugin host

Set `AGENT_PBX_AGENT_PLUGINS_ENABLED=1` in the daemon and local controller TUI environment. Keep the daemon on the authenticated loopback interface for owner controls. A supported Linux plugin runner and an owner-reviewed artifact are required for scheduled plugin effects. Read the [plugin contracts and host requirements](../agent-plugins.md) before enabling a runner.

Open `/plugins` from the command palette. Add an approved Git catalog URL, refresh its row, and select a compatible package. **Review package** shows its exact source origin, tag, commit, wheel digest and capabilities. GitHub and private Git catalogs can be listed together. Consider each advertised version and its origin before activating it.

## Managed Agent lifecycle

1. Review and install the exact package. **Create seat** prepares a workspace and a new retained Codex thread. **Use existing** links a verified owner-local workspace and thread. If the manager already displays a retained seat, review its existing details before changing the package.
2. Use **On** to launch the Agent. Its plugin-specific row appears at the top of Agents. Open its managed terminal and consult the first-use help or the plugin’s namespaced palette command.
3. Use **Off** when work is idle. The manager preserves the seat while it is stopped. **On** resumes the retained thread. If a transition was interrupted, review it with **Verify transition**.
4. To move to a different catalog origin, settle work and turn the seat Off. Review the exact alternate package, then activate it. For a compatible workspace and namespace, **On** resumes the retained thread. A catalog refresh alone preserves the active package.
5. Review the uninstall prompt after the seat is disabled. Plugin-owned runs and the enrolled retained rollout are removed. Owner workspace files, Joplin notes and shared handoff evidence are preserved. Disable KRONOS schedules and settle runs before uninstalling.

**KRONOS** can propose a bounded schedule and show run history when the scheduler is configured. **APBX** provides a coordination and acceptance view. Its default persona is Z3R0 and its public package has no preapproved host executor. Owner permissions for either seat are reviewed separately from installation.

## Theme lifecycle

Open `/themes`, add or refresh an approved Git catalog, and preview a palette. **Install** adds it to the local selection list. **Use** selects it. Choose another palette or **Use built-in** before uninstalling the active theme. Repository removal removes that discovery origin and preserves already installed entries.

See [Git catalog formats and checks](../git-catalogs.md) and the [workstation setup and recovery guide](Workstation-Boot-and-Recovery.md).
