"""Run the scoped native gateway and both fixed peers over private loopback TLS."""

from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from fastapi.testclient import TestClient
from mcp.types import CallToolResult, Tool
import pytest

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.tui import workerbee_gateway_launch_tools
from agent_pbx.workerbee_managed_edge import (
    CAPABILITIES, EXEC, PROJECT_STATUS, EdgeRefusal, NativeProjectCompletion, NativeProjectScope, now_ms,
)
from agent_pbx.workerbee_project_route import WorkerBeeProjectScope, project_namespace
from test_workerbee_edge_composition import (
    PreparedPeer, gateway, handled, issue, names, refused_tool, register, tool_data,
)
from test_workerbee_edge_composition import edge_ca, qualified  # noqa: F401 - fixture dependencies
from test_workerbee_managed_edge import MCPHandler

BUILD = "workerbee_v1_image_build"
DEPLOY = "workerbee_v1_manifest_deploy_local"
PUBLISH = "workerbee_v1_publish"
PROJECT_ID = UUID(int=42)
PROJECT = project_namespace(PROJECT_ID)


class NativeOwner:
    def __init__(self):
        self.scopes = {}
        self.calls = []
        self.catalogs = {
            "oss": [CAPABILITIES, PROJECT_STATUS, BUILD, DEPLOY, EXEC, PUBLISH],
            "platform_debug": [CAPABILITIES, PROJECT_STATUS, BUILD, DEPLOY, PUBLISH],
        }
        self.fail_after_dispatch = False
        self.foreign_response = False

    def attach(self, monkeypatch):
        monkeypatch.setattr(
            PreparedPeer, "native_project_tools",
            property(lambda peer: NativeHandlers(self, peer.backend)),
            raising=False,
        )

    def bind(self, client, agent, backend, checkout, revision, profile="local-deploy"):
        source_mode = "native-direct" if backend == "oss" else "snapshot-import"
        handled(client.put(f"/v2/agents/{agent}/workerbee/access-profile", json={
            "access_profile": profile, "source_mode": source_mode,
        }))
        binding = handled(client.post(f"/v2/agents/{agent}/workerbee/workspaces", json={
            "source_mode": source_mode,
        }))
        self.scopes[backend] = NativeProjectScope(
            project_id=str(PROJECT_ID), route_revision=revision, project=PROJECT,
            binding_id=binding["binding_id"], path_domain_sha256=binding["path_domain"]["receipt_sha256"],
            checkout=str(checkout), cwd=str(checkout), runtime_workspace=binding["runtime_workspace_path"],
        )
        return handled(issue(client, binding, agent=agent, profile=profile))


class NativeHandlers:
    def __init__(self, owner, backend):
        self.owner = owner
        self.backend = backend

    def catalog(self, scope):
        if self.owner.scopes.get(self.backend) != scope:
            raise EdgeRefusal("fixture scope changed")
        return [
            Tool(name=name, inputSchema={"type": "object", "properties": {
                "project": {"type": "string"},
                **({"namespace": {"type": "string"}} if name == DEPLOY else {}),
            }})
            for name in self.owner.catalogs[self.backend]
        ]

    def prepare(self, scope, tool, arguments, window):
        if tool == BUILD and arguments.get("context") != scope.runtime_workspace:
            raise EdgeRefusal("fixture build context is outside the enrolled workspace")

        def execute():
            self.owner.calls.append((self.backend, scope.route_revision, tool, arguments))
            if self.owner.fail_after_dispatch:
                raise EdgeRefusal("fixture action has no terminal readback")
            data = {"project": scope.project, "backend": self.backend, "tool": tool}
            if tool == CAPABILITIES:
                data["mcp_tools"] = self.owner.catalogs[self.backend]
            if tool == DEPLOY:
                data["ok"] = False
            return NativeProjectCompletion(
                nonce=window.nonce, observed_ms=now_ms(),
                retirement_sha256=sha256(window.nonce.encode()).hexdigest(),
                value=CallToolResult(content=[], structuredContent={
                    "api_version": "workerbee.mcp/v1", "ok": True,
                    "project": "foreign" if self.owner.foreign_response else scope.project, "data": data,
                }),
            )

        return execute


