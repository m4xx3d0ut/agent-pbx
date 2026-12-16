from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from agent_pbx.agent_messaging import AgentMessagingService
from agent_pbx.agent_plugins import contracts
from agent_pbx.agent_plugins.continuations import Thread
from agent_pbx.agent_plugins.repository import PluginConflict
from agent_pbx.agent_plugins.seats import PluginSeats, SeatEnrollment
from agent_pbx.agent_plugins.service import PluginService
from agent_pbx.agent_plugins.workspaces import PluginWorkspaces, WorkspaceGrant
from agent_pbx.store import Store
from agent_pbx.agent_plugins.provisioning import PluginSeatProvisioner
from agent_pbx.workerbee_access import WorkerBeeAccessPolicyService
from agent_pbx.workerbee_gateway import WorkerBeeGatewayError
from agent_pbx.workerbee_managed_edge import PROJECT_STATUS
from agent_pbx.workerbee_policy import WorkerBeeWorkspacePolicyService
from agent_pbx.workerbee_project_route import WorkerBeeProjectScope
from agent_pbx.workerbee_project_service import WorkerBeeProjectService
from agent_pbx.workerbee_projection import (
    WorkerBeeBindingProjectionService, reconcile_workerbee_gateway_startup,
)
from test_agent_plugins import MANIFEST, NOW, PROVIDER, WHEEL, provenance, wheel_data
from test_workerbee_gateway import git_repo
from test_workerbee_project_routes import fixed_config


@pytest.fixture
def enrolled(tmp_path, monkeypatch):
    codex_home = tmp_path / "home"
    sessions = codex_home / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    workspace = tmp_path / "coordination"
    workspace.mkdir(mode=0o700)
    thread = str(uuid4())
    rollout = sessions / f"rollout-fixture-{thread}.jsonl"
    rollout.write_text(json.dumps({
        "type": "session_meta", "payload": {"id": thread, "cwd": str(workspace)},
    }) + "\n")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    service = PluginService(store.path, enabled=True, clock=lambda: NOW)
    path = tmp_path / WHEEL
    path.write_bytes(wheel_data(manifest=MANIFEST | {"help": {
        "summary": "Review fixture coordination.",
        "examples": [{"prompt": "Show the ready checks.", "description": "Read the fixture status."}],
    }, "managed_agent": {
        "api_version": contracts.MANAGED_AGENT_VERSION, "namespace": "probe",
        "workspace_kind": "owner-local", "capabilities": ["project_workspace"],
        "commands": [{"name": "status", "view": "status", "description": "Fixture status"}],
    }}))
    artifact = service.stage_wheel(path, provenance())
    service.repository.activate("test.probe", artifact, expected=None, reviewed_capabilities=[PROVIDER], now=NOW)
    seats = PluginSeats(store, service.repository)
    monkeypatch.setattr(seats, "_runtime_idle", lambda _mapping: True)
    enrollment = SeatEnrollment("test.probe", artifact, str(workspace), thread)
    assert seats.enroll(enrollment)["state"] == "off"
    assert seats.scope_artifact(agent_id="codex-plugin-probe", thread=enrollment.codex_session_id) is None
    messages = AgentMessagingService(store, tmp_path / "messages.sqlite", orchestrator="", audience="fixture")
    messages.seat_credentials_admitted = seats.credentials_admitted
    return seats, store, enrollment, messages


def map_fixture(store, seat, enrollment, pane="%1"):
    return store.upsert_tmux_runtime_mapping(
        entity_id=seat["agent_id"], server_mode="dedicated", server_id="fixture",
        socket_path="/run/fixture", session_name="plugin-probe", pane_id=pane,
        pane_pid=50000, process_start_ticks=10, codex_session_id=enrollment.codex_session_id,
        cwd=enrollment.workspace, state="ready",
    )


