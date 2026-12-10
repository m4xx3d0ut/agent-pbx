"""Exercise real gateway admission and workspace pinning with two bounded fake peers."""

import asyncio
from dataclasses import replace
from hashlib import sha256
import threading
from uuid import UUID

import pytest

from agent_pbx.workerbee_edge_composition import (
    ManagedEdgeAdapter,
    ManagedEdgeConfig,
    ManagedEdgePeer,
    ManagedEdgeWorkspaceService,
)
from agent_pbx.workerbee_gateway import (
    WorkerBeeGatewayError,
    WorkerBeeGatewayProxy,
    WorkerBeeGatewayService,
)
from agent_pbx.workerbee_managed_edge import (
    CAPABILITIES,
    PROJECT_STATUS,
    SCHEMA,
    EdgeIdentity,
    EdgeObservation,
    EdgeProjectStatus,
    EdgeProof,
    EdgeReadResult,
    EffectResult,
    StageReceipt,
)
from agent_pbx.workerbee_project_route import WorkerBeeProjectRoute
from agent_pbx.workerbee_runtime import WorkerBeeRuntimeRegistry
from agent_pbx.workerbee_runtime_identity import make_runtime_selection
from test_workerbee_gateway import git_repo


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


class FixedPeerClient:
    """Replace only the TLS I/O. The stock managed adapter makes each request."""

    def __init__(self, peer, wire):
        self.peer, self.wire = peer, wire
        self.proof = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.proof = None

    def verify(self, expected):
        assert self.proof is None and expected == self.peer.identity
        with self.wire["lock"]:
            ordinal = len(self.wire["verifies"])
            self.wire["verifies"].append(expected)
        self.proof = EdgeProof(
            schema_version=SCHEMA,
            nonce=digest(f"nonce {ordinal}"),
            channel_sha256=digest(f"channel {ordinal}"),
            peer_sha256=self.peer.server_sha256,
            issued_ms=1,
            expires_ms=15001,
            observation=EdgeObservation(
                identity=expected, inventory_sha256=digest("fixed inventory")
            ),
        )
        return self.proof

    def consume(self, proof):
        assert self.proof is proof
        self.proof = None

    def read(self, request):
        self.consume(request.proof)
        tools = [CAPABILITIES, PROJECT_STATUS]
        status = None
        if request.operation == PROJECT_STATUS:
            observed = self.peer.identity
            with self.wire["lock"]:
                self.wire["dispatches"].append(
                    (observed.backend, observed.generation, request.project)
                )
            if self.wire["barrier"] is not None:
                self.wire["barrier"].wait(timeout=5)
            status = EdgeProjectStatus(project=request.project, state="idle")
        result = EdgeReadResult(tools=tools, status=status)
        result.check_scope(request)
        return result

    def stage(self, request):
        self.consume(request.proof)
        observation = request.proof.observation
        return EffectResult(
            observation=observation,
            stage=StageReceipt(
                binding_sha256=request.binding_sha256,
                source_sha256=request.source_sha256,
                stage_sha256=digest(request.binding_sha256),
                identity=observation.identity,
                runtime_workspace_path=request.runtime_workspace_path,
            ),
        )


def fixed_config(root, monkeypatch, wire):
    def peer(backend, generation, port, posture):
        return ManagedEdgePeer(
            endpoint=f"https://127.0.0.1:{port}/mcp",
            identity=EdgeIdentity(
                backend=backend,
                generation=generation,
                posture=posture,
                **{
                    f"{field}_sha256": digest(f"{backend} {field}")
                    for field in (
                        "handle",
                        "artifact",
                        "effective_config",
                        "route",
                        "runtime",
                    )
                },
            ),
            server_sha256=digest(f"{backend} server"),
            ca=root / "fixture-ca",
            cert=root / "fixture-cert",
            key=root / "fixture-key",
        )

    monkeypatch.setattr(
        ManagedEdgePeer, "client", lambda self: FixedPeerClient(self, wire)
    )
    return ManagedEdgeConfig(
        peer("oss", 1, 18001, "native"), peer("platform_debug", 2, 18002, "loopback")
    )


