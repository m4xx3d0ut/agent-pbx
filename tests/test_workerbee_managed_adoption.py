"""Same-DB maintenance adoption using the daemon controller and disposable peers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
import hashlib
import json
import subprocess
import threading
import time
from types import SimpleNamespace
from uuid import UUID

from fastapi.testclient import TestClient
from mcp.types import CallToolResult, Tool
import pytest

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.workerbee_cutover import WorkerBeeCutoverDraining, WorkerBeeCutoverError
from agent_pbx.workerbee_gateway import WorkerBeeGatewayError
from agent_pbx.workerbee_managed_adoption import (
    AdoptionPeerPin,
    AdoptionPeerPins,
    LegacyDebugObservation,
    ManagedAdoptionApproval,
)
from agent_pbx.workerbee_managed_edge import CAPABILITIES, PROJECT_STATUS
from agent_pbx.workerbee_project_route import WorkerBeeProjectScope, project_namespace
from agent_pbx.workerbee_projection import workerbee_binding_projection
from agent_pbx.workerbee_runtime_identity import runtime_fingerprint
from test_workerbee_edge_composition import (
    SWITCH,
    gateway,
    handled,
    issue,
    prepare,
    register,
)
from test_workerbee_edge_composition import edge_ca  # noqa: F401 - fixture dependency
from test_workerbee_edge_composition import qualified as qualified_peers  # noqa: F401 - fixture
from test_workerbee_gateway import git_repo

CONTROLLER = "local"
TRANSACTION = "a" * 24


class Interrupted(BaseException):
    """Leave the journal as a process interruption would."""


class AdoptionLab:
    def __init__(self, tmp_path, qualified):
        self.owner, self.config, self.repo = qualified
        self.db = tmp_path / "daemon.sqlite"
        self.legacy_handle = self.owner.handles["platform_debug"]
        self.route_file = tmp_path / "legacy-route.json"
        self.route_file.write_text(json.dumps({
            "backend": "platform_debug",
            "ready": True,
            "endpoint": "http://127.0.0.1:1/mcp",
            "server_name": "synthetic-debug",
            "server_version": "1",
        }))
        self.fence = threading.RLock()

    def app(self, *, managed=False, config=None):
        return create_app(ServerConfig(
            db_path=self.db,
            workerbee_managed_edge=(config or self.config) if managed else None,
            workerbee_trusted_direct_helper_bin=None,
        ))

    @staticmethod
    def cutover(app):
        return app.state.workerbee_runtime.cutover

    @staticmethod
    def adoption(app):
        return app.state.workerbee_switcher.durable.adoption

    @contextmanager
    def legacy_owner(self):
        # The legacy route has its own observation source and pins the original
        # physical owner. Neither the approval nor any edge pin is an input.
        with self.fence:
            raw = self.route_file.read_bytes()
            observed = self.owner.measure("platform_debug", self.legacy_handle, 1)
            yield LegacyDebugObservation(
                selection_fingerprint=runtime_fingerprint(json.loads(raw)),
                identity=observed.identity.model_copy(update={"route_sha256": hashlib.sha256(raw).hexdigest()}),
            )

    def approve(self, app):
        source = self.cutover(app).observe(json.loads(self.route_file.read_bytes()), reason="synthetic legacy")
        with self.legacy_owner() as legacy:
            return ManagedAdoptionApproval(
                transaction_id=TRANSACTION, controller=CONTROLLER, source=source, legacy=legacy,
                peers=AdoptionPeerPins(
                    oss=AdoptionPeerPin.from_peer(self.config.oss),
                    platform_debug=AdoptionPeerPin.from_peer(self.config.platform_debug),
                ),
                issued_at=time.time() - 1, expires_at=time.time() + 60,
            )

    def command(self, app, method, approval, *, controller=CONTROLLER, legacy_owner=None):
        return getattr(self.adoption(app), method)(
            approval if method != "cancel" else approval.transaction_id,
            controller=controller, legacy_owner=legacy_owner or self.legacy_owner,
        )

    def issue_legacy_lease(self, app, client, approval):
        register(client, self.repo, "qualified-test", "snapshot-import")
        service = app.state.workerbee_gateway
        source_sha = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()

        def runner(argv, **_):
            binding = argv[argv.index("--binding-id") + 1]
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "backend": "platform_debug", "runtime_workspace_path": f"/workspace/imports/{binding}",
                "content_sha256": hashlib.sha256(binding.encode()).hexdigest(),
                "source_commit": source_sha, "source_dirty": False, "receipt_path": f"/private/{binding}.json",
            }))

        service.workspace_service.helper_bin = "/synthetic"
        service.workspace_service.runner = runner
        policy = app.state.workerbee_workspace_policy.resolve_path_domain(
            agent_id="qualified-test", source_root=self.repo,
        )
        binding = service.workspace_service.prepare(
            runtime=approval.source, project="synthetic", source_root=self.repo,
            allowed_host_root=policy.allowed_host_root, workspace_policy_digest=policy.policy_digest,
        )
        lease, token = service.issue(
            agent_id="qualified-test", codex_session_id="synthetic", profile="observe-local",
            workspace_binding_id=binding.binding_id,
        )
        return {"gateway_url": f"/workerbee-mcp/{lease.lease_id}", "token": token}, lease, binding


@pytest.fixture(autouse=True)
def synthetic_legacy_posture(monkeypatch):
    monkeypatch.setenv("AGENT_PBX_WORKERBEE_PLATFORM_DEBUG_POSTURE", "loopback")


@pytest.fixture
def lab(tmp_path, qualified_peers):  # noqa: F811 - imported fixture
    return AdoptionLab(tmp_path, qualified_peers)


def test_adoption_requires_explicit_preparation_before_managed_mode(lab, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)
    managed = lab.app(managed=True)

    def forbid(*args):
        pytest.fail("Unapproved startup contacted a peer")

    monkeypatch.setattr(managed.state.workerbee_switcher.adapter, "verify_selection", forbid)
    with TestClient(managed) as client:
        cutover = lab.cutover(managed)
        assert cutover.selected() == approval.source
        assert cutover.publication() is None
        assert cutover.posture()["reason"] == "managed_edge_configuration_mismatch"
        assert handled(client.get(SWITCH))["selected"]["generation"] == 1


def test_project_enrollment_preserves_the_live_legacy_default(lab, tmp_path, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy) as client:
        approval = lab.approve(legacy)
        access, default_lease, default_binding = lab.issue_legacy_lease(legacy, client, approval)
        legacy.state.store.merge_agent_metadata(
            default_lease.agent_id, workerbee_binding_projection(default_lease, default_binding),
        )

    checkout = tmp_path / "scoped-checkout"
    git_repo(checkout)
    project_id = UUID(int=1)
    app = create_app(ServerConfig(
        db_path=lab.db,
        workerbee_managed_edge=replace(lab.config, manage_default=False),
        workerbee_project_scopes=(WorkerBeeProjectScope(project_id, checkout, ("scoped",), "oss"),),
    ))
    calls = []

    @asynccontextmanager
    async def native_stream(endpoint, **_):
        assert endpoint == approval.source.endpoint
        yield None, None, None

    class NativeSession:
        def __init__(self, *_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def initialize(self):
            return SimpleNamespace(
                serverInfo=SimpleNamespace(name="synthetic-debug", version="1"), meta={},
            )

        async def list_tools(self):
            return SimpleNamespace(tools=[
                Tool(name=name, inputSchema={"type": "object"}) for name in default_lease.allowed_tools
            ])

        async def call_tool(self, name, arguments, **_):
            calls.append((name, arguments))
            return CallToolResult(content=[], structuredContent={"data": {"default": True}})

    monkeypatch.setattr("agent_pbx.workerbee_gateway.streamablehttp_client", native_stream)
    monkeypatch.setattr("agent_pbx.workerbee_gateway.ClientSession", NativeSession)
    with TestClient(app) as client:
        assert lab.cutover(app).selected() == approval.source
        assert lab.cutover(app).posture()["admission"] == "open"
        default_gateway = app.state.workerbee_gateway
        assert default_gateway.load(default_lease.lease_id) == default_lease
        assert default_gateway.workspace_service.load(default_binding.binding_id) == default_binding
        default_gateway.require_scope(default_lease.agent_id, default_binding.binding_id)
        reply = handled(gateway(client, access, PROJECT_STATUS))
        assert reply["result"].get("structuredContent") == {"data": {"default": True}}, reply
        assert calls == [(PROJECT_STATUS, {"project": default_lease.project})]
        assert handled(client.get(f"/v1/projects/{project_id}/workerbee/route"))["selected"]["backend"] == "oss"
        scoped_name = project_namespace(project_id)
        with pytest.raises(WorkerBeeGatewayError, match="explicitly routed"):
            app.state.workerbee_projects.require_default_source(
                default_lease.agent_id, scoped_name.replace("-", "_"), default_binding.source_root,
            )
        for arguments in ({"namespace": scoped_name}, {"app": scoped_name + "/marker"}, {"app": scoped_name + "--marker"}):
            with pytest.raises(WorkerBeeGatewayError, match="explicitly routed"):
                default_gateway.prepare_arguments(default_lease, PROJECT_STATUS, arguments)


def test_adoption_drains_exact_legacy_owner_then_denies_old_gateway_lease(lab, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy) as client:
        approval = lab.approve(legacy)
        old_gateway, old_lease, old_binding = lab.issue_legacy_lease(legacy, client, approval)
        cutover = lab.cutover(legacy)
        entered = threading.Event()
        drain = cutover.drain

        def signal_drain(*args, **kwargs):
            entered.set()
            return drain(*args, **kwargs)

        monkeypatch.setattr(cutover, "drain", signal_drain)
        with ThreadPoolExecutor() as pool:
            with cutover.operation("synthetic_in_flight"):
                future = pool.submit(lab.command, legacy, "prepare", approval)
                assert entered.wait(5)
                assert cutover.posture()["admitted"] == 1
                assert cutover.journal(TRANSACTION)["phase"] == "adoption_draining"
                assert cutover.selected() == approval.source
                assert cutover.publication() is None and not future.done()
                with pytest.raises(WorkerBeeCutoverDraining):
                    with cutover.operation("new_work", inherit=False):
                        pytest.fail("Adoption admitted new work")
                with pytest.raises(WorkerBeeCutoverError, match="controller is unavailable"):
                    lab.command(legacy, "prepare", approval)
            prepared = future.result(timeout=5)
        assert prepared["source"] == approval.source.public_dict()
        assert prepared["phase"] == "adoption_prepared"
        assert cutover.posture()["admission"] == "draining"

    managed = lab.app(managed=True)
    with TestClient(managed) as client:
        cutover = lab.cutover(managed)
        assert cutover.selected() == approval.source
        assert cutover.posture()["admission"] == "draining"
        assert lab.owner.effects == []
        result = lab.command(managed, "publish", approval)
        assert result["phase"] == "adoption_verified" and result["after"]["generation"] == 2
        assert cutover.posture()["admission"] == "open"
        assert cutover.publication()["transport_identity_sha256"] == lab.config.platform_debug.server_sha256
        assert handled(gateway(client, old_gateway, PROJECT_STATUS), 409)["code"] == "WORKERBEE_BACKEND_REBIND_REQUIRED"
        assert lab.owner.reads == [] and lab.owner.effects == []
        assert managed.state.workerbee_gateway.load(old_lease.lease_id) == old_lease
        assert managed.state.workerbee_gateway.workspace_service.load(old_binding.binding_id) == old_binding
        for action, body in (
            ("apply", {"preview_token": "synthetic-invalid-token", "confirm_target": "platform_debug", "confirm_privileged": True}),
            ("rollback", {"confirm": True}),
        ):
            response = client.post(f"{SWITCH}/{action}", json={"transaction_id": TRANSACTION, **body})
            assert "outside ordinary switch actions" in handled(response, 409)["detail"]
        with pytest.raises(WorkerBeeCutoverError, match="phase or exact reviewed approval changed"):
            lab.command(managed, "publish", approval)

        fresh = handled(prepare(client, lab.repo, "snapshot-import"))
        new_lease = handled(issue(client, fresh))
        assert new_lease["lease"]["backend_generation"] == 2
        reply = handled(gateway(client, new_lease, CAPABILITIES))
        assert reply["result"]["structuredContent"]["data"]["surface"] == "managed-edge-read-only"


@pytest.mark.parametrize("drift", ("wrong_controller", "expired", "stale_source", "legacy_route", "legacy_posture"))
def test_adoption_refuses_inexact_legacy_prepare(lab, monkeypatch, drift):
    if drift == "legacy_posture":
        monkeypatch.setenv("AGENT_PBX_WORKERBEE_PLATFORM_DEBUG_POSTURE", "native_lan")
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)
        expected = approval.source
        controller = CONTROLLER
        if drift == "wrong_controller":
            controller = "foreign"
        elif drift == "expired":
            approval = replace(approval, issued_at=0, expires_at=1)
        elif drift == "stale_source":
            approval = replace(approval, source=replace(expected, reason="same fingerprint, different row"))
        elif drift == "legacy_route":
            lab.route_file.write_text(lab.route_file.read_text() + "\n")
        with pytest.raises(WorkerBeeCutoverError):
            lab.command(legacy, "prepare", approval, controller=controller)
        cutover = lab.cutover(legacy)
        assert cutover.selected() == expected
        assert cutover.posture()["admission"] == "open"
        assert cutover.latest() is None and cutover.publication() is None
        assert lab.owner.effects == []


def test_interrupted_preparation_resumes_explicitly_and_cancel_rechecks_legacy(lab, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)

        def interrupted(*args):
            raise Interrupted

        monkeypatch.setattr(lab.adoption(legacy), "_require_drained", interrupted)
        with pytest.raises(Interrupted):
            lab.command(legacy, "prepare", approval)
        assert lab.cutover(legacy).journal(TRANSACTION)["phase"] == "adoption_draining"

    managed = lab.app(managed=True)
    with TestClient(managed):
        with pytest.raises(WorkerBeeCutoverError, match="phase or exact reviewed approval changed"):
            lab.command(managed, "publish", approval)
        with pytest.raises(WorkerBeeCutoverError, match="legacy controller"):
            lab.command(managed, "cancel", approval)
        assert lab.cutover(managed).selected() == approval.source

    legacy = lab.app()
    with TestClient(legacy):
        cutover = lab.cutover(legacy)
        assert cutover.posture()["admission"] == "draining"
        with pytest.raises(WorkerBeeCutoverError, match="exact reviewed approval changed"):
            lab.command(legacy, "prepare", replace(approval, expires_at=approval.expires_at + 1))
        assert lab.command(legacy, "prepare", approval)["phase"] == "adoption_prepared"
        original = lab.route_file.read_bytes()
        lab.route_file.write_bytes(original + b"\n")
        with pytest.raises(WorkerBeeCutoverError, match="owner readback changed"):
            lab.command(legacy, "cancel", approval)
        assert cutover.posture()["admission"] == "draining"
        lab.route_file.write_bytes(original)
        with pytest.raises(WorkerBeeCutoverError, match="controller differs"):
            lab.command(legacy, "cancel", approval, controller="foreign")
        monkeypatch.setattr(lab.adoption(legacy), "clock", lambda: approval.expires_at)
        assert lab.command(legacy, "cancel", approval)["phase"] == "adoption_canceled"
        assert cutover.posture()["admission"] == "open"
        assert cutover.selected() == approval.source and cutover.publication() is None
        assert lab.owner.effects == []


@pytest.mark.parametrize("failure", ("wrong_pins", "replaced_debug", "expired_before_cas"))
def test_adoption_drift_under_managed_owner_keeps_g1_closed(lab, monkeypatch, failure):
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)
        lab.command(legacy, "prepare", approval)
    config = lab.config
    if failure == "wrong_pins":
        changed = config.oss.identity.model_copy(update={"artifact_sha256": "f" * 64})
        config = replace(config, oss=replace(config.oss, identity=changed))
    managed = lab.app(managed=True, config=config)
    with TestClient(managed):
        adoption = lab.adoption(managed)
        if failure == "replaced_debug":
            lab.owner.handles["platform_debug"] = lab.owner.new_handle("platform_debug", 2)
        if failure == "expired_before_cas":
            advance = lab.cutover(managed).advance

            def expire(*args, **kwargs):
                if kwargs.get("publish") is not None:
                    monkeypatch.setattr(adoption, "clock", lambda: approval.expires_at)
                return advance(*args, **kwargs)

            monkeypatch.setattr(lab.cutover(managed), "advance", expire)
        with pytest.raises(WorkerBeeCutoverError) as error:
            lab.command(managed, "publish", approval)
        assert error.value.code == {
            "wrong_pins": "WORKERBEE_ADOPTION_PEER_PINS",
            "replaced_debug": "WORKERBEE_EDGE_DRIFT",
            "expired_before_cas": "WORKERBEE_ADOPTION_APPROVAL_EXPIRED",
        }[failure]
        cutover = lab.cutover(managed)
        assert cutover.selected() == approval.source and cutover.publication() is None
        assert cutover.posture()["admission"] == "draining"
        assert lab.owner.effects == []


def test_post_publication_crash_and_clean_third_restart_keep_exact_g2(lab, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)
        lab.command(legacy, "prepare", approval)
    managed = lab.app(managed=True)
    with TestClient(managed):
        cutover = lab.cutover(managed)

        def interrupted(*args):
            raise Interrupted

        monkeypatch.setattr(lab.adoption(managed), "verify_published", interrupted)
        with pytest.raises(Interrupted):
            lab.command(managed, "publish", approval)
        assert cutover.posture()["admission"] == "draining"
        assert cutover.journal(TRANSACTION)["phase"] == "adoption_published"
        published, marker = cutover.selected(), cutover.publication()
        assert published.generation == 2

    wrong_mode = lab.app()
    with TestClient(wrong_mode):
        cutover = lab.cutover(wrong_mode)
        assert cutover.selected() == published and cutover.publication() == marker
        assert cutover.posture()["reason"] == "adoption_readback_required"
        with pytest.raises(WorkerBeeCutoverError, match="after publication"):
            lab.command(wrong_mode, "cancel", approval)

    for _ in range(2):
        restarted = lab.app(managed=True)
        with TestClient(restarted) as client:
            cutover = lab.cutover(restarted)
            assert cutover.posture()["admission"] == "open"
            assert cutover.journal(TRANSACTION)["phase"] == "adoption_verified"
            assert cutover.selected() == published and cutover.publication() == marker
            assert handled(client.get(SWITCH))["selected"]["generation"] == 2
            assert lab.owner.effects == []


def test_adoption_drain_timeout_and_uncertain_work_never_reopen(lab, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)
        cutover = lab.cutover(legacy)
        monkeypatch.setattr(lab.adoption(legacy), "drain_timeout", 0)
        with cutover.operation("synthetic_uncertain_effect") as ticket:
            with pytest.raises(WorkerBeeCutoverError, match="stays closed"):
                lab.command(legacy, "prepare", approval)
            assert cutover.posture()["admission"] == "draining"
            assert cutover.journal(TRANSACTION)["phase"] == "adoption_draining"
            ticket.dispatch()
        assert cutover.posture()["reason"] == "uncertain_operation"

    legacy = lab.app()
    with TestClient(legacy):
        cutover = lab.cutover(legacy)
        assert cutover.posture()["reason"] == "orphaned_operations"
        for action in ("prepare", "cancel"):
            with pytest.raises(WorkerBeeCutoverError, match="stays closed"):
                lab.command(legacy, action, approval)
        assert cutover.selected() == approval.source and cutover.publication() is None
        assert cutover.posture()["admission"] == "recovery_required"
        assert lab.owner.effects == []


def test_failed_fresh_readback_keeps_published_generation_held_until_exact_restart(lab, monkeypatch):
    legacy = lab.app()
    with TestClient(legacy):
        approval = lab.approve(legacy)
        lab.command(legacy, "prepare", approval)

    managed = lab.app(managed=True)
    with TestClient(managed):
        adoption = lab.adoption(managed)
        cutover = lab.cutover(managed)
        original = lab.owner.handles["platform_debug"]
        replacement = lab.owner.new_handle("platform_debug", 2)
        verify_published = adoption.verify_published

        def replace_before_final_readback(record):
            assert cutover.selected().generation == 2
            lab.owner.handles["platform_debug"] = replacement
            return verify_published(record)

        monkeypatch.setattr(adoption, "verify_published", replace_before_final_readback)
        with pytest.raises(WorkerBeeCutoverError, match="needs exact managed readback"):
            lab.command(managed, "publish", approval)
        assert cutover.posture()["reason"] == "adoption_readback_required"
        published, marker = cutover.selected(), cutover.publication()

    mismatched = lab.app(managed=True)
    with TestClient(mismatched):
        cutover = lab.cutover(mismatched)
        assert cutover.posture()["admission"] == "recovery_required"
        assert cutover.selected() == published and cutover.publication() == marker

    lab.owner.handles["platform_debug"] = original
    recovered = lab.app(managed=True)
    with TestClient(recovered):
        cutover = lab.cutover(recovered)
        assert cutover.posture()["admission"] == "open"
        assert cutover.journal(TRANSACTION)["phase"] == "adoption_verified"
        assert cutover.selected() == published and cutover.publication() == marker
        assert lab.owner.effects == []
