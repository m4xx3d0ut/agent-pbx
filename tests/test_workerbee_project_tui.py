"""Private TUI and real ASGI route UAT with fixed synthetic peers."""

from copy import deepcopy

from textual.app import App
from textual.widgets import Input, Static

from agent_pbx.ui.screens.workerbee_policy import WorkerBeeSwitchConfirmScreen
from agent_pbx.tui import AgentPBXTUI
from agent_pbx.workerbee_edge_composition import ManagedEdgePeer
from agent_pbx.workerbee_managed_edge import EdgeRefusal
from agent_pbx.workerbee_project_route import project_namespace
from test_workerbee_project_cutover import (
    A,
    B,
    Lab,
    apply,
    expect,
    idle,
    preview,
    route,
    status,
)


def terminal_app(client, monkeypatch):
    app = AgentPBXTUI(server="http://localhost", token="disposable-controller")
    screens, notices, refreshed, requests = [], [], [], []

    async def record(request):
        requests.append((request.method, request.url.path))

    async def refresh(agent_id, **_scope):
        refreshed.append(agent_id)

    client.event_hooks["request"].append(record)
    monkeypatch.setattr(app, "api_client", lambda: client)
    monkeypatch.setattr(app, "push_screen", screens.append)
    monkeypatch.setattr(app, "notify", lambda message, **_kw: notices.append(message))
    monkeypatch.setattr(app, "load_workerbee_status", refresh)
    app.selected_agent_id = "a"
    app.agent_selection_generation = 1
    app.workerbee_status_by_agent = {
        "a": {"selected_runtime": {"project_id": str(A)}, "marker": "a"},
        "b": {"selected_runtime": {"project_id": str(B)}, "marker": "b"},
    }
    return app, screens, notices, refreshed, requests


async def test_rebind_palette_from_latest_keeps_its_review_during_tab_refresh(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AGENT_PBX_HOME", str(tmp_path / "config"))
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, _daemon):
        await lab.register(client, "a")
        app = AgentPBXTUI(server="http://localhost", token="disposable-controller")

        async def offline():
            return None

        monkeypatch.setattr(app, "api_client", lambda: client)
        monkeypatch.setattr(app, "stream_events", offline)
        monkeypatch.setattr(app, "refresh_codex_posture", offline)
        async with app.run_test(size=(185, 50)) as pilot:
            await app.select_agent("a")
            assert app.active_agent_tab == "latest-tab"
            app.palette_workerbee_rebind()
            for _ in range(25):
                await pilot.pause(0.1)
                if isinstance(app.screen, WorkerBeeSwitchConfirmScreen):
                    break
            assert app.active_agent_tab == "workerbee-tab"
            assert isinstance(app.screen, WorkerBeeSwitchConfirmScreen)
            assert app.screen.expected_confirmation() == "rebind a"