class Project:
    def __init__(self, root, name, number, config):
        self.name = name
        self.source = root / f"source-{name}"
        git_repo(self.source)
        self.project_id = UUID(int=number)
        self.registry = WorkerBeeRuntimeRegistry.for_daemon(root / f"scope-{name}")
        self.edge = ManagedEdgeAdapter(config, self.registry.selected)
        self.workspaces = ManagedEdgeWorkspaceService(
            root / f"bindings-{name}", edge=self.edge
        )
        self.gateway = WorkerBeeGatewayService(
            root / f"gateway-{name}",
            self.registry,
            self.workspaces,
            project_id=self.project_id,
            project_route=lambda: self.route,
        )
        self.proxy = WorkerBeeGatewayProxy(self.gateway)
        self.route = None

    @property
    def cutover(self):
        return self.registry.cutover

    def start(self):
        provenance, _, _ = self.edge.verify_selection("oss", 1)
        self.cutover.start()
        self.cutover.enable_serving()
        self.route = WorkerBeeProjectRoute(
            self.project_id,
            17,
            self.cutover.observe(provenance, reason="synthetic initial OSS"),
            self.name,
        )

    def publish_debug(self):
        """Fixture publisher. Scope, close/drain, CAS, readback and reopen are stock primitives."""
        source = self.route.runtime
        provenance, qualification, _ = self.edge.verify_selection("platform_debug", 2)
        target = make_runtime_selection(
            provenance, reason="synthetic verified Debug", generation=2
        )
        record = {"source": source.public_dict()}
        transaction, controller = "fixture-publication", "fixture-owner"
        with self.cutover.controller():
            self.cutover.preview(transaction, controller, record)
            self.cutover.claim(
                transaction, controller, phase="previewed", selection=source
            )
            assert self.cutover.drain(transaction, timeout=2)
            self.cutover.advance(
                transaction,
                "draining",
                "published",
                record,
                publish=target,
                expected_selection=source,
                transport_identity=qualification["transport_identity_sha256"],
            )
            observed, _, _ = self.edge.verify_selection("platform_debug", 2)
            assert (
                make_runtime_selection(observed, reason="readback").fingerprint
                == target.fingerprint
            )
            # The production follow-up must persist the route and revision in the
            # same CAS as the backend selection. This fixture publishes the view
            # under the original gate before reopening.
            self.route = replace(
                self.route, runtime=target, revision=self.route.revision + 1
            )
            self.cutover.advance(
                transaction,
                "published",
                "verified",
                record,
                reopen=True,
                expected_selection=target,
            )

    def issue(self):
        with self.registry.admission("workspace_prepare") as ticket:
            binding = self.workspaces.prepare(
                runtime=ticket.runtime,
                project=self.name,
                source_root=self.source,
            )
        return self.gateway.issue(
            agent_id=f"fixture-{self.name}",
            codex_session_id=f"session-{self.name}",
            profile="observe-local",
            workspace_binding_id=binding.binding_id,
        )

    def validate(self, lease, token):
        with self.registry.admission("gateway_auth", lease_id=lease.lease_id):
            return self.gateway.validate(lease.lease_id, token)

    async def status(self, lease, **arguments):
        result = await self.proxy.call_tool(lease, PROJECT_STATUS, arguments)
        return result.structuredContent["data"]


@pytest.fixture
def routes(tmp_path, monkeypatch):
    wire = {"lock": threading.Lock(), "verifies": [], "dispatches": [], "barrier": None}
    config = fixed_config(tmp_path, monkeypatch, wire)
    a = Project(tmp_path, "project-a", 1, config)
    b = Project(tmp_path, "project-b", 2, config)
    try:
        a.start()
        b.start()
        b.publish_debug()
        yield a, b, wire
    finally:
        a.cutover.stop()
        b.cutover.stop()


