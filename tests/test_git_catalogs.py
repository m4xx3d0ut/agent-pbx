import hashlib
import json
import os
import subprocess

import pytest
from textual.app import App
from textual.widgets import Button, DataTable, Input, Static

from agent_pbx.agent_plugins.catalogs import Catalogs, GitSnapshot, PALETTE, repository_url
from agent_pbx.agent_plugins.repository import PluginConflict
from agent_pbx.agent_plugins.packages import inspect_wheel
from agent_pbx.agent_plugins.service import PluginService
from agent_pbx.store import Store
from agent_pbx.ui.screens.git_catalog import GitCatalogScreen, PluginAcceptanceScreen
from test_agent_plugins import NOW, PROVIDER, WHEEL, provenance, wheel_data
from test_plugin_seats import enrolled, map_fixture


def git(path, *args):
    return subprocess.check_output(["/usr/bin/git", "-C", str(path), *args]).strip().decode()


@pytest.fixture
def remotes(tmp_path, monkeypatch):
    sources = {}
    execute = GitSnapshot.git

    def snapshot(self, *args):
        if args[0] == "fetch":
            return subprocess.check_output([
                "/usr/bin/git", "-C", str(self.root), *args[:-2], sources[args[-2]].as_uri(), args[-1],
            ])
        return execute(self, *args)

    monkeypatch.setattr(GitSnapshot, "git", snapshot)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def create(name, files):
        root = tmp_path / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        for path, data in files.items():
            destination = root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "add", "--", ".")
        git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "-qm", "Seed fixture")
        url = f"https://gitea.example.test/fixtures/{name}.git"
        sources[url] = root
        return url, git(root, "rev-parse", "HEAD"), root

    return create


def manifest(kind, entries):
    return json.dumps({"schema": f"agent-pbx.{kind}-catalog/v1", "entries": entries}).encode()


def test_git_catalog_uses_main_when_server_has_no_head(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog.git"
    catalog.mkdir()
    git(catalog, "init", "-q", "-b", "main")
    (catalog / "catalog.json").write_bytes(manifest("theme", []))
    git(catalog, "add", "catalog.json")
    git(catalog, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "Catalog")
    commit = git(catalog, "rev-parse", "HEAD")
    git(catalog, "symbolic-ref", "HEAD", "refs/heads/unpublished-default")
    url = "https://gitea.example.test/fixtures/catalog.git"
    run = subprocess.run
    fetches = []

    def fixture_transport(argv, *args, **kwargs):
        if len(argv) > 3 and argv[-2] == url:
            fetches.append(argv[-1])
            argv = [argv[0], "-c", "protocol.file.allow=always", *argv[1:-2], catalog.as_uri(), argv[-1]]
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fixture_transport)
    target = tmp_path / "snapshot"
    target.mkdir()
    snapshot = GitSnapshot(target, url, "HEAD")
    assert snapshot.commit == commit
    assert fetches == ["HEAD", "refs/heads/main"]
    assert snapshot.blob("catalog.json", 96000) == manifest("theme", [])

    tagged_target = tmp_path / "tagged-snapshot"
    tagged_target.mkdir()
    with pytest.raises(PluginConflict, match="Git catalog fetch failed"):
        GitSnapshot(tagged_target, url, "refs/tags/missing", expected=commit)
    assert fetches[-1] == "refs/tags/missing"