@pytest.mark.parametrize("close_after_effect", [False, True])
def test_native_project_tools_follow_the_selected_peer_in_both_directions(
    tmp_path, qualified, monkeypatch, close_after_effect,
):
    monkeypatch.setattr(MCPHandler, "close_after_native_effect", close_after_effect)
    peer_owner, edge, checkout = qualified
    native = NativeOwner()
    native.attach(monkeypatch)
    monkeypatch.setenv("AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING", "trusted-workbench")
    peer_owner.generations.update(platform_debug=1, oss=2)
    edge = replace(
        edge, manage_default=False,
        oss=replace(edge.oss, native_project_tools="profile", identity=edge.oss.identity.model_copy(update={"generation": 2})),
        platform_debug=replace(
            edge.platform_debug, native_project_tools="profile",
            identity=edge.platform_debug.identity.model_copy(update={"generation": 1}),
        ),
    )
    route = f"/v1/projects/{PROJECT_ID}/workerbee/route"
    agent = "qualified-test"
    app = create_app(ServerConfig(
        db_path=tmp_path / "pbx.sqlite",
        workerbee_managed_edge=edge,
        workerbee_project_scopes=(WorkerBeeProjectScope(PROJECT_ID, checkout, (agent,), "platform_debug"),),
    ))

    def change(client, backend, revision):
        plan = handled(client.post(route + "/preview", json={"backend": backend, "revision": revision}))
        handled(client.post(route + "/apply", json={
            "transaction_id": plan["transaction_id"], "preview_token": plan["preview_token"],
            "revision": revision, "confirm_backend": backend,
        }))

    with TestClient(app) as client:
        register(client, checkout, agent, "snapshot-import", operator=True)
        debug = native.bind(client, agent, "platform_debug", checkout, 1)
        assert BUILD in names(gateway(client, debug))
        assert PUBLISH not in names(gateway(client, debug))
        assert PUBLISH not in tool_data(gateway(client, debug, CAPABILITIES))["mcp_tools"]
        native.calls.clear()
        assert refused_tool(gateway(client, debug, BUILD, {"project": "foreign"}))
        assert refused_tool(gateway(client, debug, BUILD, {"context": "/foreign"}))
        assert native.calls == []
        context = native.scopes["platform_debug"].runtime_workspace
        assert tool_data(gateway(client, debug, BUILD, {"context": context}))["backend"] == "platform_debug"
        assert native.calls == [("platform_debug", 1, BUILD, {"context": context, "project": PROJECT})]

        change(client, "oss", 1)
        assert handled(gateway(client, debug, BUILD), 409)["code"] == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
        app.state.store.merge_agent_metadata(agent, {"operator_authority_profile": "scoped-edit"})
        policy = app.state.workerbee_workspace_policy.resolve_path_domain(agent_id=agent, source_root=checkout)
        app.state.store.merge_agent_metadata(agent, {"workerbee_workspace_policy_digest": policy.policy_digest})
        oss = native.bind(client, agent, "oss", checkout, 2, "trusted-workbench")
        assert {BUILD, DEPLOY, EXEC} <= names(gateway(client, oss))
        deployment = handled(gateway(client, oss, DEPLOY))["result"]
        assert deployment["structuredContent"]["data"]["backend"] == "oss"
        assert deployment["isError"] is True
        assert native.calls[-1] == ("oss", 2, DEPLOY, {"project": PROJECT, "namespace": PROJECT})
        assert tool_data(gateway(client, oss, EXEC))["backend"] == "oss"

        change(client, "platform_debug", 2)
        assert handled(gateway(client, oss, DEPLOY), 409)["code"] == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
        debug_again = native.bind(client, agent, "platform_debug", checkout, 3)
        assert BUILD in names(gateway(client, debug_again))
        assert refused_tool(gateway(client, debug_again, DEPLOY, {"namespace": "foreign"}))
        app.state.store.merge_agent_metadata(agent, {"workerbee_mcp_profile": "observe-local"})
        assert refused_tool(gateway(client, debug_again, DEPLOY))
        assert len(native.calls) == 3


@pytest.mark.parametrize("unsettled", ["owner-error", "foreign-response"])
def test_native_full_catalog_is_held_by_the_lease_and_current_profile(
    tmp_path, qualified, monkeypatch, unsettled,
):
    _, edge, checkout = qualified
    native = NativeOwner()
    native.attach(monkeypatch)
    monkeypatch.setenv("AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING", "trusted-workbench")
    edge = replace(edge, manage_default=False, oss=replace(edge.oss, native_project_tools="full"))
    agent = "qualified-test"
    app = create_app(ServerConfig(
        db_path=tmp_path / "pbx.sqlite",
        workerbee_managed_edge=edge,
        workerbee_project_scopes=(WorkerBeeProjectScope(PROJECT_ID, checkout, (agent,), "oss"),),
    ))
    with TestClient(app) as client:
        register(client, checkout, agent, "native-direct", operator=True)
        app.state.store.merge_agent_metadata(agent, {"operator_authority_profile": "scoped-edit"})
        policy = app.state.workerbee_workspace_policy.resolve_path_domain(agent_id=agent, source_root=checkout)
        app.state.store.merge_agent_metadata(agent, {"workerbee_workspace_policy_digest": policy.policy_digest})
        lease = native.bind(client, agent, "oss", checkout, 1, "trusted-workbench")
        expected = set(native.catalogs["oss"]) - {PUBLISH}
        assert names(gateway(client, lease)) == expected
        assert set(workerbee_gateway_launch_tools(lease)) == expected
        assert refused_tool(gateway(client, lease, PUBLISH))
        native.catalogs["oss"].append("workerbee_v1_fixture_new")
        assert "workerbee_v1_fixture_new" not in names(gateway(client, lease))
        assert refused_tool(gateway(client, lease, "workerbee_v1_fixture_new"))

        native.fail_after_dispatch = unsettled == "owner-error"
        native.foreign_response = unsettled == "foreign-response"
        assert refused_tool(gateway(client, lease, DEPLOY))
        scoped = app.state.workerbee_projects.by_id[PROJECT_ID]
        assert scoped.cutover.posture()["admission"] == "recovery_required"
        assert app.state.workerbee_runtime.cutover.posture()["admission"] == "open"
        assert len(native.calls) == 1


def test_native_review_profile_cannot_inherit_full_operator_tools(tmp_path, qualified, monkeypatch):
    _, edge, checkout = qualified
    native = NativeOwner()
    native.attach(monkeypatch)
    monkeypatch.setenv("AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING", "trusted-workbench")
    edge = replace(edge, manage_default=False, oss=replace(edge.oss, native_project_tools="full"))
    agent = "qualified-test"
    app = create_app(ServerConfig(
        db_path=tmp_path / "pbx.sqlite",
        workerbee_managed_edge=edge,
        workerbee_project_scopes=(WorkerBeeProjectScope(PROJECT_ID, checkout, (agent,), "oss"),),
    ))
    with TestClient(app) as client:
        register(client, checkout, agent, "native-direct")
        lease = native.bind(client, agent, "oss", checkout, 1, "observe-local")
        assert names(gateway(client, lease)) == {CAPABILITIES, PROJECT_STATUS}
        assert refused_tool(gateway(client, lease, PUBLISH))
        assert native.calls == []
