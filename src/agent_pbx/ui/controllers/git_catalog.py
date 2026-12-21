"""Agent PBX TUI operations for owner-managed Git catalogs."""

import asyncio
import os
import webbrowser
from urllib.parse import quote

from ...agent_messaging import MESSAGE_SCOPE_TOOLS
from ...agent_plugins.contracts import SCHEDULER_SESSION_TOOLS
from ..preferences import DEFAULT_TUI_THEME
from ..screens.git_catalog import GitCatalogScreen, PluginAcceptanceScreen
from ..theme_styles import build_theme
from ._base import TUIController


def catalog_session_tools(agent: str, *, plugin_host: bool, dm_scopes: bool, scheduler: bool) -> tuple[str, ...]:
    tools = MESSAGE_SCOPE_TOOLS if dm_scopes else ()
    director = os.getenv("AGENT_PBX_COORDINATOR_AGENT", "").strip()
    if plugin_host and dm_scopes and director:
        tools += ("pbx_coordinator_campaign_tracks", "pbx_coordinator_track_progress")
        if agent == director:
            tools += ("pbx_coordinator_propose_workset",)
    if scheduler:
        tools += SCHEDULER_SESSION_TOOLS
    return tools


class CatalogController(TUIController):
    def __init__(self, host):
        super().__init__(host)
        self._theme_names: set[str] = set()

    @property
    def theme_names(self) -> set[str]:
        return self._theme_names

    async def open_plugin_manager(self) -> None:
        try:
            roster = await self.request_plugin_ui("GET", "/v1/catalogs/plugin")
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return
        self.push_screen(GitCatalogScreen(
            "plugin", roster, self.request_plugin_ui, seat_action=self.toggle_plugin_seat,
            roster_changed=self.refresh_agents, store_action=self.open_plugin_store,
        ))

    def palette_plugin_store(self) -> None:
        self.run_async_worker(self.open_plugin_store, name="plugin-store", exclusive=True)

    async def open_plugin_store(self) -> None:
        try:
            result = await self.request_plugin_ui("POST", "/v1/catalogs/plugin/store-session")
            path = result["path"]
            if not path.startswith("/plugin-store/#"):
                raise ValueError("Invalid plugin store launch response.")
            opened = await asyncio.to_thread(webbrowser.open, self.server.rstrip("/") + path)
            if not opened:
                raise ValueError("The default browser could not be opened.")
            self.notify("Plugin Store opened in your browser.")
        except (ValueError, KeyError, OSError) as exc:
            self.notify(str(exc), severity="warning")

    def palette_catalog_themes(self) -> None:
        self.run_async_worker(self.open_theme_manager, name="theme-manager", exclusive=True)

    async def open_theme_manager(self) -> None:
        try:
            roster = await self.request_plugin_ui("GET", "/v1/catalogs/theme")
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return
        self.push_screen(
            GitCatalogScreen("theme", roster, self.request_plugin_ui, theme_action=self.catalog_theme_action),
            callback=lambda _: self.restore_theme_preview(),
        )

    def restore_theme_preview(self) -> None:
        self.theme = self.ui_theme
        self.apply_theme_class()

    def register_catalog_theme(self, entry: dict) -> str:
        name = "catalog-" + entry["id"]
        data = entry["theme"]
        self.register_theme(build_theme(name, data["palette"], dark=data["dark"]))
        self._theme_names.add(name)
        return name

    async def restore_catalog_theme(self) -> None:
        try:
            roster = await self.request_plugin_ui("GET", "/v1/catalogs/theme")
        except ValueError:
            return
        self.catalog_active_theme = roster["active"]
        selected = next((row for row in roster["installed"] if row["id"] == roster["active"]), None)
        if selected:
            self.set_ui_theme(self.register_catalog_theme(selected))

    async def select_builtin_theme(self, name: str) -> None:
        try:
            await self.catalog_theme_action("use", None, builtin=name)
        except ValueError as exc:
            self.notify(str(exc), severity="warning")

    async def catalog_theme_action(self, action: str, entry: dict | None, *, builtin=DEFAULT_TUI_THEME) -> None:
        if action == "preview" and entry:
            self.theme = self.register_catalog_theme(entry)
            return
        entry_id = entry["id"] if entry else None
        await self.request_plugin_ui("PUT", "/v1/catalogs/theme/active", {"entry_id": entry_id})
        self.catalog_active_theme = entry_id
        self.set_ui_theme(self.register_catalog_theme(entry) if entry else builtin)

    async def open_plugin_acceptance(self, namespace: str) -> None:
        try:
            endpoint = f"/v1/catalogs/plugin/seats/{quote(namespace, safe='')}/acceptance"
            result = await self.request_plugin_ui("GET", endpoint)
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return
        async def open_tracked() -> None:
            from ..screens.coordinator import CoordinatorScreen

            work_endpoint = f"/v1/catalogs/plugin/seats/{quote(namespace, safe='')}/worksets"
            try:
                data = await self.request_plugin_ui("GET", work_endpoint)
                self.push_screen(CoordinatorScreen(namespace, work_endpoint, data["tracks"], self.request_plugin_ui))
            except (ValueError, KeyError) as exc:
                self.notify(str(exc), severity="warning")

        self.push_screen(PluginAcceptanceScreen(
            namespace, result["campaigns"], open_tracked if result.get("tracked_work_sets") else None,
        ))