def test_theme_catalog_retains_selected_palette_and_guards_uninstall(tmp_path, remotes):
    palette = json.dumps({"dark": True, "palette": dict.fromkeys(PALETTE, "#ab1234")}).encode()
    item = {"id": "test-rose", "name": "Test Rose", "description": "Warm theme",
            "file": "themes/rose.json", "sha256": hashlib.sha256(palette).hexdigest()}
    url, commit, _ = remotes("theme", {"catalog.json": manifest("theme", [item]), item["file"]: palette})
    other, _, _ = remotes("other", {"catalog.json": manifest("theme", [])})
    db = tmp_path / "state.sqlite"
    manager = Catalogs(db)
    assert manager.refresh("theme", url, add=True)[0]["commit_id"] == commit
    assert len(manager.refresh("theme", other, add=True)) == 2
    manager.install_theme(url, commit, item["id"])
    manager.select_theme(item["id"])
    restarted = Catalogs(db)
    assert restarted.themes()["active"] == item["id"]
    with pytest.raises(PluginConflict, match="active theme"):
        restarted.uninstall_theme(item["id"], item["sha256"])
    restarted.remove("theme", url)
    assert restarted.themes()["installed"][0]["theme"]["dark"] is True
    restarted.select_theme(None)
    assert restarted.uninstall_theme(item["id"], item["sha256"])["installed"] == []
    assert [row["url"] for row in restarted.list("theme")] == [other]


def test_plugin_catalog_pins_external_tag_after_review(tmp_path, remotes):
    raw = wheel_data()
    wheel = "dist/" + WHEEL
    source, commit, repo = remotes("package", {wheel: raw})
    git(repo, "tag", "v0.1")
    entry = {
        "id": "test.probe", "name": "Probe", "description": "Test plugin", "host": ">=2.9.0.dev0,<3",
        "source": {"url": source, "tag": "v0.1", "commit": commit},
        "wheel": {"file": wheel, "sha256": hashlib.sha256(raw).hexdigest(),
                  "executor": "e" * 64, "dependencies": "d" * 64},
    }
    url, index, _ = remotes("plugins", {"catalog.json": manifest("plugin", [entry])})
    db = tmp_path / "state.sqlite"
    Store(db).init()
    service = PluginService(db, enabled=True, clock=lambda: NOW)
    manager = Catalogs(db)
    assert manager.refresh("plugin", url, add=True)[0]["entries"][0]["compatible"]
    staged = manager.stage_plugin(service, url, index, "test.probe")
    assert staged["capabilities"] == [PROVIDER]
    assert service.repository.installed_packages() == []
    service.repository.activate("test.probe", staged["artifact"], expected=None,
                                reviewed_capabilities=[PROVIDER], now=NOW)
    assert service.repository.installed_packages()[0]["plugin_id"] == "test.probe"
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "commit", "--allow-empty", "-qm", "Move tag")
    git(repo, "tag", "-f", "v0.1")
    with pytest.raises(PluginConflict, match="reviewed commit"):
        manager.stage_plugin(service, url, index, "test.probe")
    with pytest.raises(ValueError, match="URL"):
        repository_url("ext::example.git")


def test_plugin_purge_requires_off_and_retires_exact_thread(enrolled, monkeypatch):
    seats, store, enrollment, _ = enrolled
    rollout = next((store.path.parent / "home/sessions").glob("*.jsonl"))
    seat = seats.begin("probe", True)
    with pytest.raises(PluginConflict, match="Turn the plugin Off"):
        seats.uninstall(enrollment.plugin_id, enrollment.artifact)
    with store.connect() as db:
        db.execute("UPDATE plugin_managed_seats SET state='off' WHERE agent_id=?", (seat["agent_id"],))
        db.execute("UPDATE agents SET dismissed_at=NULL WHERE agent_id=?", (seat["agent_id"],))
    assert store.list_agents(include_hidden=True) == []
    assert store.unhide_agent(seat["agent_id"]) is None
    assert seats.uninstall(enrollment.plugin_id, enrollment.artifact)
    assert not rollout.exists()
    assert seats.list() == []
    assert store.list_agents() == []
    assert store.list_agents(include_hidden=True) == []
    assert store.unhide_agent(seat["agent_id"]) is None
    assert store.get_agent(seat["agent_id"])["dismissed_at"] is not None

    service = PluginService(store.path, enabled=True, clock=lambda: NOW)
    artifact = service.stage_wheel(store.path.parent / WHEEL, provenance())
    service.repository.activate(enrollment.plugin_id, artifact, expected=None, reviewed_capabilities=[PROVIDER], now=NOW)
    rollout.write_text(json.dumps({
        "type": "session_meta", "payload": {"id": enrollment.codex_session_id, "cwd": enrollment.workspace},
    }) + "\n")
    seats.enroll(enrollment)
    assert store.list_agents(include_hidden=True) == []
    starting = seats.begin("probe", True)
    map_fixture(store, starting, enrollment)
    monkeypatch.setattr(seats.lifecycle, "_assess_mapping", lambda _: {"state": "ready"})
    seats.finish("probe", starting["transition_id"])
    assert [row["agent_id"] for row in store.list_agents()] == [seat["agent_id"]]