async def test_project_switch_review_and_explicit_rebind_use_real_scoped_api(
    tmp_path, monkeypatch
):
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, daemon):
        await lab.register(client, "a")
        await lab.register(client, "b")
        _, old_a = await lab.bind(client, "a", "oss")
        _, old_b = await lab.bind(client, "b", "platform_debug")
        b_service = daemon.state.workerbee_projects.by_id[B]
        b_lease = b_service.gateway._lease_path(old_b["lease"]["lease_id"])
        b_bytes = b_lease.read_bytes()
        app, screens, notices, refreshed, requests = terminal_app(client, monkeypatch)
        restarts = []

        async def restart(agent_id):
            metadata = app.agents[agent_id]["metadata"]
            assert metadata["codex_session_id"] == "reviewed-session"
            binding = await app.prepare_workerbee_gateway_launch(
                agent_id=agent_id,
                project="same-label",
                codex_session_id="reviewed-session",
                profile="observe-local",
                source_root=str(lab.sources["a"]),
            )
            restarts.append((agent_id, binding))
            return True

        monkeypatch.setattr(app, "restart_tmux_codex_session", restart)

        await app.preview_workerbee_switch("platform_debug")
        screen = screens[-1]
        assert (
            screen.action == "project"
            and screen.expected_confirmation() == "switch platform_debug"
        )
        assert screen.transaction["project_id"] == str(A)
        assert screen.transaction["source_revision"] == 1
        await app.apply_workerbee_project_switch(
            screen.transaction, confirmation=screen.expected_confirmation()
        )
        assert refreshed == ["a"] and list(app.workerbee_status_by_agent) == ["b"]
        assert "Rebind the session explicitly" in notices[-1]
        assert restarts == []
        expect(await status(client, old_a, project_namespace(A)), 409)
        a_status = expect(await client.get("/v1/agents/a/workerbee"))[
            "selected_runtime"
        ]
        assert (
            a_status["route_revision"] == 2 and a_status["gateway"]["rebind_required"]
        )
        idle(await status(client, old_b, project_namespace(B)), project_namespace(B))

        expect(
            await client.put(
                "/v2/agents/a/workerbee/access-profile",
                json={"source_mode": "snapshot-import"},
            )
        )
        await app.preview_workerbee_rebind()
        screen = screens[-1]
        assert (
            screen.action == "rebind" and screen.expected_confirmation() == "rebind a"
        )
        assert screen.transaction["source_revision"] == 2
        await app.apply_workerbee_rebind(screen.transaction, confirmation="rebind b")
        assert not restarts
        app.agents["a"] = {"metadata": {"codex_session_id": "stale-session"}}
        daemon.state.store.merge_agent_metadata(
            "a", {"codex_session_id": "reviewed-session"}
        )
        await app.apply_workerbee_rebind(
            screen.transaction, confirmation=screen.expected_confirmation()
        )
        assert [record[0] for record in restarts] == ["a"]
        assert refreshed == ["a", "a"]
        binding = restarts[0][1]
        assert (
            binding["lease"]["project_id"] == str(A)
            and binding["lease"]["route_revision"] == 2
        )
        assert (
            binding["lease"]["backend_instance_id"]
            == old_b["lease"]["backend_instance_id"]
        )
        assert binding["workspace_binding"]["project"] == project_namespace(A)
        a_status = expect(await client.get("/v1/agents/a/workerbee"))[
            "selected_runtime"
        ]
        assert a_status["gateway"]["state"] == "matches_selected"
        assert not a_status["gateway"]["rebind_required"]
        idle(await status(client, binding, project_namespace(A)), project_namespace(A))
        assert b_lease.read_bytes() == b_bytes
        assert ("POST", route(A) + "/apply") in requests
        assert ("POST", "/v1/workerbee/switch/apply") not in requests
        assert ("POST", "/v2/agents/b/workerbee/leases") not in requests
        assert ("GET", "/v2/workerbee/runtime") not in requests


async def test_stale_focus_changed_preview_and_route_denied_before_apply(
    tmp_path, monkeypatch
):
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, _daemon):
        await lab.register(client, "a")
        await lab.register(client, "b")
        app, screens, notices, _refreshed, requests = terminal_app(client, monkeypatch)

        await app.preview_workerbee_switch("platform_debug")
        old = deepcopy(screens[-1].transaction)
        app.selected_agent_id = "b"
        app.agent_selection_generation += 1
        app.selected_agent_id = "a"
        app.agent_selection_generation += 1
        await app.apply_workerbee_project_switch(
            old, confirmation="switch platform_debug"
        )
        assert "focus changed" in notices[-1]

        await app.preview_workerbee_switch("platform_debug")
        invalid = deepcopy(screens[-1].transaction)
        invalid["target_runtime"]["generation"] += 1
        await app.apply_workerbee_project_switch(
            invalid, confirmation="switch platform_debug"
        )
        assert "review is stale" in notices[-1]
        assert ("POST", route(A) + "/apply") not in requests

        old = deepcopy(screens[-1].transaction)
        plan = await preview(client, A, 1, "platform_debug")
        await apply(client, A, plan)
        pre_count = requests.count(("POST", route(A) + "/apply"))
        await app.apply_workerbee_project_switch(
            old, confirmation="switch platform_debug"
        )
        assert "project, revision or peer changed" in notices[-1]
        assert requests.count(("POST", route(A) + "/apply")) == pre_count
        assert ("POST", route(B) + "/apply") not in requests


