"""Production daemon composition tested with disposable fixed managed peers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import threading
from uuid import UUID

from fastapi.testclient import TestClient
import pytest

from agent_pbx import cli, mcp_daemon
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.workerbee_backend_adapter import LegacyWorkerBeeBackendAdapter
from agent_pbx.workerbee_cutover import WorkerBeeCutoverError
from agent_pbx.workerbee_edge_composition import ManagedEdgeAdapter, ManagedEdgeConfig, ManagedEdgePeer
from agent_pbx.workerbee_edge_config import load_managed_edge_manifest
from agent_pbx.workerbee_managed_edge import (
    CAPABILITIES,
    PROJECT_STATUS,
    EdgeProjectStatus,
    EdgeReadRequest,
    EdgeReadResult,
    EdgeRefusal,
    RestoreReview,
    now_ms,
)
from agent_pbx.workerbee_workspace import WorkerBeeWorkspaceError
from test_workerbee_gateway import git_repo
from test_workerbee_managed_edge import DisposableOwner, DisposableUpstream, serve
from test_workerbee_managed_edge import ca as edge_ca  # noqa: F401

SWITCH = "/v1/workerbee/switch"
WORKSPACES = "/v2/agents/qualified-test/workerbee/workspaces"
LEASES = "/v2/agents/qualified-test/workerbee/leases"


@pytest.fixture(autouse=True)
def isolate_managed_edge_cli_environment(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("AGENT_PBX_") and name != "AGENT_PBX_CODEX_MODEL_POLICY_FILE":
            monkeypatch.delenv(name)
    monkeypatch.setenv("AGENT_PBX_NO_CONFIG", "1")


class PeerOwner(DisposableOwner):
    """Two independently prepared peers and an exact retained restore reference."""

    def __init__(self, root: Path):
        super().__init__(root)
        self.generations = {"oss": 1, "platform_debug": 2}
        self.former_path = self.handles["oss"]
        self.former = self.measure("oss", self.former_path, 1).identity
        self.fail_stage_receipt = False
        self.reads = []
        self.read_started = threading.Event()
        self.release_read = threading.Event()
        self.pause_project_read = False
        for backend, handle in self.handles.items():
            self.set_tools(backend, [CAPABILITIES, PROJECT_STATUS])
            (handle / "projects.json").write_text(json.dumps({
                "synthetic": "ready" if backend == "oss" else "running",
            }))

    def set_tools(self, backend, tools):
        (self.handles[backend] / "read-tools.json").write_text(json.dumps(tools))

    @contextmanager
    def fence(self, backend):
        with self.lock:
            yield PreparedPeer(self, backend, self.handles[backend])

    def review_restore(self):
        target = ("platform_debug", self.generations["platform_debug"])
        with self.lock:
            current = self.measure(target[0], self.handles[target[0]], target[1])
            self.restore_review = RestoreReview(
                former=self.former, source_identity=current.identity,
                inventory_sha256=current.inventory_sha256,
            )


class PreparedPeer(DisposableUpstream):
    def observe(self):
        return self.owner.measure(self.backend, self.handle, self.owner.generations[self.backend])

    def read_tools(self):
        return EdgeReadResult(tools=json.loads((self.handle / "read-tools.json").read_text()))

    def project_status(self, project):
        if self.owner.pause_project_read:
            self.owner.read_started.set()
            assert self.owner.release_read.wait(5)
        projects = json.loads((self.handle / "projects.json").read_text())
        self.owner.reads.append((self.backend, project))
        return EdgeProjectStatus(project=project, state=projects.get(project, "unavailable"))

    def stage(self, request):
        marker = self.handle / f"stage-{request.binding_sha256}"
        if marker.exists():
            if marker.read_bytes() != request.source_sha256.encode():
                raise EdgeRefusal("staged source differs from the requested source")
            return
        super().stage(request)

    def read_stage(self, request):
        receipt = super().read_stage(request)
        binding = "0" * 64 if self.owner.fail_stage_receipt else request.binding_sha256
        return receipt.model_copy(update={"runtime_workspace_path": f"/workspace/imports/{binding}"})

    def restore(self, request):
        former = self.owner.former_path
        identity = request.review.former
        if former is None or self.owner.measure(identity.backend, former, identity.generation).identity != identity:
            raise EdgeRefusal("retained instance differs")
        self.owner.generations[identity.backend] = self.owner.generations[self.backend] + 1
        self.owner.restore_review = None
        self.owner.effects.append(("restore", former))
        if self.owner.fail_restore_readback:
            (former / "posture").write_text("loopback")
        return self.owner.measure(identity.backend, former, self.owner.generations[identity.backend])


@pytest.fixture
def qualified(tmp_path, edge_ca):  # noqa: F811 - imported pytest fixture
    owner = PeerOwner(tmp_path)
    with serve(tmp_path / "edge-oss", edge_ca, owner, "oss", now_ms) as oss:
        with serve(tmp_path / "edge-debug", edge_ca, owner, "platform_debug", now_ms) as debug:
            def settings(backend, peer):
                return ManagedEdgePeer(
                    endpoint=peer.endpoint, server_sha256=peer.server_sha256,
                    ca=peer.ca, cert=peer.cert, key=peer.key,
                    identity=owner.measure(backend, owner.handles[backend], owner.generations[backend]).identity,
                )

            config = ManagedEdgeConfig(oss=settings("oss", oss), platform_debug=settings("platform_debug", debug))
            repo = tmp_path / "checkout"
            git_repo(repo)
            yield owner, config, repo


def handled(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def prepare(client, repo, mode, *, agent="qualified-test"):
    return client.post(WORKSPACES.replace("qualified-test", agent), json={
        "project": "synthetic", "source_root": str(repo), "source_mode": mode,
    })


def issue(client, binding, *, agent="qualified-test", profile="observe-local"):
    return client.post(LEASES.replace("qualified-test", agent), json={
        "profile": profile, "workspace_binding_id": binding["binding_id"],
    })


def switch(client):
    plan = handled(client.post(f"{SWITCH}/preview", json={"target": "platform_debug"}))
    result = handled(client.post(f"{SWITCH}/apply", json={
        "transaction_id": plan["transaction_id"], "preview_token": plan["preview_token"],
        "confirm_target": "platform_debug", "confirm_privileged": True,
    }))
    assert result["phase"] == "verified"
    return result


def rollback(client, transaction):
    return client.post(f"{SWITCH}/rollback", json={
        "transaction_id": transaction["transaction_id"], "confirm": True,
    })


def gateway(client, lease, name=None, arguments=None):
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if name is not None:
        message.update(method="tools/call", params={"name": name, "arguments": arguments or {}})
    return client.post(lease["gateway_url"], headers={
        "Authorization": f"Bearer {lease['token']}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }, json=message)


def register(client, repo, agent, mode, *, operator=False):
    handled(client.post("/v1/agents/register", json={
        "agent_id": agent, "agent_type": "operator" if operator else "caller", "project": "synthetic",
        "metadata": {"cwd": str(repo), "workerbee_source_mode": mode,
                     "workerbee_mcp_profile": "local-deploy" if operator else "observe-local",
                     **({"operator_role": "root"} if operator else {})},
    }))


def tool_data(response):
    return handled(response)["result"]["structuredContent"]["data"]


def names(response):
    return {tool["name"] for tool in handled(response)["result"]["tools"]}


def refused_tool(response):
    record = handled(response)
    return "error" in record or record["result"].get("isError") is True


def test_opt_in_daemon_switch_stage_issue_and_restore(tmp_path, qualified, monkeypatch):
    owner, config, repo = qualified
    app = create_app(ServerConfig(db_path=tmp_path / "daemon.sqlite", workerbee_managed_edge=config))
    assert isinstance(app.state.workerbee_switcher.adapter, ManagedEdgeAdapter)

    def forbidden(*args, **kwargs):
        pytest.fail("opt-in invoked a legacy helper or MCP client")

    monkeypatch.setattr(app.state.workerbee_workspaces, "runner", forbidden)
    monkeypatch.setattr("agent_pbx.workerbee_gateway.streamablehttp_client", forbidden)
    with TestClient(app) as client:
        body = handled(client.get(SWITCH))
        assert body["selected"] is None and body["observed"]["backend"] == "oss"
        register(client, repo, "qualified-test", "native-direct")
        oss = handled(prepare(client, repo, "native-direct"))
        old_lease = handled(issue(client, oss))
        assert old_lease["lease"]["profile"] == "observe-local"
        assert set(old_lease["lease"]["allowed_tools"]) == {CAPABILITIES, PROJECT_STATUS}
        assert names(gateway(client, old_lease)) == {CAPABILITIES, PROJECT_STATUS}
        assert tool_data(gateway(client, old_lease, PROJECT_STATUS)) == {"project": "synthetic", "state": "ready"}
        assert tool_data(gateway(client, old_lease, CAPABILITIES)) == {
            "mcp_tools": [CAPABILITIES, PROJECT_STATUS], "surface": "managed-edge-read-only",
            "access_profile": "observe-local", "profile_complete": False,
        }
        result = switch(client)
        assert result["after"]["generation"] == 2
        assert handled(gateway(client, old_lease), 409)["code"] == "WORKERBEE_BACKEND_REBIND_REQUIRED"
        register(client, repo, "debug-target", "snapshot-import", operator=True)
        staged = handled(prepare(client, repo, "snapshot-import", agent="debug-target"))
        assert staged["runtime_workspace_path"].startswith("/workspace/imports/")
        assert staged["materializer_receipt"] == "managed-edge:" + staged["content_sha256"]
        repeated = handled(prepare(client, repo, "snapshot-import", agent="debug-target"))
        assert repeated["binding_id"] == staged["binding_id"] and repeated["content_sha256"] == staged["content_sha256"]
        target_lease = handled(issue(client, staged, agent="debug-target", profile="local-deploy"))
        assert target_lease["lease"]["profile"] == "local-deploy"
        assert "workerbee_v1_session_start" in target_lease["lease"]["requested_tools"]
        assert "workerbee_v1_session_start" not in target_lease["lease"]["allowed_tools"]
        assert refused_tool(gateway(client, target_lease, "workerbee_v1_session_start"))
        assert names(gateway(client, target_lease)) == {CAPABILITIES, PROJECT_STATUS}
        assert tool_data(gateway(client, target_lease, PROJECT_STATUS, {"project": "synthetic"})) == {
            "project": "synthetic", "state": "running",
        }
        assert tool_data(gateway(client, target_lease, CAPABILITIES))["profile_complete"] is False
        assert owner.reads == [("oss", "synthetic"), ("platform_debug", "synthetic")]
        assert [name for name, _ in owner.effects] == ["stage"]

        # Separate approval is based on the current prepared peer inventory,
        # which now includes the newly staged workspace.
        owner.review_restore()
        restored = handled(rollback(client, result))
        assert restored["phase"] == "rolled_back" and restored["rollback_after"]["generation"] == 3
        assert restored["rollback_after"]["instance_id"] == restored["source"]["instance_id"]
        assert handled(gateway(client, old_lease), 409)["code"] == "WORKERBEE_BACKEND_REBIND_REQUIRED"
        assert handled(gateway(client, target_lease), 409)["code"] == "WORKERBEE_BACKEND_REBIND_REQUIRED"
        assert [name for name, _ in owner.effects] == ["stage", "restore"]


@pytest.mark.parametrize("invalid", ["missing-peer", "same-peer", "unknown-type", "bad-key", "private-adapter"])
def test_invalid_opt_in_fails_before_daemon_state(tmp_path, qualified, invalid):
    _, config, _ = qualified
    if invalid == "missing-peer":
        config = replace(config, oss=None)
    elif invalid == "same-peer":
        config = replace(config, platform_debug=replace(config.platform_debug, endpoint=config.oss.endpoint))
    elif invalid == "unknown-type":
        config = {}
    elif invalid == "bad-key":
        config = replace(config, oss=replace(config.oss, key=tmp_path / "missing.key"))
    db = tmp_path / "invalid.sqlite"
    with pytest.raises(ValueError, match="^invalid managed WorkerBee edge configuration$"):
        create_app(
            ServerConfig(db_path=db, workerbee_managed_edge=config),
            workerbee_development_adapter=object() if invalid == "private-adapter" else None,
        )
    assert not db.exists()


def test_legacy_default_and_unverified_peer_do_not_publish(tmp_path, qualified):
    owner, config, repo = qualified
    legacy = create_app(ServerConfig(db_path=tmp_path / "legacy.sqlite"))
    assert isinstance(legacy.state.workerbee_switcher.adapter, LegacyWorkerBeeBackendAdapter)
    config = replace(config, oss=replace(config.oss, server_sha256="0" * 64))
    app = create_app(ServerConfig(db_path=tmp_path / "wrong-peer.sqlite", workerbee_managed_edge=config))
    with TestClient(app) as client:
        denied = handled(prepare(client, repo, "native-direct"), 409)
        assert denied["detail"]["code"] == "WORKERBEE_EDGE_DRIFT"
        assert app.state.workerbee_runtime.selected() is None
        assert not list(app.state.workerbee_workspaces.state_root.joinpath("bindings").glob("*.json"))
        assert not app.state.workerbee_gateway.active_leases() and not owner.effects


def test_direct_and_controller_paths_fail_closed_on_drift(tmp_path, qualified, monkeypatch):
    owner, config, repo = qualified
    app = create_app(ServerConfig(db_path=tmp_path / "daemon.sqlite", workerbee_managed_edge=config))

    def forbidden(*args, **kwargs):
        pytest.fail("opt-in called an unsupported legacy effect")

    workspaces = app.state.workerbee_workspaces
    monkeypatch.setattr(workspaces, "runner", forbidden)
    with TestClient(app) as client:
        binding = handled(prepare(client, repo, "native-direct"))
        runtime = app.state.workerbee_runtime.selected()
        with pytest.raises(WorkerBeeWorkspaceError, match="exact admitted runtime"):
            workspaces.prepare(runtime=runtime, source_root=repo, project="synthetic")
        with pytest.raises(WorkerBeeWorkspaceError, match="unavailable"):
            workspaces.release(binding["binding_id"])
        with pytest.raises(WorkerBeeCutoverError, match="verified daemon publication"):
            app.state.workerbee_switcher.adapter.activate("platform_debug")
        with pytest.raises(WorkerBeeCutoverError, match="exact reviewed evidence"):
            app.state.workerbee_switcher.adapter.restore("oss")

        (owner.handles["platform_debug"] / "effective-config").write_bytes(b"changed Debug config")
        refusal = handled(client.post(f"{SWITCH}/preview", json={"target": "platform_debug"}), 409)
        assert "verification failed" in str(refusal)
        assert app.state.workerbee_runtime.selected() == runtime
        (owner.handles["oss"] / "runtime").write_bytes(b"replacement OSS")
        refused = handled(issue(client, binding), 409)
        assert refused["detail"]["code"] == "WORKERBEE_EDGE_DRIFT"
        assert not app.state.workerbee_gateway.active_leases() and not owner.effects


@pytest.mark.parametrize("failed_effect", ["stage", "restore"])
def test_ambiguous_edge_effect_fences_daemon_publication(tmp_path, qualified, failed_effect):
    owner, config, repo = qualified
    db = tmp_path / "daemon.sqlite"
    app = create_app(ServerConfig(db_path=db, workerbee_managed_edge=config))
    with TestClient(app) as client:
        handled(prepare(client, repo, "native-direct"))
        result = switch(client)
        committed = app.state.workerbee_runtime.selected()
        if failed_effect == "stage":
            owner.fail_stage_receipt = True
            body = handled(prepare(client, repo, "snapshot-import"), 409)
            assert body["detail"]["code"] == "WORKERBEE_EDGE_EFFECT_RECOVERY"
            receipts = list(app.state.workerbee_workspaces.state_root.joinpath("bindings").glob("*.json"))
            assert len(receipts) == 1
            assert app.state.workerbee_workspaces.load(receipts[0].stem).backend == "oss"
            assert not app.state.workerbee_gateway.active_leases()
        else:
            owner.review_restore()
            owner.fail_restore_readback = True
            body = handled(rollback(client, result), 409)
            assert "requires recovery" in str(body)
        assert app.state.workerbee_runtime.selected() == committed
        assert handled(client.get(SWITCH))["admission"]["admission"] == "recovery_required"
    reopened = create_app(ServerConfig(db_path=db, workerbee_managed_edge=config))
    with TestClient(reopened) as client:
        assert handled(client.get(SWITCH))["admission"]["admission"] == "recovery_required"
        assert reopened.state.workerbee_runtime.selected() == committed
    assert [name for name, _ in owner.effects] == [failed_effect]


def test_disabling_opt_in_holds_an_existing_managed_selection(tmp_path, qualified):
    owner, config, repo = qualified
    db = tmp_path / "daemon.sqlite"
    with TestClient(create_app(ServerConfig(db_path=db, workerbee_managed_edge=config))) as client:
        handled(prepare(client, repo, "native-direct"))
    legacy = create_app(ServerConfig(db_path=db))
    with TestClient(legacy) as client:
        view = handled(client.get(SWITCH))
        assert view["admission"]["reason"] == "managed_edge_configuration_mismatch"
        assert handled(prepare(client, repo, "native-direct"), 409)["detail"]["code"] == "WORKERBEE_CUTOVER_CLOSED"
        assert not legacy.state.workerbee_gateway.active_leases()
    assert not owner.effects


def test_controller_transition_refuses_drift_before_rebind(tmp_path, qualified):
    owner, config, repo = qualified
    app = create_app(ServerConfig(db_path=tmp_path / "daemon.sqlite", workerbee_managed_edge=config))
    with TestClient(app) as client:
        handled(client.post("/v1/agents/register", json={
            "agent_id": "qualified-test", "project": "synthetic",
            "metadata": {"cwd": str(repo), "workerbee_source_mode": "native-direct",
                         "workerbee_mcp_profile": "observe-local"},
        }))
        binding = handled(prepare(client, repo, "native-direct"))
        issued = handled(issue(client, binding))
        lease_id = issued["lease"]["lease_id"]
        prior = app.state.workerbee_gateway.load(lease_id)
        (owner.handles["oss"] / "route").write_bytes(b"replacement route")
        result = handled(client.post(
            "/v2/agents/qualified-test/workerbee/workspace-transitions", json={"cwd": str(repo)},
        ), 409)
        assert result["detail"]["code"] == "WORKERBEE_EDGE_DRIFT"
        assert app.state.workerbee_gateway.load(lease_id) == prior and not owner.effects


def test_managed_read_catalog_matches_actual_peer_and_never_broadens_a_lease(tmp_path, qualified):
    owner, config, repo = qualified
    owner.set_tools("oss", [CAPABILITIES])
    app = create_app(ServerConfig(db_path=tmp_path / "daemon.sqlite", workerbee_managed_edge=config))
    with TestClient(app) as client:
        register(client, repo, "qualified-test", "native-direct")
        binding = handled(prepare(client, repo, "native-direct"))
        lease = handled(issue(client, binding))
        assert names(gateway(client, lease)) == {CAPABILITIES}
        assert lease["lease"]["allowed_tools"] == [CAPABILITIES]
        assert PROJECT_STATUS in lease["lease"]["requested_tools"]
        assert refused_tool(gateway(client, lease, PROJECT_STATUS))
        owner.set_tools("oss", [CAPABILITIES, PROJECT_STATUS])
        assert names(gateway(client, lease)) == {CAPABILITIES}
        assert refused_tool(gateway(client, lease, PROJECT_STATUS))
        assert not owner.reads and not owner.effects

        renewed = handled(issue(client, binding))
        assert names(gateway(client, renewed)) == {CAPABILITIES, PROJECT_STATUS}
        owner.set_tools("oss", [CAPABILITIES])
        assert names(gateway(client, renewed)) == {CAPABILITIES}
        assert refused_tool(gateway(client, renewed, PROJECT_STATUS))
        assert not owner.reads and not owner.effects

        owner.set_tools("oss", [CAPABILITIES, "unknown-remote-tool"])
        assert refused_tool(gateway(client, renewed))
        assert not owner.reads and not owner.effects


@pytest.mark.parametrize("drift", ["instance", "generation", "wrong-peer"])
def test_managed_gateway_pending_calls_refuse_drift_without_project_dispatch(tmp_path, qualified, drift):
    owner, config, repo = qualified
    app = create_app(ServerConfig(db_path=tmp_path / "daemon.sqlite", workerbee_managed_edge=config))
    with TestClient(app) as client:
        register(client, repo, "qualified-test", "native-direct")
        lease = handled(issue(client, handled(prepare(client, repo, "native-direct"))))
        for name, arguments in [
            (PROJECT_STATUS, {"project": "foreign-project"}), (PROJECT_STATUS, {"limit": 1}),
            (CAPABILITIES, {"verbose": True}), ("workerbee_v1_session_start", {}),
            ("workerbee_v1_logs", {}), ("workerbee_v1_exec", {}), ("workerbee_edge_v1_read", {}),
        ]:
            assert refused_tool(gateway(client, lease, name, arguments))
        assert not owner.reads and not owner.effects
        if drift == "instance":
            owner.replace()
        elif drift == "generation":
            owner.generations["oss"] += 1
        else:
            app.state.workerbee_switcher.adapter.peers["oss"] = replace(
                config.oss, server_sha256=config.platform_debug.server_sha256,
            )
        response = handled(gateway(client, lease, PROJECT_STATUS), 409)
        assert response["code"] == "WORKERBEE_EDGE_DRIFT"
        assert not owner.reads and not owner.effects


def test_managed_read_consumes_only_one_operation_per_channel_proof(qualified):
    owner, config, _ = qualified
    with config.oss.client() as client:
        proof = client.verify(config.oss.identity)
        request = EdgeReadRequest(proof=proof, operation=PROJECT_STATUS, project="synthetic")
        assert client.read(request).status.state == "ready"
        with pytest.raises(EdgeRefusal):
            client.read(request)
    with config.oss.client() as other:
        with pytest.raises(EdgeRefusal, match="different TLS channel"):
            other.read(request)
    assert owner.reads == [("oss", "synthetic")] and not owner.effects


def test_managed_daemon_drains_an_admitted_read_before_switch(tmp_path, qualified, monkeypatch):
    owner, config, repo = qualified
    app = create_app(ServerConfig(db_path=tmp_path / "daemon.sqlite", workerbee_managed_edge=config))
    cutover = app.state.workerbee_runtime.cutover
    drain_entered = threading.Event()
    drain = cutover.drain

    def signal_drain(*args, **kwargs):
        drain_entered.set()
        return drain(*args, **kwargs)

    monkeypatch.setattr(cutover, "drain", signal_drain)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        register(client, repo, "qualified-test", "native-direct")
        lease = handled(issue(client, handled(prepare(client, repo, "native-direct"))))
        plan = handled(client.post(f"{SWITCH}/preview", json={"target": "platform_debug"}))
        owner.pause_project_read = True
        reading = pool.submit(gateway, client, lease, PROJECT_STATUS)
        try:
            assert owner.read_started.wait(5)
            switching = pool.submit(client.post, f"{SWITCH}/apply", json={
                "transaction_id": plan["transaction_id"], "preview_token": plan["preview_token"],
                "confirm_target": "platform_debug", "confirm_privileged": True,
            })
            assert drain_entered.wait(5)
            assert cutover.selected().generation == 1 and not switching.done()
            assert handled(gateway(client, lease), 409)["code"] == "WORKERBEE_CUTOVER_CLOSED"
        finally:
            owner.release_read.set()
        assert tool_data(reading.result(timeout=5)) == {"project": "synthetic", "state": "ready"}
        assert handled(switching.result(timeout=5))["after"]["generation"] == 2
        assert handled(gateway(client, lease, PROJECT_STATUS), 409)["code"] == "WORKERBEE_BACKEND_REBIND_REQUIRED"


def manifest_record(config):
    def peer_entry(peer):
        server_cert = peer.cert.parent / f"{peer.identity.backend}-edge.crt"
        for public_pem in (server_cert, peer.ca, peer.cert):
            public_pem.chmod(0o644)
        return {
            "endpoint": peer.endpoint, "identity": peer.identity.model_dump(), "server_sha256": peer.server_sha256,
            "server_cert_file": str(server_cert),
            "ca_file": str(peer.ca), "cert_file": str(peer.cert), "key_file": str(peer.key),
        }

    return {
        "schema_version": "agent-pbx.workerbee-managed-edge-config/v1",
        "oss": peer_entry(config.oss), "platform_debug": peer_entry(config.platform_debug),
    }


def write_manifest(path, payload):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump(payload, handle)


def test_manifest_session_start_completion_is_a_scoped_oss_opt_in(tmp_path, qualified):
    _, config, _ = qualified
    payload = manifest_record(config)
    path = tmp_path / "edge.json"

    def load():
        path.unlink(missing_ok=True)
        write_manifest(path, payload)
        return load_managed_edge_manifest(path).edge

    assert load().oss.client().oss_session_start_completion_ms == 2_500
    payload["oss"].update(scoped_oss_effects=True, oss_session_start_completion_ms=60_000)
    edge = load()
    assert edge.oss.client().oss_session_start_completion_ms == 60_000
    assert edge.platform_debug.client().oss_session_start_completion_ms == 2_500
    for invalid in ("60000", 60_000.0, 59_999):
        payload["oss"]["oss_session_start_completion_ms"] = invalid
        with pytest.raises(ValueError, match="invalid managed WorkerBee edge configuration"):
            load()
    payload["oss"]["oss_session_start_completion_ms"] = 60_000
    payload["oss"]["scoped_oss_effects"] = False
    with pytest.raises(ValueError, match="invalid managed WorkerBee edge configuration"):
        load()
    payload["oss"]["scoped_oss_effects"] = True
    payload["platform_debug"]["oss_session_start_completion_ms"] = 60_000
    with pytest.raises(ValueError, match="invalid managed WorkerBee edge configuration"):
        load()


def test_foreground_cli_and_managed_child_forward_only_the_manifest_path(tmp_path, qualified, monkeypatch):
    _, config, _ = qualified
    manifest = tmp_path / "edge.json"
    write_manifest(manifest, manifest_record(config))
    parser = cli.build_parser()
    db = tmp_path / "child.sqlite"
    parent = cli._daemon_config(parser.parse_args([
        "mcp", "start", "--db", str(db), "--workerbee-managed-edge-config", str(manifest),
    ]))
    argv = mcp_daemon._serve_argv(parent)
    assert argv.count("--workerbee-managed-edge-config") == 1
    position = argv.index("--workerbee-managed-edge-config")
    assert argv[position + 1] == str(manifest)
    assert str(config.oss.key) not in argv and config.oss.server_sha256 not in argv
    assert mcp_daemon._managed_edge_preflight(parent) is None
    launched = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: launched.append(app))
    assert cli.main(argv[3:]) == 0
    adapter = launched[0].state.workerbee_switcher.adapter
    assert isinstance(adapter, ManagedEdgeAdapter) and adapter.config == config
    with TestClient(launched[0]) as client:
        assert handled(client.get(SWITCH))["observed"]["backend"] == "oss"


def project_entry(repo, number, agent, backend):
    return {
        "project_id": str(UUID(int=number)), "source_root": str(repo),
        "agent_ids": [agent], "initial_backend": backend,
    }


def test_cli_project_manifest_binds_durable_scopes_and_guards_restart(tmp_path, qualified, monkeypatch):
    _, config, repo = qualified
    manifest = tmp_path / "edge.json"
    db = tmp_path / "daemon.sqlite"
    other = tmp_path / "other"
    git_repo(other)
    payload = manifest_record(config)
    payload["projects"] = [
        project_entry(repo, 101, "scoped-a", "oss"),
        project_entry(other, 102, "scoped-b", "platform_debug"),
    ]
    write_manifest(manifest, payload)
    monkeypatch.setenv("AGENT_PBX_DYNAMIC_RESOURCES_ENABLED", "true")
    monkeypatch.setenv("AGENT_PBX_WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED", "true")
    args = ["--db", str(db), "--workerbee-managed-edge-config", str(manifest)]
    parent = cli._daemon_config(cli.build_parser().parse_args(["mcp", "start", *args]))
    assert parent.dynamic_resources_enabled
    assert parent.workerbee_development_resources_enabled
    assert mcp_daemon._managed_edge_preflight(parent) is None
    launched = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: launched.append(app))
    assert cli.main(mcp_daemon._serve_argv(parent)[3:]) == 0
    with TestClient(launched.pop()) as client:
        assert client.app.state.workerbee_development_resources == {
            "enabled": True, "provider_configured": False,
        }
        assert "workerbee-development/v1" not in client.app.state.dynamic_resources.providers
        for project in payload["projects"]:
            agent, backend = project["agent_ids"][0], project["initial_backend"]
            register(client, Path(project["source_root"]), agent, "native-direct")
            row = handled(client.get(f"/v2/agents/{agent}/workerbee/route"))
            assert (row["scope"], row["project_id"], row["revision"], row["selected"]["backend"]) == (
                "project", project["project_id"], 1, backend,
            )
        assert handled(client.get("/v2/agents/not-scoped/workerbee/route")) == {
            "scope": "default", "agent_id": "not-scoped",
        }
        assert handled(client.get(SWITCH))["observed"]["backend"] == "oss"
        default_repo = tmp_path / "default"
        git_repo(default_repo)
        register(client, default_repo, "not-scoped", "native-direct")
        prepared = handled(prepare(client, default_repo, "native-direct", agent="not-scoped"))
        lease = handled(issue(client, prepared, agent="not-scoped"))["lease"]
        assert "project_id" not in lease and lease["backend"] == "oss"
    assert mcp_daemon._managed_edge_preflight(parent) is None
    with monkeypatch.context() as restart:
        restart.setattr(mcp_daemon, "stop_mcp_daemon", lambda *_args, **_kwargs: {"stopped": True})
        restart.setattr(mcp_daemon, "_wait_for_port_release", lambda *_args, **_kwargs: {"ok": True})
        restart.setattr(mcp_daemon, "start_mcp_daemon", lambda *_args, **_kwargs: {"ok": True})
        assert mcp_daemon.restart_mcp_daemon(parent)["ok"]

    def forbidden(*args, **kwargs):
        pytest.fail("invalid declaration reached SQLite admission or a child")

    monkeypatch.setattr(cli.uvicorn, "run", forbidden)
    monkeypatch.setattr(mcp_daemon, "daemon_database_preflight", forbidden)
    monkeypatch.setattr(mcp_daemon, "stop_mcp_daemon", forbidden)
    assert cli.main(["mcp", "serve", "--db", str(db)]) == 1
    for projects in (payload["projects"][:1], [
        project_entry(tmp_path, 101, "scoped-a", "oss"),
    ], [
        project_entry(tmp_path / "moved", 101, "scoped-a", "oss"),
        payload["projects"][1],
    ]):
        (tmp_path / "moved").mkdir(exist_ok=True)
        manifest.write_text(json.dumps({**payload, "projects": projects}))
        denied = mcp_daemon.restart_mcp_daemon(parent)
        assert denied["stop"] is None
        assert denied["start"]["error"]["code"] == "WORKERBEE_EDGE_CONFIG_INVALID"
        assert cli.main(["mcp", "serve", *args]) == 1


@pytest.mark.parametrize("invalid", ["uuid", "member", "overlap", "symlink", "relative", "extra"])
def test_cli_rejects_ambiguous_project_manifest_before_daemon_effect(
    tmp_path, qualified, invalid, monkeypatch, capsys,
):
    _, config, repo = qualified
    second = tmp_path / "second"
    second.mkdir()
    first_row = project_entry(repo, 101, "scoped-a", "oss")
    second_row = project_entry(second, 102, "scoped-b", "platform_debug")
    if invalid == "uuid":
        second_row["project_id"] = first_row["project_id"]
    elif invalid == "member":
        second_row["agent_ids"] = first_row["agent_ids"]
    elif invalid == "overlap":
        nested = repo / "nested"
        nested.mkdir()
        second_row["source_root"] = str(nested)
    elif invalid == "symlink":
        link = tmp_path / "link"
        link.symlink_to(second, target_is_directory=True)
        second_row["source_root"] = str(link)
    elif invalid == "relative":
        second_row["source_root"] = "checkout"
    else:
        second_row["endpoint"] = "must stay redacted"
    payload = {**manifest_record(config), "projects": [first_row, second_row]}
    manifest = tmp_path / "edge.json"
    write_manifest(manifest, payload)
    db = tmp_path / "denied.sqlite"
    args = ["--db", str(db), "--workerbee-managed-edge-config", str(manifest)]

    def forbidden(*args, **kwargs):
        pytest.fail("invalid declaration reached SQLite admission or a child")

    monkeypatch.setattr(cli.uvicorn, "run", forbidden)
    monkeypatch.setattr(mcp_daemon, "daemon_database_preflight", forbidden)
    assert cli.main(["mcp", "serve", *args]) == 1
    assert capsys.readouterr().err == "error: invalid managed WorkerBee edge configuration\n"
    parent = cli._daemon_config(cli.build_parser().parse_args(["mcp", "start", *args]))
    assert mcp_daemon.start_mcp_daemon(parent)["error"]["code"] == "WORKERBEE_EDGE_CONFIG_INVALID"
    assert not db.exists()


@pytest.mark.parametrize("invalid", [
    "missing", "malformed", "duplicate", "unsafe-mode", "unknown-field", "bad-pin", "wrong-pin",
    "credential-reference", "non-local",
])
def test_malformed_config_refused_before_db_or_child_effect(tmp_path, qualified, invalid, monkeypatch, capsys):
    _, config, _ = qualified
    manifest = tmp_path / "edge.json"
    payload = manifest_record(config)
    if invalid == "unknown-field":
        payload["fallback"] = "must stay redacted"
    elif invalid == "bad-pin":
        payload["oss"]["server_sha256"] = "must stay redacted"
    elif invalid == "wrong-pin":
        payload["oss"]["server_sha256"] = "0" * 64
    elif invalid == "credential-reference":
        payload["oss"]["key_file"] = "secret-store:must stay redacted"
    elif invalid == "non-local":
        payload["oss"]["endpoint"] = "https://not-local.invalid:443/mcp"
    if invalid != "missing":
        write_manifest(manifest, payload)
        if invalid == "unsafe-mode":
            manifest.chmod(0o644)
        elif invalid == "malformed":
            manifest.write_text('{"bad": "must stay redacted"')
        elif invalid == "duplicate":
            manifest.write_text(manifest.read_text().replace(
                '"oss": {', '"oss": {}, "oss": {', 1,
            ))
    db = tmp_path / "denied.sqlite"

    def forbidden(*args, **kwargs):
        pytest.fail("invalid manifest reached database admission or a child")

    monkeypatch.setattr(cli.uvicorn, "run", forbidden)
    monkeypatch.setattr(mcp_daemon, "daemon_database_preflight", forbidden)
    assert cli.main(["mcp", "serve", "--db", str(db), "--workerbee-managed-edge-config", str(manifest)]) == 1
    out = capsys.readouterr()
    assert out.err == "error: invalid managed WorkerBee edge configuration\n" and not out.out
    parent = mcp_daemon.config_from_args(
        state_root=tmp_path / "parent", db_path=db, workerbee_managed_edge_config=manifest,
    )
    assert mcp_daemon.start_mcp_daemon(parent)["error"]["code"] == "WORKERBEE_EDGE_CONFIG_INVALID"
    denied = mcp_daemon.restart_mcp_daemon(parent)
    assert denied["stop"] is None and denied["start"]["error"]["code"] == "WORKERBEE_EDGE_CONFIG_INVALID"
    assert not db.exists()


def test_managed_read_refuses_replacement_between_verify_and_dispatch(qualified):
    owner, config, _ = qualified
    with config.oss.client() as channel:
        proof = channel.verify(config.oss.identity)
        owner.replace()
        with pytest.raises(EdgeRefusal):
            channel.read(EdgeReadRequest(proof=proof, operation=PROJECT_STATUS, project="synthetic"))
    assert not owner.reads and not owner.effects