def test_catalog_switch_preserves_off_seat_and_discards_stale_review(enrolled):
    seats, store, enrollment, _ = enrolled
    repo = seats.repository
    raw = (store.path.parent / WHEEL).read_bytes()
    wheel = inspect_wheel(raw, WHEEL)
    staged = repo.stage(wheel, {
        "kind": "wheel", "origin": "https://example.test/demo.git",
        "source_sha256": wheel.wheel_sha256, "executor_sha256": "e" * 64, "dependency_sha256": "d" * 64,
        "commit": "b" * 40, "catalog": {"url": "https://example.test/catalog.git", "commit": "c" * 40,
                                         "tag": "v0.1.0"},
    }, now=NOW)
    old, = seats.list()
    with pytest.raises(PluginConflict, match="source switch"):
        repo.activate("test.probe", staged, expected=enrollment.artifact, reviewed_capabilities=[PROVIDER], now=NOW)
    with pytest.raises(PluginConflict, match="identity changed"):
        repo.activate("test.probe", staged, expected=None, reviewed_capabilities=[PROVIDER],
                      reviewed_managed_capabilities=["project_workspace"], now=NOW)
    repo.activate("test.probe", staged, expected=enrollment.artifact, reviewed_capabilities=[PROVIDER],
                  reviewed_managed_capabilities=["project_workspace"], now=NOW)
    current, = seats.list()
    assert current["artifact"] == staged and current["state"] == "off"
    assert (current["agent_id"], current["codex_session_id"]) == (old["agent_id"], old["codex_session_id"])


@pytest.mark.asyncio
async def test_textual_catalog_renders_installed_and_available_and_acceptance():
    class Fixture(App):
        pass

    async def request(*_args):
        raise AssertionError("Opening the catalog should use its loaded roster")

    catalog = {
        "repositories": [{"url": "https://gitea.example.test/fixtures/plugins.git",
                          "commit_id": "a" * 40, "error": None, "entries": [
                              {"id": "test.rosie", "name": "Rosie"},
                              {"id": "test.apbx", "name": "Apbx"},
                          ]}],
        "installed": [{"id": "test.rosie"}],
        "seats": [{"plugin_id": "test.rosie", "state": "on", "workspace": "/fixture/rosie",
                   "codex_session_id": "fixture-retained-thread"}],
    }
    async def toggle(*_args):
        raise AssertionError("Opening the catalog should leave the seat unchanged")

    app = Fixture()
    async with app.run_test(size=(110, 35)) as pilot:
        screen = GitCatalogScreen("plugin", catalog, request, seat_action=toggle)
        await app.push_screen(screen)
        table = screen.query_one("#catalog-items", DataTable)
        assert [table.get_row_at(i)[:2] for i in range(table.row_count)] == [["Rosie", "On"], ["Apbx", "Available"]]
        assert not screen.query_one("#create-seat", Button).display
        assert not screen.query_one("#use-existing", Button).display
        assert screen.query_one("#off", Button).display
        assert not screen.query_one("#on", Button).display
        assert not screen.query_one("#uninstall", Button).display
        assert "Off stops the agent and keeps" in str(screen.query_one("#catalog-seat-details", Static).renderable)
        assert screen.query_one("#catalog-thread", Input).value == ""
        await pilot.press("escape")
        await app.push_screen(PluginAcceptanceScreen("apbx", []))
        await pilot.click("#acceptance-close")