@pytest.mark.asyncio
async def test_fresh_seat_setup_recovers_a_saved_thread_after_lost_reply(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    service = PluginService(store.path, enabled=True, clock=lambda: NOW)
    path = tmp_path / WHEEL
    path.write_bytes(wheel_data(manifest=MANIFEST | {"managed_agent": {
        "api_version": contracts.MANAGED_AGENT_VERSION, "namespace": "probe",
        "workspace_kind": "owner-local", "capabilities": [], "commands": [],
    }}, extra={"pbx_probe/persona.md": b"# Owner-local fixture persona\n"}))
    artifact = service.stage_wheel(path, provenance())
    service.repository.activate("test.probe", artifact, expected=None, reviewed_capabilities=[PROVIDER], now=NOW)
    seats = PluginSeats(store, service.repository)
    provisioner = PluginSeatProvisioner(seats, service.root, "codex-fixture")
    thread = str(uuid4())
    calls = []
    work = None

    class CodexFixture:
        def __init__(self, *_args, **_kwargs):
            pass

        async def start(self):
            pass

        async def close(self):
            pass

        async def request(self, method, payload):
            nonlocal work
            calls.append(method)
            if method == "thread/list":
                return {"data": [], "nextCursor": None}
            if method == "thread/start":
                assert payload["sandbox"] == "read-only" and payload["approvalPolicy"] == "never"
                work = payload["cwd"]
                return {"thread": {"id": thread, "cwd": work}}
            assert method == "thread/name/set"
            (sessions / f"rollout-2026-12-15T00-00-00-{thread}.jsonl").write_text(json.dumps({
                "type": "session_meta", "payload": {"id": thread, "cwd": work},
            }) + "\n")
            raise ConnectionError("fixture reply lost after the rollout was saved")

    provisioner.client_factory = CodexFixture
    with pytest.raises(PluginConflict, match="Retry Create seat"):
        await provisioner.create("test.probe", artifact)
    assert seats.list() == []
    resumed = await provisioner.create("test.probe", artifact)
    assert resumed["state"] == "off"
    assert (resumed["workspace"], resumed["codex_session_id"]) == (work, thread)
    assert (Path(work) / "AGENTS.md").read_bytes() == b"# Owner-local fixture persona\n"
    assert store.get_tmux_runtime_mapping(resumed["agent_id"]) is None
    assert await provisioner.create("test.probe", artifact) == resumed
    assert calls == ["thread/list", "thread/start", "thread/name/set"]


def test_enrolled_seat_only_toggles_verified_runtime_and_retains_thread(enrolled, monkeypatch):
    seats, store, enrollment, messages = enrolled
    assert not (store.path.parent / "coordination" / ".git").exists()
    assert seats.enroll(enrollment)["state"] == "off"
    assert store.list_agents() == []
    agent_id = "codex-plugin-probe"
    with pytest.raises(ValueError, match="not admitted"):
        messages.issue(agent_id, enrollment.codex_session_id)

    start = seats.begin("probe", True)
    assert start["state"] == "starting"
    assert start["agent"]["agent_id"] == agent_id
    with pytest.raises(PluginConflict, match="observation|completion"):
        seats.begin("probe", True)
    with pytest.raises(PluginConflict, match="live proof"):
        seats.finish("probe", start["transition_id"])
    map_fixture(store, start, enrollment)
    monkeypatch.setattr(seats.lifecycle, "_assess_mapping", lambda _mapping: {"state": "ready"})
    assert seats.finish("probe", start["transition_id"])["introduction_pending"]
    assert seats.list()[0]["help"]["summary"] == "Review fixture coordination."
    with pytest.raises(PluginConflict, match="different active seat"):
        seats.acknowledge_introduction("probe", str(uuid4()), enrollment.artifact)
    assert seats.list()[0]["introduction_pending"]
    for restart in range(2):
        service = seats if restart == 0 else PluginSeats(store, seats.repository)
        shown = service.acknowledge_introduction("probe", enrollment.codex_session_id, enrollment.artifact)
        assert not shown["introduction_pending"]
    assert seats.scope_artifact(agent_id, enrollment.codex_session_id) == enrollment.artifact
    assert seats.scope_artifact(agent_id, str(uuid4())) is None
    assert seats.begin("probe", True)["transition_id"] == start["transition_id"]
    credential = messages.issue(agent_id, enrollment.codex_session_id)
    assert messages.authenticate(store.verify_token(credential["token"])).session_id == enrollment.codex_session_id
    with store.connect() as db:
        db.execute(
            "UPDATE tmux_runtime_mappings SET writer_client_id=?,writer_lease_expires_at=? WHERE entity_id=?",
            ("fixture-viewer", time.time() + 30, agent_id),
        )
    with pytest.raises(PluginConflict, match="/tmux return to view"):
        seats.begin("probe", False)
    assert seats.list()[0]["state"] == "on"
    with store.connect() as db:
        db.execute(
            "UPDATE tmux_runtime_mappings SET writer_client_id=NULL,writer_lease_expires_at=NULL WHERE entity_id=?",
            (agent_id,),
        )
    claimed = seats.begin("probe", False)
    assert claimed["state"] == "stopping"
    assert claimed["runtime_present"]
    assert seats.begin("probe", False)["transition_id"] == claimed["transition_id"]
    with store.connect() as db:
        db.execute("UPDATE tmux_runtime_mappings SET state='stopping' WHERE entity_id=?", (agent_id,))
    assert seats.begin("probe", False)["transition_id"] == claimed["transition_id"]
    with pytest.raises(PluginConflict, match="observed completion"):
        seats.begin("probe", True)
    assert seats.scope_artifact(agent_id, enrollment.codex_session_id) is None
    with pytest.raises(PluginConflict, match="stop finalization"):
        seats.finish("probe", claimed["transition_id"])
    assert messages.authenticate(store.verify_token(credential["token"])) is None
    with store.connect() as db:
        db.execute("DELETE FROM tmux_runtime_mappings WHERE entity_id=?", (agent_id,))
    retry = seats.begin("probe", False)
    assert retry["transition_id"] == claimed["transition_id"]
    assert not retry["runtime_present"]
    assert seats.finish("probe", claimed["transition_id"])["state"] == "off"
    assert store.verify_token(credential["token"]) is None
    assert store.list_agents() == []
    assert store.get_agent(agent_id)["metadata"]["codex_session_id"] == enrollment.codex_session_id
    again = seats.begin("probe", True)
    assert again["transition_id"] != start["transition_id"]
    map_fixture(store, again, enrollment, pane="%2")
    resumed = seats.finish("probe", again["transition_id"])
    assert resumed["codex_session_id"] == enrollment.codex_session_id
    assert not resumed["introduction_pending"]


def test_enrollment_requires_real_owner_local_rollout_and_unchanged_artifact(enrolled, tmp_path):
    seats, _, enrollment, _ = enrolled
    wrong_workspace = tmp_path / "foreign"
    wrong_workspace.mkdir(mode=0o700)
    with pytest.raises(PluginConflict, match="outside the reviewed workspace"):
        seats.enroll(replace(enrollment, workspace=str(wrong_workspace)))
    with pytest.raises(PluginConflict, match="revision"):
        seats.enroll(replace(enrollment, artifact="a" * 64))


@pytest.mark.asyncio
async def test_plugin_workspace_uses_only_the_reviewed_project_and_retains_its_own_lease(enrolled, monkeypatch):
    seats, store, enrollment, messages = enrolled
    start = seats.begin("probe", True)
    map_fixture(store, start, enrollment)
    monkeypatch.setattr(seats.lifecycle, "_assess_mapping", lambda _mapping: {"state": "ready"})
    seats.finish("probe", start["transition_id"])
    agent_id = start["agent_id"]
    auth = messages.issue(agent_id, enrollment.codex_session_id)
    actor = messages.authenticate(store.verify_token(auth["token"]))
    project_id = uuid4()
    checkout = store.path.parent / "website"
    checkout.mkdir()
    namespace = "fixture-site"
    runtime = SimpleNamespace(backend="oss", fingerprint="a" * 64)
    route = SimpleNamespace(runtime=runtime, revision=4, transport_identity_sha256="b" * 64,
                            runtime_project=namespace)
    binding = SimpleNamespace(binding_id="wb-fixture", project=namespace, source_root=str(checkout), source_mode="native-direct")
    leases = {}
    work = []
    gateway = SimpleNamespace(workspace_policy=SimpleNamespace(
        resolve_path_domain=lambda **kwargs: SimpleNamespace(
            allowed_host_root=str(checkout), policy_digest="d" * 64,
        ),
    ))
    gateway.effect_access = SimpleNamespace(get_profile=lambda *args, **kwargs: {
        "effective_profile": "local-deploy", "source_mode": "native-direct", "execution_lane": "interactive-gateway",
    })
    service = SimpleNamespace(
        namespace=namespace, registry=SimpleNamespace(selected=lambda: runtime,
            admission=lambda _kind, **_scope: nullcontext()),
        cutover=SimpleNamespace(project_route=lambda: route),
        edge=SimpleNamespace(qualification=lambda _backend: {"artifact_sha256": "c" * 64}),
        gateway=gateway, scope=SimpleNamespace(source_root=checkout),
        workspaces=SimpleNamespace(prepare=lambda **kwargs: binding if
            (kwargs["source_root"], kwargs["project"], kwargs["source_mode"]) ==
            (str(checkout), namespace, "native-direct") else pytest.fail("wrong workspace"),
        ),
    )
    broker = PluginWorkspaces(seats, SimpleNamespace(by_id={project_id: service}))
    grant = WorkspaceGrant(str(uuid4()), Thread(agent_id, enrollment.codex_session_id), str(project_id),
                           4, "a" * 64, "c" * 64, "b" * 64,
                           ["workerbee_v1_project_status"], int(time.time()) + 300)
    with pytest.raises(PluginConflict, match="route or provider changed"):
        broker.arm(replace(grant, provider_artifact_sha256="0" * 64), now=int(time.time()))
    assert broker.request(grant.grant_id, grant.project_id, "Isolated site review", actor)["state"] == "requested"
    assert broker.pending()[0]["project_id"] == grant.project_id
    with pytest.raises(PluginConflict, match="reviewed seat"):
        broker.activate(grant.grant_id, actor)
    assert broker.arm(grant, now=int(time.time()))["state"] == "approved"
    assert broker.pending() == []
    def issue(**kwargs):
        assert service.delegated_binding(project_id, kwargs["agent_id"], binding.binding_id)
        lease = SimpleNamespace(lease_id="lease-1", allowed_tools=(PROJECT_STATUS,), **kwargs)
        leases[lease.lease_id] = lease
        return lease, "fixture-credential-not-returned"
    gateway.issue = issue
    gateway.load = leases.__getitem__
    gateway.current_binding = lambda _lease: (None, binding)
    gateway.revoke = lambda lease: leases.pop(lease)
    async def call(lease, tool, arguments):
        assert lease.profile == "local-deploy"
        work.append((lease.lease_id, tool, arguments))
        return SimpleNamespace(model_dump=lambda **_kwargs: {"structuredContent": {"ok": True}})
    monkeypatch.setattr(broker.proxies[str(project_id)], "call_tool", call)
    opened = broker.activate(grant.grant_id, actor)
    assert opened["state"] == "active" and "fixture-credential" not in json.dumps(opened)
    assert broker.activate(grant.grant_id, actor) == opened
    with pytest.raises(PluginConflict, match="retire the current project"):
        seats.begin("probe", False)
    with pytest.raises(PluginConflict, match="outside"):
        await broker.call(grant.grant_id, actor, "workerbee_v1_project_stop", {})
    assert await broker.call(grant.grant_id, actor, "workerbee_v1_project_status", {}) == {
        "structuredContent": {"ok": True},
    }
    other = replace(grant, grant_id=str(uuid4()))
    broker.arm(other, now=int(time.time()))
    with pytest.raises(PluginConflict, match="retire"):
        broker.activate(other.grant_id, actor)
    route.revision = 5
    with pytest.raises(PluginConflict, match="route or provider changed"):
        await broker.call(grant.grant_id, actor, "workerbee_v1_project_status", {})
    assert not broker.permits_binding(UUID(int=1), agent_id, binding.binding_id)
    assert broker.revoke(grant.grant_id)["state"] == "revoked" and not leases
    assert not broker.permits_binding(project_id, agent_id, binding.binding_id)
    assert len(work) == 1


@pytest.mark.asyncio
async def test_delegated_seat_uses_real_project_gateway_without_membership_drift(enrolled, monkeypatch):
    seats, store, enrollment, messages = enrolled
    seat = seats.begin("probe", True)
    map_fixture(store, seat, enrollment)
    monkeypatch.setattr(seats.lifecycle, "_assess_mapping", lambda _mapping: {"state": "ready"})
    seats.finish("probe", seat["transition_id"])
    agent_id = seat["agent_id"]
    store.merge_agent_metadata(agent_id, {
        "workerbee_mcp_profile": "local-deploy", "workerbee_source_mode": "native-direct",
    })
    auth = messages.issue(agent_id, enrollment.codex_session_id)
    actor = messages.authenticate(store.verify_token(auth["token"]))
    project_id = uuid4()
    root = store.path.parent
    checkout = root / "website"
    git_repo(checkout)
    scope = WorkerBeeProjectScope(project_id, checkout, ("fixture-website",), "oss")
    wire = {"lock": threading.Lock(), "verifies": [], "dispatches": [], "barrier": None}
    projection = WorkerBeeBindingProjectionService(store)
    service = WorkerBeeProjectService(root / "project-scopes", scope, fixed_config(root, monkeypatch, wire),
        store=store, gateway_defaults={
            "workspace_policy": WorkerBeeWorkspacePolicyService(store),
            "binding_validated": projection.record_binding_validation,
        })
    service.gateway.effect_access = WorkerBeeAccessPolicyService(store)
    service.switch.start("oss")
    try:
        broker = PluginWorkspaces(seats, SimpleNamespace(by_id={project_id: service}))
        route = service.cutover.project_route()
        grant = WorkspaceGrant(str(uuid4()), Thread(agent_id, enrollment.codex_session_id), str(project_id),
                               route.revision, route.runtime.fingerprint,
                               service.edge.qualification("oss")["artifact_sha256"],
                               route.transport_identity_sha256, [PROJECT_STATUS], int(time.time()) + 300)
        with pytest.raises(WorkerBeeGatewayError, match="outside"):
            service.require_member(agent_id)
        broker.request(grant.grant_id, grant.project_id, "Review a disposable site", actor)
        broker.arm(grant, now=int(time.time()))
        opened = broker.activate(grant.grant_id, actor)
        refs = broker.lease_references(project_id)
        assert refs == {agent_id: opened["lease_id"]}
        assert broker.lease_references(UUID(int=1)) == {}
        assert "workerbee_gateway_lease_id" not in store.get_agent(agent_id)["metadata"]
        assert reconcile_workerbee_gateway_startup(store, service.gateway, refs)["kept_count"] == 1
        result = await broker.call(grant.grant_id, actor, PROJECT_STATUS, {})
        assert result["structuredContent"]["data"]["project"] == service.namespace
        assert result["structuredContent"]["data"]["state"] == "idle"
        with pytest.raises(WorkerBeeGatewayError, match="lease project"):
            await broker.call(grant.grant_id, actor, PROJECT_STATUS, {"project": "different-project"})
        assert wire["dispatches"] == [("oss", route.runtime.generation, service.namespace)]
        effect = replace(grant, grant_id=str(uuid4()), tools=["workerbee_v1_manifest_deploy_local"])
        broker.revoke(grant.grant_id)
        assert not broker.permits_binding(project_id, agent_id, opened["binding_id"])
        assert broker.lease_references(project_id) == {}
        assert service.gateway.load(opened["lease_id"]).status == "revoked"
        broker.arm(effect, now=int(time.time()))
        with pytest.raises(PluginConflict, match="advertise every reviewed project tool"):
            broker.activate(effect.grant_id, actor)
        assert not service.gateway.active_leases()
    finally:
        service.cutover.stop()