async def test_concurrent_project_endpoints_and_a_only_lease_invalidation(routes):
    a, b, wire = routes
    old_a, a_token = a.issue()
    lease_b, b_token = b.issue()
    assert (
        old_a.project_id,
        old_a.route_revision,
        old_a.backend,
        old_a.backend_generation,
    ) == (
        str(a.project_id),
        17,
        "oss",
        1,
    )
    assert (
        lease_b.project_id,
        lease_b.route_revision,
        lease_b.backend,
        lease_b.backend_generation,
    ) == (
        str(b.project_id),
        18,
        "platform_debug",
        2,
    )
    a.validate(old_a, a_token)
    b.validate(lease_b, b_token)
    wire["barrier"] = threading.Barrier(2)
    readings = await asyncio.gather(a.status(old_a), b.status(lease_b))
    wire["barrier"] = None
    assert readings == [
        {"project": a.name, "state": "idle"},
        {"project": b.name, "state": "idle"},
    ]
    assert sorted(wire["dispatches"]) == [
        ("oss", 1, a.name),
        ("platform_debug", 2, b.name),
    ]

    b_route = b.route
    b_lease_file = b.gateway._lease_path(lease_b.lease_id).read_bytes()
    a.publish_debug()
    before = len(wire["verifies"])
    with pytest.raises(WorkerBeeGatewayError) as stale:
        a.validate(old_a, a_token)
    assert stale.value.code == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
    with pytest.raises(WorkerBeeGatewayError):
        await a.status(old_a)
    assert len(wire["verifies"]) == before
    assert b.route == b_route
    assert b.gateway._lease_path(lease_b.lease_id).read_bytes() == b_lease_file
    assert b.validate(lease_b, b_token) == lease_b
    assert await b.status(lease_b) == {"project": b.name, "state": "idle"}

    lease_a, token_a = a.issue()
    assert (
        lease_a.lease_id != old_a.lease_id
        and lease_a.route_revision == old_a.route_revision + 1
    )
    assert lease_a.backend_generation == lease_b.backend_generation == 2
    assert lease_a.backend_instance_id == lease_b.backend_instance_id
    assert a.validate(lease_a, token_a) == lease_a
    assert await a.status(lease_a) == {"project": a.name, "state": "idle"}
    calls = len(wire["dispatches"])
    with pytest.raises(WorkerBeeGatewayError) as wrong_project:
        await a.status(lease_a, project=b.name)
    assert wrong_project.value.code == "WORKERBEE_PROJECT_SCOPE_MISMATCH"
    assert len(wire["dispatches"]) == calls


def test_project_revision_and_default_scope_are_independent_of_backend_generation(
    routes,
):
    a, _, wire = routes
    lease, token = a.issue()
    fallback = WorkerBeeGatewayService(a.gateway.state_root, a.registry, a.workspaces)
    default_lease, default_token = fallback.issue(
        agent_id="legacy",
        codex_session_id="legacy-session",
        profile="observe-local",
        workspace_binding_id=lease.workspace_binding_id,
    )
    assert lease.route_revision == 17
    a.route = replace(a.route, revision=18)
    before = len(wire["verifies"])
    with pytest.raises(WorkerBeeGatewayError) as stale:
        a.validate(lease, token)
    assert stale.value.code == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
    assert len(wire["verifies"]) == before

    # A compatibility gateway cannot silently treat a project lease as legacy.
    with a.registry.admission("gateway_auth", lease_id=lease.lease_id):
        with pytest.raises(WorkerBeeGatewayError) as wrong_scope:
            fallback.validate(lease.lease_id, token)
    assert wrong_scope.value.code == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
    assert len(wire["verifies"]) == before
    with a.registry.admission("gateway_auth", lease_id=default_lease.lease_id):
        assert fallback.validate(default_lease.lease_id, default_token) == default_lease
    legacy = default_lease.private_dict()
    assert "project_id" not in legacy and "route_revision" not in legacy