@pytest.mark.asyncio
async def test_catalog_creates_an_owner_local_seat_without_manual_fields():
    installed = {
        "id": "test.apbx", "artifact": "a" * 64, "version": "0.1.0",
        "manifest": {"display": {"name": "Apbx"}, "managed_agent": {"workspace_kind": "owner-local"}},
    }
    roster = {"repositories": [], "installed": [installed], "seats": []}
    enrolled_seat = {"plugin_id": "test.apbx", "namespace": "apbx", "state": "off", "workspace": "/fixture/created",
                     "codex_session_id": "fixture-new-thread"}
    calls = []

    async def request(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST":
            assert body == {"plugin_id": "test.apbx", "artifact": "a" * 64}
            roster["seats"].append(enrolled_seat)
            return enrolled_seat
        return roster

    async def toggle(namespace, enabled):
        assert namespace == "apbx"
        if not enabled and enrolled_seat["state"] == "on":
            enrolled_seat["state"] = "stopping"
            raise ValueError("Stop is pending.")
        enrolled_seat["state"] = "on" if enabled else "off"

    app = App()
    async with app.run_test(size=(80, 24)) as pilot:
        screen = GitCatalogScreen("plugin", roster, request, seat_action=toggle)
        await app.push_screen(screen)
        assert screen.query_one("#create-seat", Button).display
        assert screen.query_one("#use-existing", Button).display
        assert not screen.query_one("#on", Button).display
        assert await pilot.click("#use-existing")
        assert screen.query_one("#catalog-existing-seat").display
        assert not screen.query_one("#catalog-workspace", Input).value
        assert await pilot.click("#create-seat")
        assert calls[0][0:2] == ("POST", "/v1/plugins/seats/provision")
        assert not screen.query_one("#create-seat", Button).display
        assert not screen.query_one("#use-existing", Button).display
        assert screen.items[screen.entry_key][3] == enrolled_seat
        assert await pilot.click("#on")
        assert not screen.query_one("#on", Button).display
        assert await pilot.click("#off")
        assert str(screen.query_one("#off", Button).label) == "Retry Off"
        assert not screen.query_one("#verify", Button).display
        assert not screen.query_one("#uninstall", Button).display
        await pilot.pause(0.25)
        assert await pilot.click("#off")
        assert screen.query_one("#on", Button).display
        assert screen.query_one("#uninstall", Button).display


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_present,stop_succeeds", [(True, False), (True, True), (False, False)])
async def test_retry_off_finishes_only_after_the_runtime_is_gone(monkeypatch, runtime_present, stop_succeeds):
    from unittest.mock import AsyncMock

    from agent_pbx.tui import AgentPBXTUI

    app = AgentPBXTUI(server="http://127.0.0.1:8765")
    agent = {"agent_id": "codex-plugin-apbx"}
    seat = {
        "state": "stopping", "agent_id": agent["agent_id"], "agent": agent,
        "transition_id": "pending-off", "runtime_present": runtime_present,
    }
    request = AsyncMock(side_effect=[seat, {"state": "off"}])
    stop = AsyncMock(return_value=stop_succeeds)
    refresh = AsyncMock()
    monkeypatch.setattr(app, "request_plugin_ui", request)
    monkeypatch.setattr(app, "stop_selected_operator", stop)
    monkeypatch.setattr(app, "refresh_agents", refresh)

    if runtime_present and not stop_succeeds:
        with pytest.raises(ValueError, match="Retry Off"):
            await app.toggle_plugin_seat("apbx", False)
        request.assert_awaited_once_with("POST", "/v1/plugins/seats/apbx/transition", {"enabled": False})
    else:
        request_args = ("POST", "/v1/plugins/seats/apbx/finish", {"transition_id": "pending-off"})
        await app.toggle_plugin_seat("apbx", False)
        request.assert_awaited_with(*request_args)
    assert stop.await_count == int(runtime_present)
    refresh.assert_awaited_once()
    assert app.ordered_agents() == []


@pytest.mark.asyncio
async def test_plugin_stop_detaches_a_view_only_surface_before_graceful_exit(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from agent_pbx import tui

    app = tui.AgentPBXTUI(server="http://127.0.0.1:8765")
    agent_id = "codex-plugin-apbx"
    app.agents[agent_id] = {"agent_id": agent_id, "metadata": {"launched_by": "agent-pbx-tui"}}
    app.embedded_terminal_agent_id = agent_id
    app.embedded_terminal_target = "stale-view:%1"
    mapping = {"pane_id": "%2", "writer_lease_active": False}
    detach = AsyncMock()
    prepare = AsyncMock(return_value={
        "transaction_id": "stop-apbx", "mapping": mapping, "requires_pane_stop": True,
    })
    finalize = AsyncMock(return_value={"agent": {"status": "canceled"}})
    target = SimpleNamespace(pane_id="%2", runtime_kwargs={"socket_path": "/run/fixture.sock"})
    send = Mock()
    monkeypatch.setattr(app, "fetch_tmux_runtime_mapping_for_stop", AsyncMock(return_value=mapping))
    monkeypatch.setattr(app, "detach_embedded_tmux_terminal", detach)
    monkeypatch.setattr(app, "prepare_managed_operator_stop", prepare)
    monkeypatch.setattr(app, "managed_tmux_lifecycle_target", AsyncMock(return_value=target))
    monkeypatch.setattr(app, "finalize_managed_operator_stop", finalize)
    monkeypatch.setattr(app, "save_settings", Mock())
    monkeypatch.setattr(tui, "classify_codex_terminal_capture", lambda _: SimpleNamespace(ready=True))
    monkeypatch.setattr(tui.tmux_support, "capture_pane", Mock())
    monkeypatch.setattr(tui.tmux_support, "send_text", send)
    monkeypatch.setattr(tui.tmux_support, "pane_is_live", lambda *a, **kw: False)

    app.visible_idle_draft_possible = True
    assert not await app.stop_selected_operator(agent_id=agent_id, graceful=True)
    detach.assert_not_awaited()
    prepare.assert_not_awaited()
    send.assert_not_called()
    app.visible_idle_draft_possible = False
    assert await app.stop_selected_operator(agent_id=agent_id, graceful=True)
    detach.assert_awaited_once_with(release_lease=False)
    finalize.assert_awaited_once_with(agent_id, "stop-apbx")
    assert send.call_args.args == ("%2", "/exit")
    assert "status" not in app.agents[agent_id]


@pytest.mark.asyncio
async def test_plugins_button_and_palette_open_same_catalog(tmp_path, monkeypatch):
    import httpx
    from textual.widgets import Button

    from agent_pbx.api import create_app
    from agent_pbx.config import ServerConfig
    from agent_pbx.tui import AgentPBXTUI
    from agent_pbx.ui.screens.git_catalog import GitCatalogScreen

    monkeypatch.setenv("AGENT_PBX_AGENT_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_TUI_SETTINGS_FILE", str(tmp_path / "tui.json"))
    daemon = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite", token="fixture", agent_plugins_enabled=True))

    class CatalogTUI(AgentPBXTUI):
        async def on_mount(self):
            pass

    app = CatalogTUI(server="http://127.0.0.1:8765", token="fixture", tmux_direct=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=daemon, client=("127.0.0.1", 1)), base_url=app.server, trust_env=False,
    ) as client:
        monkeypatch.setattr(app, "api_client", lambda: client)
        async with app.run_test(size=(148, 46)) as pilot:
            app.query_one("#show-plugin-agents", Button).press()
            await pilot.pause()
            assert isinstance(app.screen, GitCatalogScreen)
            await pilot.press("escape")
            app.palette_plugins()
            await pilot.pause()
            assert isinstance(app.screen, GitCatalogScreen)


@pytest.mark.asyncio
async def test_native_theme_catalog_uses_active_selection_and_previews(tmp_path, remotes, monkeypatch):
    import httpx

    from agent_pbx.api import create_app
    from agent_pbx.config import ServerConfig
    from agent_pbx.tui import AgentPBXTUI

    for name in os.environ.copy():
        if name.startswith(("AGENT_PBX_", "WORKERBEE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AGENT_PBX_AGENT_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_NO_CONFIG", "1")
    palette = json.dumps({"dark": False, "palette": dict.fromkeys(PALETTE, "#ad6666")}).encode()
    theme = {"id": "rose-light", "name": "Rose Light", "description": "Warm theme",
             "file": "rose.json", "sha256": hashlib.sha256(palette).hexdigest()}
    url, _, _ = remotes("theme-native", {"catalog.json": manifest("theme", [theme]), "rose.json": palette})
    daemon = create_app(ServerConfig(db_path=tmp_path / "native.sqlite", token="fixture", agent_plugins_enabled=True))

    class QuietTUI(AgentPBXTUI):
        async def on_mount(self):
            pass

    ui = QuietTUI(server="http://127.0.0.1:8755", token="fixture", tmux_direct=False,
                  settings_file=tmp_path / "tui.json")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=daemon, client=("127.0.0.1", 1)), base_url=ui.server,
    ) as client:
        assert (await client.get("/v1/catalogs/theme")).status_code == 401
        monkeypatch.setattr(ui, "api_client", lambda: client)
        async with ui.run_test(size=(138, 43)) as pilot:
            original = ui.theme
            await ui._catalog_controller.open_theme_manager()
            await pilot.pause()
            screen = ui.screen
            assert isinstance(screen, GitCatalogScreen)
            assert "Add a theme repository" in str(screen.query_one("#catalog-theme-details", Static).renderable)
            assert not screen.query_one("#install", Button).display
            screen.query_one("#catalog-url", Input).value = url
            assert await pilot.click("#add")
            for _ in range(30):
                if screen.query_one("#install", Button).display:
                    break
                await pilot.pause(0.05)
            assert screen.query_one("#install", Button).display, str(screen.query_one("#catalog-review", Static).renderable)
            await screen.change("preview")
            assert ui.theme == "catalog-rose-light" and ui.ui_theme == original
            await screen.change("install")
            await screen.change("use")
            assert ui.ui_theme == "catalog-rose-light"
            assert not screen.query_one("#uninstall", Button).display
            with pytest.raises(ValueError, match="different theme"):
                await screen.change("uninstall")
            await screen.change("builtin")
            assert "again" in await screen.change("uninstall")
            await screen.change("uninstall")
            assert (await ui.request_plugin_ui("GET", "/v1/catalogs/theme"))["installed"] == []


