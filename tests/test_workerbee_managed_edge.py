from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
import json
import os
import shutil
import ssl
import subprocess
import threading
import time

import pytest

from fastapi.testclient import TestClient

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.workerbee_managed_edge import (
    MCP_VERSION,
    PROJECT_STATUS,
    PROJECT_STATUS_COMPLETION_MS,
    PROJECT_TOOLS,
    PROOF_TTL_MS,
    EdgeClient,
    EdgeIdentity,
    EdgeObservation,
    EdgeProjectStatus,
    EdgeReadRequest,
    EdgeReadResult,
    EdgeRefusal,
    ManagedEdge,
    RestoreRequest,
    RestoreReview,
    StageReceipt,
    StageRequest,
)
from agent_pbx.workerbee_durable_switch import SCHEMA, WorkerBeeCutoverQualification
from agent_pbx.workerbee_runtime import runtime_fingerprint
from test_workerbee_cutover import FakeAdapter
from test_workerbee_gateway import git_repo


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def certificate_hash(cert: Path) -> str:
    return digest(ssl.PEM_cert_to_DER_cert(cert.read_text()))


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    root = tmp_path_factory.mktemp("ephemeral-edge-ca")
    assert shutil.which("openssl"), "the test requires local OpenSSL"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
        "-nodes", "-subj", "/CN=Disposable Edge Test CA", "-days", "1",
        "-keyout", str(root / "ca.key"), "-out", str(root / "ca.crt"),
    ], check=True, capture_output=True)
    return root


def mint(root, ca, name, usage):
    key, csr, cert, ext = (root / f"{name}.{suffix}" for suffix in ("key", "csr", "crt", "ext"))
    ext.write_text(f"extendedKeyUsage={usage}\nsubjectAltName=IP:127.0.0.1\n")
    subprocess.run([
        "openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
        "-nodes", "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(csr),
    ], check=True, capture_output=True)
    subprocess.run([
        "openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca / "ca.crt"),
        "-CAkey", str(ca / "ca.key"), "-set_serial", "0x" + os.urandom(16).hex(),
        "-days", "1", "-extfile", str(ext), "-out", str(cert),
    ], check=True, capture_output=True)
    return cert, key


class DisposableOwner:
    """Measure separate on-disk resources, with one exact handle under a fence."""

    def __init__(self, root):
        self.root = root
        self.lock = threading.RLock()
        self.current = "oss"
        self.generation = 1
        self.former = None
        self.former_path = None
        self.restore_review = None
        self.effects = []
        self.fail_restore_readback = False
        self.handles = {
            name: self.new_handle(name, 1) for name in ("oss", "platform_debug")
        }

    def new_handle(self, backend, revision):
        root = self.root / f"{backend}-{revision}"
        root.mkdir()
        (root / "artifact").write_bytes(f"synthetic artifact {backend}".encode())
        (root / "effective-config").write_bytes(f"running parameters {backend}".encode())
        (root / "route").write_bytes(f"fixed upstream route {backend}".encode())
        (root / "posture").write_text("native" if backend == "oss" else "loopback")
        (root / "runtime").write_bytes(f"independent runtime {backend} {revision}".encode())
        return root

    def measure(self, backend, root, generation):
        identity = root.stat()
        return EdgeObservation(
            identity=EdgeIdentity(
                backend=backend,
                handle_sha256=digest(f"{identity.st_dev}:{identity.st_ino}".encode()),
                generation=generation,
                artifact_sha256=digest((root / "artifact").read_bytes()),
                effective_config_sha256=digest((root / "effective-config").read_bytes()),
                route_sha256=digest((root / "route").read_bytes()),
                runtime_sha256=digest((root / "runtime").read_bytes()),
                posture=(root / "posture").read_text(),
            ),
            inventory_sha256=digest(json.dumps(sorted(p.name for p in root.glob("stage-*"))).encode()),
        )

    def switch(self):
        with self.lock:
            self.former_path = self.handles[self.current]
            self.former = self.measure(self.current, self.former_path, self.generation).identity
            self.current = "platform_debug"
            self.generation += 1

    def review_restore(self):
        with self.lock:
            current = observation(self)
            self.restore_review = RestoreReview(
                former=self.former, source_identity=current.identity,
                inventory_sha256=current.inventory_sha256,
            )

    def replace(self):
        with self.lock:
            self.handles[self.current] = self.new_handle(self.current, 2)

    @contextmanager
    def fence(self, backend):
        with self.lock:
            if backend != self.current:
                raise EdgeRefusal("fixed upstream is inactive")
            yield DisposableUpstream(self, backend, self.handles[backend])