async def test_lost_source_peer_leaves_other_project_usable_without_fallback(
    tmp_path, monkeypatch
):
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, daemon):
        await lab.register(client, "a")
        await lab.register(client, "b")
        _, old_a = await lab.bind(client, "a", "oss")
        _, old_b = await lab.bind(client, "b", "platform_debug")
        b_service = daemon.state.workerbee_projects.by_id[B]
        b_path = b_service.gateway._lease_path(old_b["lease"]["lease_id"])
        b_bytes = b_path.read_bytes()
        app, screens, notices, refreshed, requests = terminal_app(client, monkeypatch)
        await app.preview_workerbee_switch("platform_debug")
        screen = screens[-1]
        stock_client = ManagedEdgePeer.client

        def fail_oss(peer):
            if peer.identity.backend == "oss":
                raise EdgeRefusal("synthetic source peer loss")
            return stock_client(peer)

        monkeypatch.setattr(ManagedEdgePeer, "client", fail_oss)
        await app.apply_workerbee_project_switch(
            screen.transaction, confirmation=screen.expected_confirmation()
        )
        assert "project switch failed" in notices[-1]
        a = expect(await client.get(route(A)))
        assert a["revision"] == 1 and a["selected"]["backend"] == "oss"
        assert a["admission"]["admission"] == "draining"
        expect(await status(client, old_a, project_namespace(A)), 409)
        idle(await status(client, old_b, project_namespace(B)), project_namespace(B))
        assert b_path.read_bytes() == b_bytes and refreshed == []
        assert "b" in app.workerbee_status_by_agent
        assert ("POST", "/v1/workerbee/switch/apply") not in requests


async def test_api_rebind_expectation_refuses_stale_revision_or_wrong_project(
    tmp_path, monkeypatch
):
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, _daemon):
        await lab.register(client, "a")
        binding, _ = await lab.bind(client, "a", "oss")
        await apply(client, A, await preview(client, A, 1, "platform_debug"))
        verifies = len(lab.wire["verifies"])
        cases = (
            (
                "workspaces",
                {"expected_project_id": str(A), "expected_route_revision": 1},
            ),
            (
                "leases",
                {
                    "expected_project_id": str(A),
                    "expected_route_revision": 1,
                    "workspace_binding_id": binding["binding_id"],
                    "profile": "observe-local",
                },
            ),
            (
                "workspaces",
                {"expected_project_id": str(B), "expected_route_revision": 1},
            ),
        )
        for endpoint, body in cases:
            row = expect(
                await client.post(f"/v2/agents/a/workerbee/{endpoint}", json=body), 409
            )
            assert row["detail"]["code"] == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
        assert len(lab.wire["verifies"]) == verifies


async def test_focus_change_during_rebind_lease_readback_prevents_launch(
    tmp_path, monkeypatch
):
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, _daemon):
        await lab.register(client, "a")
        await lab.bind(client, "a", "oss")
        app, screens, notices, _refreshed, _requests = terminal_app(client, monkeypatch)
        launches = []

        async def move_focus(response):
            if response.request.url.path == "/v2/agents/a/workerbee/leases":
                assert response.status_code == 200
                app.selected_agent_id = "b"
                app.agent_selection_generation += 1

        async def restart(agent_id):
            binding = await app.prepare_workerbee_gateway_launch(
                agent_id=agent_id,
                project="same-label",
                codex_session_id="reviewed-session",
                profile="observe-local",
                source_root=str(lab.sources["a"]),
            )
            launches.append(binding)
            return True

        client.event_hooks["response"].append(move_focus)
        monkeypatch.setattr(app, "restart_tmux_codex_session", restart)
        await app.preview_workerbee_rebind()
        screen = screens[-1]
        await app.apply_workerbee_rebind(
            screen.transaction, confirmation=screen.expected_confirmation()
        )
        assert app.selected_agent_id == "b" and not launches
        assert "Agent focus changed" in notices[-1]


async def test_project_modal_renders_uuid_revision_and_dispatches_exact_rebind():
    rendered = {
        "agent_id": "a",
        "project_id": str(A),
        "source_revision": 7,
        "target": "oss",
        "target_runtime": {
            "backend": "oss",
            "generation": 1,
            "instance_id": "owned-instance",
        },
    }
    called = []

    class ModalApp(App):
        def on_mount(self):
            self.push_screen(
                WorkerBeeSwitchConfirmScreen(transaction=rendered, action="rebind")
            )

        async def apply_workerbee_rebind(self, transaction, *, confirmation):
            called.append((transaction, confirmation))

    app = ModalApp()
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        screen = app.screen
        summary = str(screen.query_one("#workerbee-switch-summary", Static).renderable)
        assert (
            str(A) in summary
            and "route revision 7" in summary
            and "owned-instance" in summary
        )
        field = screen.query_one("#workerbee-switch-confirm", Input)
        assert field.placeholder == "rebind a"
        field.value = "rebind a"
        field.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert called == [(rendered, "rebind a")]