@pytest.mark.asyncio
async def test_browser_store_real_catalog_install_uninstall(tmp_path, remotes, monkeypatch):
    import httpx
    from agent_pbx.api import create_app
    from agent_pbx.config import ServerConfig

    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    raw = wheel_data()
    wheel = "dist/" + WHEEL
    source, commit, repo = remotes("store-package", {wheel: raw, "README.md": b"# Probe\n\nA repository-specific introduction.\n\n## Install\nIgnored installation instructions.\n"})
    git(repo, "tag", "v0.1")
    icon = b"\x89PNG\r\n\x1a\nfixture"
    entry = {
        "id": "test.probe", "name": "Probe", "description": "Test plugin",
        "full_description": "Long description.\nSecond paragraph.",
        "icon": {"file": "icon.png", "sha256": hashlib.sha256(icon).hexdigest()},
        "host": ">=2.9.0.dev0,<3",
        "source": {"url": source, "tag": "v0.1", "commit": commit},
        "wheel": {"file": wheel, "sha256": hashlib.sha256(raw).hexdigest(),
                  "executor": "e" * 64, "dependencies": "d" * 64},
    }
    url, index, _ = remotes("store-catalog", {"catalog.json": manifest("plugin", [entry]), "icon.png": icon})
    app = create_app(ServerConfig(db_path=tmp_path / "store.sqlite", token="fixture", agent_plugins_enabled=True),
                     plugin_daemon_owner=True)
    owner = {"Authorization": "Bearer fixture"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                                 base_url="http://127.0.0.1") as client:
        page = await client.get("/plugin-store/")
        assert page.status_code == 200 and "Plugin Store" in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert (await client.get("/plugin-store/store.js")).status_code == 200
        logo = await client.get("/plugin-store/cm-logo.webp")
        assert logo.status_code == 200 and logo.content.startswith(b"RIFF")
        assert "cm-logo.webp" in page.text
        assert (await client.post("/v1/catalogs/plugin/store-session")).status_code == 401
        assert (await client.get("/plugin-store/api/roster")).status_code == 401
        assert (await client.post("/v1/catalogs/plugin/repositories", headers=owner, json={"url": url})).status_code == 200
        launch = await client.post("/v1/catalogs/plugin/store-session", headers=owner)
        assert launch.status_code == 200
        key = launch.json()["path"].split("#")[1]
        browser = {"X-APBX-Store-Session": key}
        assert key != "fixture"
        assert (await client.get("/v1/agents", headers=browser)).status_code == 401
        assert (await client.get("/plugin-store/api/roster", headers=browser | {"Origin": "https://example.test"})).status_code == 403
        assert (await client.get("/plugin-store/api/roster", headers=browser | {"X-Forwarded-For": "127.0.0.1"})).status_code == 403
        roster = (await client.get("/plugin-store/api/roster", headers=browser)).json()
        discovered = roster["repositories"][0]["entries"][0]
        assert discovered["full_description"] == entry["full_description"]
        assert discovered["icon_data"].startswith("data:image/png;base64,")
        description = await client.post("/plugin-store/api/description", headers=browser, json={
            "url": url, "commit": index, "entry_id": entry["id"],
        })
        assert description.status_code == 200, description.text
        assert description.json() == {"repository_description": "", "readme_description": "A repository-specific introduction."}
        assert (await client.post("/plugin-store/api/description", headers=browser, json={
            "url": url, "commit": "a" * 40, "entry_id": entry["id"],
        })).status_code == 409
        result = await client.post("/plugin-store/api/review", headers=browser, json={
            "url": url, "commit": index, "entry_id": entry["id"],
        })
        assert result.status_code == 200, result.text
        reviewed = result.json()
        approval = {"plugin_id": entry["id"], "artifact": reviewed["artifact"], "expected": None,
                    "reviewed_capabilities": reviewed["capabilities"],
                    "reviewed_managed_capabilities": reviewed["managed_capabilities"]}
        assert (await client.get("/plugin-store/api/roster", headers=browser)).json()["installed"] == []
        result = await client.post("/plugin-store/api/install", headers=browser, json=approval)
        assert result.status_code == 200, result.text
        assert result.json()["installed"][0]["id"] == entry["id"]
        tui = await client.get("/v1/catalogs/plugin", headers=owner)
        assert tui.json()["installed"] == result.json()["installed"]
        removal = {"plugin_id": entry["id"], "expected": reviewed["artifact"], "confirm": entry["id"]}
        assert (await client.post("/plugin-store/api/uninstall", headers=browser,
                                  json=removal | {"confirm": "wrong"})).status_code == 422
        result = await client.post("/plugin-store/api/uninstall", headers=browser, json=removal)
        assert result.status_code == 200, result.text
        assert result.json()["installed"] == []