class DisposableUpstream:
    def __init__(self, owner, backend, handle):
        self.owner = owner
        self.backend = backend
        self.handle = handle

    def observe(self):
        return self.owner.measure(self.backend, self.handle, self.owner.generation)

    def stage(self, request):
        path = self.handle / f"stage-{request.binding_sha256}"
        with path.open("xb") as f:
            f.write(request.source_sha256.encode())
        self.owner.effects.append(("stage", self.handle))

    def read_stage(self, request):
        actual = (self.handle / f"stage-{request.binding_sha256}").read_bytes()
        return StageReceipt(
            binding_sha256=request.binding_sha256, source_sha256=actual.decode(),
            stage_sha256=digest(actual), identity=self.observe().identity,
        )

    def approved_restore(self):
        return self.owner.restore_review

    def restore(self, request):
        former = self.owner.former_path
        assert former is not None
        if self.owner.measure(request.review.former.backend, former, request.review.former.generation).identity != request.review.former:
            raise EdgeRefusal("retained former handle drift")
        self.owner.handles[request.review.former.backend] = former
        self.owner.current = request.review.former.backend
        self.owner.generation += 1
        self.owner.restore_review = None
        self.owner.effects.append(("restore", former))
        if self.owner.fail_restore_readback:
            (former / "route").write_bytes(b"restoration route did not match")
        return self.owner.measure(request.review.former.backend, former, self.owner.generation)


class MCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    close_after_native_effect = False

    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/mcp"
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = request["method"]
        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": MCP_VERSION, "serverInfo": {"name": "disposable-edge", "version": "1"},
                "capabilities": {"tools": {}},
            }
        else:
            params = request["params"]
            try:
                evidence = self.server.edge.handle_tool(params["name"], params["arguments"], self.connection)
                response["result"] = {"content": [], "structuredContent": evidence}
            except EdgeRefusal:
                response["error"] = {"code": -32000, "message": "managed edge refusal"}
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if (
            self.close_after_native_effect
            and method == "tools/call"
            and params["name"] == PROJECT_TOOLS
            and params["arguments"]["tool"] is not None
        ):
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def serve(root, ca, owner, backend, clock):
    root.mkdir(mode=0o700)
    server_cert, server_key = mint(root, ca, backend + "-edge", "serverAuth")
    client_cert, client_key = mint(root, ca, backend + "-controller", "clientAuth")
    ca_cert = ca / "ca.crt"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_TICKET
    context.load_cert_chain(str(server_cert), str(server_key))
    context.load_verify_locations(cafile=str(ca_cert))
    context.verify_mode = ssl.CERT_REQUIRED
    server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
    server.daemon_threads = False
    server_fp = certificate_hash(server_cert)
    server.edge = ManagedEdge(
        root, client_sha256=certificate_hash(client_cert), server_sha256=server_fp,
        upstream=lambda: owner.fence(backend), clock=clock,
    )
    server.socket = context.wrap_socket(server.socket, server_side=True)
    (host, port) = server.server_address
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield SimpleNamespace(
            endpoint=f"https://{host}:{port}/mcp", server_sha256=server_fp,
            ca=ca_cert, cert=client_cert, key=client_key, clock=clock,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive() and server.socket.fileno() == -1


@pytest.fixture
def edges(tmp_path, ca):
    owner = DisposableOwner(tmp_path)
    clock = SimpleNamespace(value=1_800_000_000_000)
    def clock_fn():
        return clock.value

    with serve(tmp_path / "edge-oss", ca, owner, "oss", clock_fn) as oss:
        with serve(tmp_path / "edge-debug", ca, owner, "platform_debug", clock_fn) as debug:
            yield owner, clock, oss, debug


def client(peer, **overrides):
    return EdgeClient(**(vars(peer) | overrides))


def stage(proof):
    return StageRequest(proof=proof, binding_sha256=digest(b"binding"), source_sha256=digest(b"source"))


def observation(owner):
    return owner.measure(owner.current, owner.handles[owner.current], owner.generation)


def test_running_project_status_can_exceed_the_connect_timeout(edges, monkeypatch):
    owner, _, oss, _ = edges
    monkeypatch.setattr(DisposableUpstream, "read_tools",
                        lambda _: EdgeReadResult(tools=[PROJECT_STATUS]), raising=False)

    def status(_, project):
        time.sleep(3.2)
        return EdgeProjectStatus(project=project, state="running")

    monkeypatch.setattr(DisposableUpstream, "project_status", status, raising=False)
    with client(oss) as channel:
        proof = channel.verify(observation(owner).identity)
        request = EdgeReadRequest(proof=proof, operation=PROJECT_STATUS, project="cp2-project")
        assert channel.read(request).status == EdgeProjectStatus(project="cp2-project", state="running")
        assert channel.connection.sock.gettimeout() == 3
        with pytest.raises(EdgeRefusal):
            channel.read(request)


def test_project_status_reply_at_cutoff_is_refused_and_cannot_be_replayed(edges, monkeypatch):
    owner, clock, oss, _ = edges
    monkeypatch.setattr(DisposableUpstream, "read_tools",
                        lambda _: EdgeReadResult(tools=[PROJECT_STATUS]), raising=False)
    calls = []

    def status(_, project):
        calls.append(project)
        clock.value += PROJECT_STATUS_COMPLETION_MS
        return EdgeProjectStatus(project=project, state="running")

    monkeypatch.setattr(DisposableUpstream, "project_status", status, raising=False)
    with client(oss) as channel:
        proof = channel.verify(observation(owner).identity)
        request = EdgeReadRequest(proof=proof, operation=PROJECT_STATUS, project="cp2-project")
        with pytest.raises(EdgeRefusal):
            channel.read(request)
        assert channel.connection.sock.gettimeout() == 3
        with pytest.raises(EdgeRefusal, match="cutoff expired"):
            channel.read(request)
    assert calls == ["cp2-project"]


def test_stage_round_trip_and_exact_rollback(edges):
    owner, _, oss, debug = edges
    with client(oss) as channel:
        prior = channel.verify(observation(owner).identity)
        before = stage(prior)
        receipt = channel.stage(before)
        assert receipt.stage.stage_sha256 == digest(before.source_sha256.encode())
        assert receipt.observation == observation(owner)
        with pytest.raises(EdgeRefusal):
            channel.stage(before)
    owner.switch()
    owner.review_restore()
    with client(debug) as channel:
        proof = channel.verify(observation(owner).identity)
        abandoned = channel.verify(observation(owner).identity)
        receipt = channel.restore(
            RestoreRequest(proof=proof, review=owner.restore_review),
            former_peer=client(oss),
        )
        assert receipt.observation.identity.handle_sha256 == prior.observation.identity.handle_sha256
        assert receipt.observation.identity.generation == 3
        with pytest.raises(EdgeRefusal):
            channel.stage(stage(abandoned))
    with client(oss) as channel:
        with pytest.raises(EdgeRefusal, match="different TLS channel"):
            channel.stage(before)
        assert channel.verify(receipt.observation.identity).observation == receipt.observation
    assert [effect for effect, _ in owner.effects] == ["stage", "restore"]


@pytest.mark.parametrize("failure", ["replacement", "effective-config", "inventory", "expiry", "posture"])
def test_drift_or_expiry_has_no_stage_effect(edges, failure):
    owner, clock, oss, debug = edges
    if failure == "posture":
        owner.switch()
    with client(debug if failure == "posture" else oss) as channel:
        proof = channel.verify(observation(owner).identity)
        if failure == "posture":
            (owner.handles["platform_debug"] / "posture").write_text("native_lan")
        elif failure == "replacement":
            owner.replace()
        elif failure == "expiry":
            clock.value += PROOF_TTL_MS
        elif failure == "inventory":
            (owner.handles["oss"] / "stage-other").write_bytes(b"fixture inventory change")
        else:
            (owner.handles["oss"] / "effective-config").write_bytes(b"changed effective config")
        with pytest.raises(EdgeRefusal):
            channel.stage(stage(proof))
    assert not owner.effects


def test_wrong_peer_and_wrong_controller_are_denied(edges):
    owner, _, oss, debug = edges
    with pytest.raises(EdgeRefusal, match="server peer mismatch"):
        with client(oss, server_sha256=debug.server_sha256):
            pytest.fail("wrong peer passed connection admission")
    with client(oss, cert=debug.cert, key=debug.key) as channel:
        with pytest.raises(EdgeRefusal):
            channel.verify(observation(owner).identity)
    assert not owner.effects


class EdgeFixtureAdapter(FakeAdapter):
    """Keep daemon composition real with a fixture-local typed backend owner."""

    def __init__(self, owner, oss, debug):
        super().__init__("oss")
        self.owner = owner
        self.peers = {"oss": oss, "platform_debug": debug}
        self.pins = {
            backend: owner.measure(backend, path, 1).identity
            for backend, path in owner.handles.items()
        }

    def runtime(self, backend):
        return {
            **super().runtime(backend), "endpoint": self.peers[backend].endpoint,
            "server_name": "disposable-edge", "server_version": "1",
        }

    def discover(self):
        return self.runtime(self.owner.current)

    def cutover_qualification(self, backend):
        return self.measurement(self.pins[backend])

    def measurement(self, identity):
        backend = identity.backend
        return WorkerBeeCutoverQualification(
            SCHEMA, backend, identity.artifact_sha256, identity.effective_config_sha256,
            identity.route_sha256, runtime_fingerprint(self.runtime(backend)), self.peers[backend].server_sha256,
        )

    def activate(self, target):
        assert target == "platform_debug"
        self.owner.switch()

    def verify(self, target, **kwargs):
        expected = self.pins[target].model_copy(update={"generation": self.owner.generation})
        with client(self.peers[target]) as channel:
            proof = channel.verify(expected)
        evidence = self.measurement(proof.observation.identity)
        return {
            "verified": True, "after": self.runtime(proof.observation.identity.backend),
            "capability": {
                "ready": True,
                "workerbee_transport_identity_sha256": proof.peer_sha256,
            },
            "cutover_qualification": asdict(evidence),
        }

    def restore(self, target, **kwargs):
        assert target == "oss" and self.owner.former is not None
        expected = self.pins["platform_debug"].model_copy(update={"generation": self.owner.generation})
        with client(self.peers["platform_debug"]) as channel:
            proof = channel.verify(expected)
            channel.restore(
                RestoreRequest(proof=proof, review=self.owner.restore_review),
                former_peer=client(self.peers[target]),
            )
        return self.verify(target)


@pytest.mark.parametrize("restore_fails", [False, True])
def test_daemon_cutover_with_real_peer_and_exact_restore(tmp_path, edges, restore_fails):
    owner, _, oss, debug = edges
    app = create_app(ServerConfig(db_path=tmp_path / "private-daemon.sqlite"))
    adapter = EdgeFixtureAdapter(owner, oss, debug)
    switcher = app.state.workerbee_switcher
    switcher.adapter = switcher.durable.adapter = adapter
    cutover = switcher.cutover
    repo = tmp_path / "checkout"
    git_repo(repo)
    with TestClient(app) as daemon:
        cutover.observe(adapter.verify("oss")["after"], reason="disposable peer")
        prepared = daemon.post("/v2/agents/synthetic/workerbee/workspaces", json={
            "project": "synthetic", "source_root": str(repo), "source_mode": "native-direct",
        })
        assert prepared.status_code == 200, prepared.text
        issued = daemon.post("/v2/agents/synthetic/workerbee/leases", json={
            "profile": "observe-local", "workspace_binding_id": prepared.json()["binding_id"],
        })
        assert issued.status_code == 200, issued.text
        lease = issued.json()

        def refuse_old_lease():
            response = daemon.post(
                lease["gateway_url"], headers={"Authorization": f"Bearer {lease['token']}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 409
            return response.json()["code"]

        preview = daemon.post("/v1/workerbee/switch/preview", json={"target": "platform_debug"})
        assert preview.status_code == 200, preview.text
        plan = preview.json()
        result = daemon.post("/v1/workerbee/switch/apply", json={
            "transaction_id": plan["transaction_id"], "preview_token": plan["preview_token"],
            "confirm_target": "platform_debug", "confirm_privileged": True,
        })
        assert result.status_code == 200, result.text
        assert result.json()["phase"] == "verified" and cutover.selected().generation == 2
        assert refuse_old_lease() == "WORKERBEE_BACKEND_REBIND_REQUIRED"

        owner.review_restore()
        owner.fail_restore_readback = restore_fails
        rollback = daemon.post("/v1/workerbee/switch/rollback", json={
            "transaction_id": plan["transaction_id"], "confirm": True,
        })
        after = daemon.get("/v1/workerbee/switch").json()
        if restore_fails:
            assert rollback.status_code == 409
            assert after["admission"]["admission"] == "recovery_required"
            assert cutover.selected().backend == "platform_debug" and cutover.selected().generation == 2
            assert refuse_old_lease() == "WORKERBEE_CUTOVER_CLOSED"
            assert daemon.post("/v2/agents/synthetic/workerbee/workspaces", json={
                "project": "synthetic", "source_root": str(repo), "source_mode": "snapshot-import",
            }).status_code == 409
        else:
            assert rollback.status_code == 200, rollback.text
            assert rollback.json()["phase"] == "rolled_back"
            assert after["admission"]["admission"] == "open"
            assert cutover.selected().backend == "oss" and cutover.selected().generation == 3
            assert refuse_old_lease() == "WORKERBEE_BACKEND_REBIND_REQUIRED"
        assert [effect for effect, _ in owner.effects] == ["restore"]


def test_rollback_requires_exact_former_and_fresh_inventory(edges):
    owner, _, oss, debug = edges
    owner.switch()
    owner.review_restore()
    with client(debug) as channel:
        proof = channel.verify(observation(owner).identity)
        assert owner.former is not None
        forged_former = owner.former.model_copy(update={"handle_sha256": digest(b"replacement")})
        for former, inventory in (
            (forged_former, proof.observation.inventory_sha256),
            (owner.former, digest(b"old inventory")),
        ):
            with pytest.raises(EdgeRefusal):
                channel.restore(
                    RestoreRequest(proof=proof, review=owner.restore_review.model_copy(
                        update={"former": former, "inventory_sha256": inventory},
                    )),
                    former_peer=client(oss),
                )
    assert owner.generation == 2 and not owner.effects


def test_fresh_channel_proof_cannot_replace_stale_inventory_review(edges):
    owner, _, oss, debug = edges
    owner.switch()
    owner.review_restore()
    reviewed = owner.restore_review
    with client(debug) as channel:
        first = channel.verify(observation(owner).identity)
        channel.stage(stage(first))
        fresh = channel.verify(observation(owner).identity)
        assert fresh.observation.inventory_sha256 != reviewed.inventory_sha256
        with pytest.raises(EdgeRefusal):
            channel.restore(RestoreRequest(proof=fresh, review=reviewed), former_peer=client(oss))
    assert [effect for effect, _ in owner.effects] == ["stage"]
    assert owner.current == "platform_debug" and owner.generation == 2


def test_shipped_composition_retains_legacy_adapter(tmp_path):
    from agent_pbx.workerbee_backend_adapter import LegacyWorkerBeeBackendAdapter

    app = create_app(ServerConfig(db_path=tmp_path / "legacy.sqlite"))
    switcher = app.state.workerbee_switcher
    assert isinstance(switcher.adapter, LegacyWorkerBeeBackendAdapter)
    assert switcher.durable.adapter is switcher.adapter
    assert not hasattr(switcher.adapter, "cutover_qualification")
    assert next(
        descriptor for descriptor in switcher.adapter.descriptors() if descriptor.backend == "user_appliance"
    ).qualification == "unavailable"
