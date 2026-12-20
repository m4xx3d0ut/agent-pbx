"""Local owner control for installed and discovered plugins and themes."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Static

from .plugin_help import PluginHelpScreen


class GitCatalogScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    GitCatalogScreen { align: center middle; }
    GitCatalogScreen > Vertical { width: 94%; height: 93%; padding: 0 1; border: solid $primary; }
    GitCatalogScreen DataTable { height: 1fr; min-height: 3; }
    GitCatalogScreen #catalog-origins { max-height: 7; }
    GitCatalogScreen HorizontalScroll { height: 3; }
    GitCatalogScreen Button { margin-right: 1; }
    GitCatalogScreen Input { width: 1fr; }
    GitCatalogScreen #catalog-review { height: auto; max-height: 5; }
    GitCatalogScreen #catalog-seat-details { height: auto; max-height: 5; }
    GitCatalogScreen #catalog-theme-details { height: auto; max-height: 3; }
    GitCatalogScreen #catalog-existing-seat { display: none; }
    """
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(self, kind, roster, request, *, theme_action=None, seat_action=None, roster_changed=None, store_action=None):
        super().__init__()
        self.kind = kind
        self.roster = roster
        self.request = request
        self.theme_action = theme_action
        self.seat_action = seat_action
        self.roster_changed = roster_changed
        self.store_action = store_action
        self.url = None
        self.entry_key = None
        self.items = {}
        self.confirmation = None
        self.staged = None
        self.staged_manifest = None
        self.working = False
        self.use_existing = False

    @property
    def base(self):
        return f"/v1/catalogs/{self.kind}"

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Plugins" if self.kind == "plugin" else "Themes")
            yield DataTable(id="catalog-origins", cursor_type="row")
            with HorizontalScroll():
                yield Input(placeholder="Git repository URL", id="catalog-url")
                yield Button("Add repo", id="add")
                yield Button("Refresh repo", id="refresh")
                yield Button("Remove repo", id="remove")
                if self.kind == "plugin" and self.store_action is not None:
                    yield Button("Plugin Store", id="store", variant="primary")
            yield DataTable(id="catalog-items", cursor_type="row")
            yield Static("", id="catalog-review", markup=False)
            if self.kind == "plugin":
                yield Static("", id="catalog-seat-details", markup=False)
                with HorizontalScroll(id="catalog-existing-seat"):
                    yield Input(placeholder="Owner-local workspace", id="catalog-workspace")
                    yield Input(placeholder="Retained Codex thread ID", id="catalog-thread")
                    yield Button("Enroll existing", id="enroll")
            else:
                yield Static("", id="catalog-theme-details", markup=False)
            with HorizontalScroll():
                if self.kind == "theme":
                    yield Button("Preview", id="preview")
                    yield Button("Install", id="install")
                    yield Button("Use", id="use")
                    yield Button("Use built-in", id="builtin")
                else:
                    yield Button("Review package", id="install")
                    yield Button("Help", id="package-help")
                    yield Button("Install", id="approve")
                    yield Button("Create seat", id="create-seat", variant="primary")
                    yield Button("Use existing", id="use-existing")
                    yield Button("On", id="on")
                    yield Button("Off", id="off")
                    yield Button("Verify start", id="verify")
                yield Button("Uninstall", id="uninstall", variant="error")
                yield Button("Close", id="close")

    def on_mount(self):
        self.query_one("#catalog-origins", DataTable).add_columns("Repository", "State")
        self.query_one("#catalog-items", DataTable).add_columns("Name", "State", "Version", "Repository")
        self.refresh_rows()
        if self.kind == "plugin":
            self.set_interval(4, self.refresh_store_state)

    async def refresh_store_state(self):
        if self.working:
            return
        try:
            roster = await self.request("GET", self.base)
        except ValueError:
            return
        if not self.working and roster != self.roster:
            self.staged = None
            self.staged_manifest = None
            self.confirmation = None
            self.query_one("#catalog-review", Static).update("Catalog state updated.")
            self.roster = roster
            self.refresh_rows()
            if self.roster_changed is not None:
                await self.roster_changed()

    def refresh_rows(self):
        origins = self.query_one("#catalog-origins", DataTable)
        origins.clear()
        repositories = self.roster["repositories"]
        for row in repositories:
            status = row["error"] or (row["commit_id"] or "Awaiting refresh")[:12]
            origins.add_row(row["url"], status, key=row["url"])
        if self.kind == "theme":
            self.query_one("#refresh", Button).disabled = not repositories
            self.query_one("#remove", Button).disabled = not repositories
        if repositories:
            if self.url not in {row["url"] for row in repositories}:
                self.url = repositories[0]["url"]
            origins.move_cursor(row=[row["url"] for row in repositories].index(self.url), animate=False)
        else:
            self.url = None

        table = self.query_one("#catalog-items", DataTable)
        table.clear()
        self.items = {}
        installed = {row["id"]: row for row in self.roster["installed"]}
        seats = {row["plugin_id"]: row for row in self.roster.get("seats", ())}

        def add(entry, repo=None):
            entry_id = entry["id"]
            saved = installed.get(entry_id)
            source = repo["url"] if repo else ""
            key = f"{source}|{entry_id}"
            match = saved is not None and (repo is None or self.matches_install(entry, repo, saved))
            seat = seats.get(entry_id) if match else None
            if match:
                state = (seat["state"].title() if seat else "Installed") if self.kind == "plugin" else (
                    "Active" if self.roster["active"] == entry_id else "Installed"
                )
            elif not entry.get("compatible", True):
                state = "Incompatible"
            elif saved and self.kind == "plugin":
                state = "Same wheel" if entry["wheel"]["sha256"] == saved["wheel_sha256"] else "Alternative"
            else:
                state = "Available"
            self.items[key] = (entry, repo, saved if match else None, seat)
            installed_origin = (saved or {}).get("provenance", {}).get("origin", "Local install")
            table.add_row(entry["name"], state, entry.get("version", "–"), source or installed_origin, key=key)
            return match

        discovered = set()
        for repo in repositories:
            for entry in repo["entries"]:
                if add(entry, repo):
                    discovered.add(entry["id"])
        for entry_id, saved in installed.items():
            if entry_id not in discovered:
                name = saved.get("name") or saved["manifest"]["display"]["name"]
                add(saved | {"name": name})

        if self.items:
            if self.entry_key not in self.items:
                self.entry_key = next(iter(self.items))
            table.move_cursor(row=list(self.items).index(self.entry_key), animate=False)
        else:
            self.entry_key = None
        self.render_plugin_actions()

    def render_plugin_actions(self):
        if self.kind != "plugin":
            self.render_theme_actions()
            return
        entry, repo, installed, seat = self.items.get(self.entry_key, (None, None, None, None))
        manifest = (installed or {}).get("manifest", {})
        descriptor = manifest.get("managed_agent") or {}
        state = seat["state"] if seat else None
        can_set_up = seat is None and descriptor.get("workspace_kind") == "owner-local"
        available = repo is not None and installed is None and entry.get("compatible", True)
        reviewed = entry is not None and self.staged is not None and self.staged["plugin_id"] == entry["id"]
        help_manifest = self.staged_manifest if reviewed else manifest
        actions = {
            "install": available,
            "package-help": bool((help_manifest or {}).get("help")),
            "approve": available and reviewed,
            "create-seat": can_set_up,
            "use-existing": can_set_up,
            "on": state == "off" and self.seat_action is not None,
            "off": state in {"on", "stopping"} and self.seat_action is not None,
            "verify": state == "starting",
            "uninstall": installed is not None and state in {None, "off"},
        }
        for action, visible in actions.items():
            self.query_one(f"#{action}", Button).display = visible
        self.query_one("#off", Button).label = "Retry Off" if state == "stopping" else "Off"
        self.query_one("#catalog-existing-seat", HorizontalScroll).display = can_set_up and self.use_existing
        if seat:
            lines = [
                f"Saved seat · {seat['state'].title()}",
                f"Workspace  {seat['workspace']}",
                f"Codex thread  {seat['codex_session_id']}",
            ]
            if state == "on":
                lines.append("Off stops the agent and keeps this workspace and thread.")
            elif state == "stopping":
                lines.append("Off is pending. Retry Off to continue the same stop.")
            elif state == "off":
                lines.append("On resumes this saved thread.")
            detail = "\n".join(lines)
        elif can_set_up:
            detail = ("Set up a workspace and Codex thread.\n"
                      "Create seat prepares both. Use existing links a verified workspace and thread.")
        elif available and any(row["id"] == entry["id"] for row in self.roster["installed"]):
            detail = ("Review this package to switch versions or sources. A compatible switch keeps the saved workspace and thread. "
                      "If a seat is running, turn it Off on the installed row first.")
        elif available:
            detail = "Review the package to install it."
        else:
            detail = ""
        self.query_one("#catalog-seat-details", Static).update(detail)

    def render_theme_actions(self):
        entry, repo, installed, _ = self.items.get(self.entry_key, (None, None, None, None))
        active = self.roster["active"]
        for action, visible in {
            "preview": entry is not None,
            "install": repo is not None and installed is None,
            "use": installed is not None and installed["id"] != active,
            "builtin": active is not None,
            "uninstall": installed is not None and installed["id"] != active,
        }.items():
            self.query_one(f"#{action}", Button).display = visible
        hint = self.query_one("#catalog-theme-details", Static)
        if installed is not None:
            hint.update("Select another palette before uninstalling the active theme." if installed["id"] == active else
                        "Use applies this installed theme. Preview is temporary.")
        elif entry is not None:
            hint.update("Preview or install this theme from the selected repository.")
        elif not self.roster["repositories"]:
            hint.update("Add a theme repository using its Git URL to browse and install themes.")
        else:
            hint.update("No themes available. Check the repository status and refresh.")

    def matches_install(self, entry, repo, installed):
        if self.kind == "theme":
            return (entry["sha256"] == installed["sha256"]
                    and repo["url"] == installed.get("catalog_url"))
        provenance = installed.get("provenance", {})
        # Existing deployments may have staged the package before catalog provenance existed.
        if "wheel" not in entry:
            return not provenance
        return (
            provenance.get("catalog", {}).get("url") == repo["url"]
            and provenance.get("origin") == entry["source"]["url"]
            and provenance.get("commit") == entry["source"]["commit"]
            and installed["wheel_sha256"] == entry["wheel"]["sha256"]
        )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted):
        value = str(event.row_key.value)
        if event.data_table.id == "catalog-origins":
            self.url = value
            return
        if value != self.entry_key:
            self.staged = None
            self.staged_manifest = None
            self.confirmation = None
            self.use_existing = False
            self.query_one("#catalog-review", Static).update("")
            if self.kind == "plugin":
                self.query_one("#catalog-workspace", Input).value = ""
                self.query_one("#catalog-thread", Input).value = ""
        self.entry_key = value
        self.render_plugin_actions()

    async def on_button_pressed(self, event: Button.Pressed):
        event.stop()
        action = event.button.id
        if action == "close":
            self.dismiss()
            return
        if action == "store" and self.store_action is not None:
            await self.store_action()
            return
        if self.working:
            return
        self.working = True
        try:
            message = await self.change(action)
            self.query_one("#catalog-review", Static).update(message)
        except (ValueError, KeyError) as exc:
            self.query_one("#catalog-review", Static).update(str(exc))
        finally:
            self.working = False
            self.render_plugin_actions()

    async def change(self, action):
        if action not in {"uninstall", "remove"}:
            self.confirmation = None
        if action in {"add", "refresh", "remove"}:
            url = self.query_one("#catalog-url", Input).value.strip() if action == "add" else self.url
            if not url:
                raise ValueError("Enter or select a Git catalog URL.")
            if action == "remove" and not self.confirm(("remove", url)):
                return "Select Remove repo again to remove the URL. Installed items will be kept."
            destination = self.base + "/repositories" + ("" if action == "add" else f"/{action}")
            self.roster = await self.request("POST", destination, {"url": url})
            self.refresh_rows()
            row = next((r for r in self.roster["repositories"] if r["url"] == url), None)
            return row["error"] if row and row["error"] else "Repository list updated."
        if action == "builtin" and self.theme_action:
            await self.theme_action("use", None)
            self.roster = await self.request("GET", self.base)
            self.refresh_rows()
            return "Built-in theme selected."
        if self.entry_key not in self.items:
            raise ValueError("Select a catalog entry or installed item.")
        entry, repo, installed, seat = self.items[self.entry_key]
        entry_id = entry["id"]
        if action == "package-help":
            manifest = self.staged_manifest or (installed or {}).get("manifest") or {}
            if not manifest.get("help"):
                raise ValueError("Review the selected wheel to load its guide, if supplied.")
            self.app.push_screen(PluginHelpScreen(manifest["display"]["name"], manifest["help"]))
            return "Reviewed package guide."
        if action == "install":
            if not repo or installed:
                raise ValueError("Select an available catalog entry.")
            result = await self.request("POST", self.base + "/install", {
                "url": repo["url"], "commit": repo["commit_id"], "entry_id": entry_id,
            })
            if self.kind == "plugin":
                incumbent = next((row for row in self.roster["installed"] if row["id"] == entry_id), None)
                self.staged = {
                    "plugin_id": entry_id, "artifact": result["artifact"],
                    "expected": incumbent["artifact"] if incumbent else None,
                    "reviewed_capabilities": result["capabilities"],
                    "reviewed_managed_capabilities": result["managed_capabilities"],
                }
                self.staged_manifest = result.get("manifest")
                caps = ", ".join(result["capabilities"]) or "none"
                seat_caps = ", ".join(result["managed_capabilities"]) or "none"
                source = result["source"]
                return (f"{result['version']} · {source['tag']} · {source['url']}\n"
                        f"Commit  {source['commit']}\nWheel  {result['wheel_sha256']}\n"
                        f"Providers  {caps} · Managed seat  {seat_caps}\nSelect Install to approve.")
            self.roster = result
            self.refresh_rows()
            return "Theme installed."
        if action == "approve" and self.kind == "plugin":
            if self.staged is None or self.staged["plugin_id"] != entry_id:
                raise ValueError("Review the selected package before approving install.")
            await self.request("POST", "/v1/catalogs/plugin/activate", self.staged)
            self.staged = None
            self.staged_manifest = None
        elif action == "enroll" and self.kind == "plugin" and installed:
            await self.request("POST", "/v1/plugins/seats", {
                "plugin_id": entry_id, "artifact": installed["artifact"],
                "workspace": self.query_one("#catalog-workspace", Input).value.strip(),
                "codex_session_id": self.query_one("#catalog-thread", Input).value.strip(),
            })
            self.use_existing = False
        elif action == "use-existing" and self.kind == "plugin" and installed and seat is None:
            self.use_existing = not self.use_existing
            self.render_plugin_actions()
            if self.use_existing:
                self.query_one("#catalog-workspace", Input).focus()
            return "Choose the workspace that owns the retained Codex thread."
        elif action == "create-seat" and self.kind == "plugin" and installed and seat is None:
            self.query_one("#catalog-review", Static).update("Preparing a private workspace and Codex thread…")
            await self.request("POST", "/v1/plugins/seats/provision", {
                "plugin_id": entry_id, "artifact": installed["artifact"],
            })
            self.use_existing = False
            self.roster = await self.request("GET", self.base)
            self.refresh_rows()
            return "Managed seat created. Select On to open it."
        elif action in {"on", "off"} and seat and self.seat_action:
            notice = self.query_one("#catalog-review", Static)
            notice.update("Resuming the saved Codex thread…" if action == "on" else "Waiting for Codex to exit…")
            try:
                await self.seat_action(seat["namespace"], action == "on")
            except ValueError:
                try:
                    self.roster = await self.request("GET", self.base)
                except ValueError:
                    pass
                self.refresh_rows()
                raise
            self.roster = await self.request("GET", self.base)
            self.refresh_rows()
            return "The saved seat is On." if action == "on" else "Off. The workspace and Codex thread are retained."
        elif action == "verify" and seat and seat["state"] == "starting":
            await self.request("POST", f"/v1/plugins/seats/{seat['namespace']}/finish", {
                "transition_id": seat["transition_id"],
            })
            if self.roster_changed:
                await self.roster_changed()
        elif action == "preview" and self.theme_action:
            await self.theme_action("preview", entry)
            return Text(f"{entry['name']} · {entry['description']}", style=entry["theme"]["palette"]["primary"])
        elif action == "use" and self.theme_action and installed:
            await self.theme_action("use", installed)
        elif action == "uninstall" and installed:
            if self.kind == "plugin":
                if seat and seat["state"] != "off":
                    raise ValueError("Turn the plugin Off before uninstall.")
                if not self.confirm(("uninstall", entry_id, installed["artifact"])):
                    return ("Select Uninstall again to remove the plugin, its local managed state and retained thread. "
                            "Workspace files, Joplin notes and shared Operator evidence are kept.")
                self.roster = await self.request("POST", self.base + "/uninstall", {
                    "plugin_id": entry_id, "expected": installed["artifact"], "confirm": entry_id,
                })
                if self.roster_changed:
                    await self.roster_changed()
            else:
                if self.roster["active"] == entry_id:
                    raise ValueError("Select a different theme before uninstall.")
                if not self.confirm(("uninstall", entry_id, installed["sha256"])):
                    return f"Select Uninstall again to remove {entry['name']}."
                self.roster = await self.request("DELETE", self.base + "/" + entry_id, {"expected": installed["sha256"]})
            self.refresh_rows()
            return "Selected item uninstalled."
        else:
            raise ValueError("The selected item does not support this action.")
        self.roster = await self.request("GET", self.base)
        self.refresh_rows()
        return "Selected item updated."

    def confirm(self, action):
        if self.confirmation != action:
            self.confirmation = action
            return False
        self.confirmation = None
        return True


class PluginAcceptanceScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    PluginAcceptanceScreen { align: center middle; }
    PluginAcceptanceScreen > Vertical { width: 92%; height: 90%; padding: 0 1; border: solid $primary; }
    PluginAcceptanceScreen VerticalScroll { height: 1fr; }
    PluginAcceptanceScreen VerticalScroll > Static { margin-bottom: 1; }
    """
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(self, namespace: str, campaigns: list[dict], open_tracked=None):
        super().__init__()
        self.namespace = namespace
        self.campaigns = campaigns
        self.open_tracked = open_tracked

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"{self.namespace} · Acceptance", markup=False)
            with VerticalScroll():
                if not self.campaigns:
                    yield Static("No campaigns have been delegated from this seat.", markup=False)
                for campaign in self.campaigns:
                    yield Static(f"{campaign['title']} · {campaign['status']} · Owner {campaign['owner']}", markup=False)
                    for row in campaign["checkpoints"]:
                        evidence = row["accepted_evidence"]
                        lines = [
                            f"{row['checkpoint']} · {row['state']}",
                            f"Project {row['project'] or 'Unassigned'} · Assignee {row['assignee']}",
                            f"Criteria  {row['criteria'] or campaign['criteria'] or 'None recorded'}",
                        ]
                        if row["remaining"]:
                            lines.append(f"Remaining  {row['remaining']}")
                        if evidence:
                            lines.append(f"Accepted  {evidence['summary']} · Report {evidence['report_id']}")
                        if row["delivery_command_id"]:
                            lines.append(f"Delivery command {row['delivery_command_id']}")
                        yield Static("\n".join(lines), markup=False)
            if self.open_tracked is not None:
                yield Button("Work sets", id="acceptance-work-sets", variant="primary")
            yield Button("Close", id="acceptance-close")

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "acceptance-close":
            self.dismiss()
        elif event.button.id == "acceptance-work-sets" and self.open_tracked is not None:
            await self.open_tracked()
