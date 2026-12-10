"""Scoped effects through the real CP4 ASGI gateway, cutover and edge journal."""

import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
import socket
import threading

import pytest

from agent_pbx import workerbee_managed_edge as wire
from agent_pbx.workerbee_edge_composition import ManagedEdgePeer
from agent_pbx.workerbee_managed_edge import (
    CAPABILITIES, EXEC, OSS_EFFECT, PROJECT_STATUS, SESSION_START, EdgeClient, EdgeObservation,
    EdgeProjectStatus, EdgeReadResult, EdgeRefusal, ManagedEdge, OssEffectRequest,
    OssEffectScope, OssExec, OssSessionStart, PROOF_TTL_MS, now_ms,
)
from agent_pbx.workerbee_oss_effects import ReleasedOssEffects, ResidentWorkload, StockOssRetirement
from agent_pbx.workerbee_project_route import project_namespace
from test_workerbee_project_cutover import A, B, Lab, apply, idle, preview, status
from test_workerbee_project_routes import FixedPeerClient, digest
from test_workerbee_selector_integration import expect, gateway


class StockFixture:
    """Owner fixture with independent scope, native runtime and callback observations."""

    def __init__(self, identity):
        self.identity = identity
        self.lock = threading.RLock()
        self.scopes = {}
        self.tested = frozenset((SESSION_START, EXEC))
        self.calls = []
        self.windows = []
        self.retirements = []
        self.fault = None
        self.offset_ms = 0
        self.in_call = None

    def clock(self):
        return now_ms() + self.offset_ms

    @contextmanager
    def fence(self):
        with self.lock:
            yield self

    @property
    def oss_effects(self):
        return ReleasedOssEffects(self, tested=self.tested, clock=self.clock)

    def observe(self):
        return EdgeObservation(identity=self.identity, inventory_sha256=digest("fixture inventory"))

    def read_tools(self):
        return EdgeReadResult(tools=[CAPABILITIES, PROJECT_STATUS])

    def project_status(self, project):
        return EdgeProjectStatus(project=project, state="idle")

    def scoped_binding(self, project_id):
        return self.scopes.get(project_id)

    def session_mode(self, project):
        return "start" if self.fault == "non-lazy" else "lazy"

    @staticmethod
    def runtime_namespace(project):
        return "workerbee-123456789abc-" + project

    def resident_workload(self, project, app, deadline_ms):
        assert self.clock() < deadline_ms
        container_id = digest(project + app)
        prefix = ("nerdctl", "--namespace", self.runtime_namespace(project), "exec", container_id[:12])
        return ResidentWorkload(
            project, app, "workerbee-foreign" if self.fault == "namespace" else self.runtime_namespace(project),
            digest("owner"), container_id, digest("image"), 123,
            999 if self.fault == "task-replaced" and self.calls else 456,
            2 if self.fault == "multiple" else 1,
            self.fault != "unhealthy", prefix, container_id[:12],
        )

    def require_stock_window(self, scope, window):
        assert self.lock._is_owned() and self.clock() < window.dispatch_deadline_ms
        assert self.scopes[scope.project_id] == scope
        if self.fault == "owner-window":
            raise EdgeRefusal("modeled owner teardown reserve unavailable")

    def call_stock(self, tool, arguments, window):
        assert self.clock() < window.dispatch_deadline_ms
        self.calls.append((tool, dict(arguments)))
        self.windows.append(window)
        if self.in_call is not None:
            self.in_call()
        kind = "Exec" if tool == EXEC else "SessionStart"
        envelope = {"api_version": "workerbee.mcp/v1", "kind": kind, "project": arguments["project"]}
        if tool == SESSION_START:
            return dict(envelope, ok=True, error=None, data={
                "project": arguments["project"], "cwd": arguments["cwd"], "browser_opened": False,
                "explicit_project": True, "mode": "lazy", "git_root": arguments["cwd"],
                "source_binding": {
                    "schema": "workerbee.native-direct-binding/v1", "state": "bound", "source_mode": "native-direct",
                    "project": arguments["project"], "execution_lane": "native-local",
                    "workspace_id": arguments["project"],
                    "checkout": {"path_sha256": sha256(arguments["cwd"].encode()).hexdigest()},
                },
                "project_status": {"running": False},
            })
        workload = self.resident_workload(arguments["project"], arguments["app"], window.completion_deadline_ms)
        if self.fault == "late":
            self.offset_ms += window.completion_deadline_ms - self.clock() + 1
        elif self.fault == "long":
            self.offset_ms += 52_000
        elif self.fault == "transport":
            raise TimeoutError("modeled stock response lost")
        nonzero = self.fault in {"nonzero", "nonzero-large", "nonzero-mismatch"}
        result = {
            "source": "containerd", "resolved_app": arguments["app"],
            "resolved_namespace": arguments["namespace"],
            "cmd": [*workload.exec_prefix, *arguments["command"]],
            "returncode": 17 if nonzero else 0,
            "stdout": "fixture-marker", "stderr": "fixture-error" if nonzero else "",
        }
        if self.fault == "nonzero-large":
            result.update(stdout="é" * 1200, stderr="a" * 2047 + "€")
        if self.fault == "nonzero-mismatch":
            result["cmd"] = ["different-helper"]
        if nonzero:
            return dict(envelope, ok=False, data={"agent_feedback": {}}, error={
                "code": "EXEC_COMMAND_FAILED", "details": result, "retryable": False,
            })
        return dict(envelope, ok=True, data=result, error=None)

    def retire_stock(self, scope, window):
        assert self.lock._is_owned()
        self.retirements.append((scope, window))
        return StockOssRetirement(
            nonce=digest("different run") if self.fault == "bad-retirement" else window.nonce,
            scope=scope, state="drained" if self.fault in {"late", "transport"} else "completed",
            observed_ms=self.clock(), witness_sha256=digest("measured independent retirement"),
        )


class WireClient(EdgeClient):
    """Use both stock typed ends and the real proof journal, model TLS I/O only."""

    counter = 0

    def __init__(self, peer, responder, owner):
        self.server_sha256 = peer.server_sha256
        type(self).counter += 1
        self.channel = digest(f"private test channel {self.counter}")
        self.clock = owner.clock
        self.oss_session_start_completion_ms = peer.oss_session_start_completion_ms
        sock = SimpleNamespace(peer=responder.client_sha256, channel=self.channel, timeout=3)
        sock.gettimeout = lambda: sock.timeout
        sock.settimeout = lambda seconds: setattr(sock, "timeout", seconds)
        sock.shutdown = lambda _: None
        self.connection = SimpleNamespace(sock=sock)
        self.responder = responder
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.sock = None

    def _rpc(self, method, params, **kwargs):
        assert method == "tools/call"
        self.sent.append(params)
        payload = self.responder.handle_tool(params["name"], params["arguments"], self.connection.sock)
        return {"structuredContent": payload}


@pytest.fixture
def lab(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING", "trusted-workbench")
    fixture = Lab(tmp_path, monkeypatch)
    client_budget, server_budget = getattr(request, "param", (2_500, 2_500))
    fixture.edge = replace(fixture.edge, oss=replace(
        fixture.edge.oss, scoped_oss_effects=True, oss_session_start_completion_ms=client_budget,
    ))
    fixture.scopes = (fixture.scopes[0], replace(fixture.scopes[1], initial_backend="oss"))
    owner = StockFixture(fixture.edge.oss.identity)
    peer_root = tmp_path / "private-edge"
    peer_root.mkdir(mode=0o700)
    responder = ManagedEdge(
        peer_root, client_sha256=digest("client"), server_sha256=fixture.edge.oss.server_sha256,
        upstream=owner.fence, clock=owner.clock, oss_session_start_completion_ms=server_budget,
    )
    monkeypatch.setattr(wire, "tls_peer", lambda sock, **_: (sock.peer, sock.channel))
    monkeypatch.setattr(ManagedEdgePeer, "client", lambda peer:
        WireClient(peer, responder, owner) if peer.identity.backend == "oss"
        else FixedPeerClient(peer, fixture.wire))
    return fixture, owner, responder


async def register(client, app, fixture, name):
    root = fixture.sources[name]
    store = app.state.workerbee_access_policy.store
    expect(await client.post("/v1/agents/register", json={
        "agent_id": name, "agent_type": "operator", "project": "private-oss-effects",
        "metadata": {"cwd": str(root), "operator_authority_profile": "scoped-edit"},
    }))
    policy = app.state.workerbee_workspace_policy.resolve_path_domain(agent_id=name, source_root=root)
    store.merge_agent_metadata(name, {"workerbee_workspace_policy_digest": policy.policy_digest})


async def bind(client, owner, name, root, project_id, profile="trusted-workbench"):
    expect(await client.put(f"/v2/agents/{name}/workerbee/access-profile",
                            json={"access_profile": profile, "source_mode": "native-direct"}))
    payload = expect(await client.post(f"/v2/agents/{name}/workerbee/workspaces",
                                      json={"source_mode": "native-direct"}))
    scope = OssEffectScope(
        project_id=str(project_id), route_revision=1, project=project_namespace(project_id),
        binding_id=payload["binding_id"], path_domain_sha256=payload["path_domain"]["receipt_sha256"],
        checkout=str(root), cwd=str(root),
    )
    owner.scopes[str(project_id)] = scope
    lease = await issue(client, name, scope, profile)
    return scope, lease


async def issue(client, name, scope, profile):
    return expect(await client.post(f"/v2/agents/{name}/workerbee/leases",
                    json={"profile": profile, "workspace_binding_id": scope.binding_id, "ttl_seconds": 600}))


async def call(client, lease, tool, **arguments):
    return expect(await gateway(client, lease, "tools/call", name=tool, arguments=arguments))["result"]


async def catalog(client, lease):
    return {t["name"] for t in expect(await gateway(client, lease))["result"]["tools"]}


@pytest.mark.parametrize("close_after_effect", [False, True])
async def test_allowed_calls_advertisement_and_existing_lease(lab, monkeypatch, close_after_effect):
    if close_after_effect:
        rpc = WireClient._rpc

        def close_after_reply(client, method, params, **kwargs):
            result = rpc(client, method, params, **kwargs)
            if params["name"] == OSS_EFFECT:
                def closed(_):
                    raise OSError("effect connection closed after reply")

                client.connection.sock.settimeout = closed
                client.connection.sock = None
            return result

        monkeypatch.setattr(WireClient, "_rpc", close_after_reply)
    fixture, owner, _ = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        await register(client, app, fixture, "b")
        owner.tested = frozenset()
        a, old = await bind(client, owner, "a", fixture.sources["a"], A)
        owner.tested = frozenset((SESSION_START, EXEC))
        _, read_only = await bind(client, owner, "b", fixture.sources["b"], B, "observe-local")
        assert await catalog(client, old) == await catalog(client, read_only) == {CAPABILITIES, PROJECT_STATUS}
        assert (await call(client, old, EXEC, app="marker", command=["/bin/echo"]))["isError"]
        allowed = await issue(client, "a", a, "trusted-workbench")
        assert await catalog(client, allowed) == {CAPABILITIES, PROJECT_STATUS, SESSION_START, EXEC}
        capabilities = await call(client, allowed, CAPABILITIES)
        assert set(capabilities["structuredContent"]["data"]["mcp_tools"]) == await catalog(client, allowed)
        session = await call(client, allowed, SESSION_START, goal="fixture")
        assert session["structuredContent"]["data"] == {
            "running": False, "project": a.project, "cwd": a.cwd, "source_mode": "native-direct",
        }
        result = await call(client, allowed, EXEC, app="marker", command=["/bin/echo", "fixture"])
        assert result["structuredContent"]["data"]["stdout"] == "fixture-marker"
        assert owner.calls == [
            (SESSION_START, {"cwd": a.cwd, "goal": "fixture", "project": a.project, "open_dashboard": False}),
            (EXEC, {"project": a.project, "namespace": a.project, "app": "marker",
                    "command": ["/bin/echo", "fixture"]}),
        ]
        assert (await call(client, read_only, SESSION_START))["isError"]


async def test_crossed_route_and_current_policy_held_before_stock(lab):
    fixture, owner, _ = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        await register(client, app, fixture, "b")
        a, lease_a = await bind(client, owner, "a", fixture.sources["a"], A)
        b, lease_b = await bind(client, owner, "b", fixture.sources["b"], B)
        expect(await gateway(client, lease_b, "tools/call", token=lease_a["token"],
                             name=EXEC, arguments={"app": "marker", "command": ["/bin/echo"]}), 403)
        for args in ({"namespace": b.project}, {"project": b.project}, {"app": f"{b.project}/marker"}):
            assert (await call(client, lease_a, EXEC, **({"app": "marker", "command": ["/bin/echo"]} | args)))["isError"]
        expect(await client.put("/v2/agents/a/workerbee/access-profile",
                               json={"source_mode": "snapshot-import"}))
        assert await catalog(client, lease_a) == {CAPABILITIES, PROJECT_STATUS}
        assert (await call(client, lease_a, SESSION_START))["isError"]
        expect(await client.put("/v2/agents/a/workerbee/access-profile",
                               json={"access_profile": "observe-local", "source_mode": "native-direct"}))
        assert await catalog(client, lease_a) == {CAPABILITIES, PROJECT_STATUS}
        assert (await call(client, lease_a, SESSION_START))["isError"]
        assert not owner.calls
        result = await apply(client, A, await preview(client, A, 1, "platform_debug"))
        assert result["revision"] == 2
        expect(await gateway(client, lease_a, "tools/call", name=SESSION_START, arguments={}), 409)
        idle(await status(client, lease_b, b.project), b.project)


@pytest.mark.parametrize("fault", ["namespace", "unhealthy", "multiple", "scope-drift", "non-lazy", "owner-window"])
async def test_pre_dispatch_refusal_releases_project_reservation(lab, fault):
    fixture, owner, _ = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        a, lease = await bind(client, owner, "a", fixture.sources["a"], A)
        if fault == "scope-drift":
            owner.scopes[str(A)] = a.model_copy(update={"path_domain_sha256": digest("different source")})
        else:
            owner.fault = fault
        if fault == "non-lazy":
            assert await catalog(client, lease) == {CAPABILITIES, PROJECT_STATUS, EXEC}
            result = await call(client, lease, SESSION_START)
        else:
            result = await call(client, lease, EXEC, app="marker", command=["/bin/echo"])
        assert result["isError"]
        assert not owner.calls and not owner.retirements
        service = app.state.workerbee_projects.by_id[A]
        assert service.cutover.posture()["admission"] == "open"


@pytest.mark.parametrize("fault", ["task-replaced", "late", "nonzero-mismatch", "bad-retirement", "transport"])
async def test_uncertain_effect_holds_only_A_across_restart(lab, fault):
    fixture, owner, responder = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        await register(client, app, fixture, "b")
        a, lease_a = await bind(client, owner, "a", fixture.sources["a"], A)
        b, lease_b = await bind(client, owner, "b", fixture.sources["b"], B)
        owner.fault = fault
        result = await call(client, lease_a, EXEC, app="marker", command=["/bin/echo"])
        assert result["isError"]
        assert responder._oss_scope_held(a) and not responder._oss_scope_held(b)
        assert len(owner.calls) == len(owner.retirements) == 1
        assert app.state.workerbee_projects.by_id[A].cutover.posture()["admission"] == "recovery_required"
        idle(await status(client, lease_b, b.project), b.project)
    owner.fault = None
    async with fixture.serve() as (client, _):
        expect(await gateway(client, lease_a, "tools/call", name=EXEC,
                             arguments={"app": "marker", "command": ["/bin/echo"]}), 409)
        idle(await status(client, lease_b, b.project), b.project)
        assert len(owner.calls) == 1


async def test_proof_is_same_channel_and_consumed_once(lab):
    fixture, owner, responder = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        a, _ = await bind(client, owner, "a", fixture.sources["a"], A)
    with fixture.edge.oss.client() as first, fixture.edge.oss.client() as second:
        request = OssEffectRequest(
            proof=first.verify(owner.identity), scope=a,
            call=OssExec(app="marker", command=["/bin/echo"]), completion_deadline_ms=owner.clock() + 60_000,
        )
        with pytest.raises(EdgeRefusal, match="native proof channel"):
            second._tool(OSS_EFFECT, request)  # Peer independently rejects the wrong transport.
        assert first.oss_effect(request).outcome == "completed"
        with pytest.raises(EdgeRefusal, match="already used"):
            first.oss_effect(request)
        stale = request.model_copy(update={"proof": second.verify(owner.identity)})
        owner.offset_ms += PROOF_TTL_MS
        with pytest.raises(EdgeRefusal, match="cutoff expired"):
            second.oss_effect(stale)
        with pytest.raises(EdgeRefusal, match="dispatch expired"):
            second._tool(OSS_EFFECT, stale)
    assert len(owner.calls) == 1
    assert not responder._oss_scope_held(a)


async def test_in_flight_stock_effect_keeps_cutover_reservation(lab):
    fixture, owner, _ = lab
    entered, release = threading.Event(), threading.Event()

    def wait_in_effect():
        entered.set()
        assert release.wait(2)

    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        _, lease = await bind(client, owner, "a", fixture.sources["a"], A)
        cutover = app.state.workerbee_projects.by_id[A].cutover
        runtime = cutover.selected()
        with cutover.controller():
            cutover.preview("test-drain", "test-owner", {"source": runtime.public_dict()})
        owner.in_call = wait_in_effect
        pending = asyncio.create_task(call(client, lease, EXEC, app="marker", command=["/bin/echo"]))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            with cutover.controller():
                cutover.claim("test-drain", "test-owner", phase="previewed", selection=runtime)
                assert cutover.posture()["admitted"] == 1
                assert not await asyncio.to_thread(cutover.drain, "test-drain", timeout=0.02)
                release.set()
                result = await asyncio.wait_for(pending, 3)
                assert result["structuredContent"]["data"]["stdout"] == "fixture-marker"
                assert cutover.drain("test-drain", timeout=0.1)
        finally:
            release.set()
            await pending


def test_absolute_cutoff_revokes_only_the_effect_socket(lab):
    fixture, owner, _ = lab
    with fixture.edge.oss.client() as client:
        proof = client.verify(owner.identity)
        owner_socket, held_peer = socket.socketpair()
        with owner_socket, held_peer:
            client.connection.sock = owner_socket
            scope = OssEffectScope(
                project_id=str(A), route_revision=1, project=project_namespace(A),
                binding_id="wb-" + "f" * 32, path_domain_sha256=digest("checkout"),
                checkout=str(fixture.sources["a"]), cwd=str(fixture.sources["a"]),
            )
            request = OssEffectRequest(proof=proof, scope=scope,
                                       call=OssExec(app="marker", command=["/bin/echo"]),
                                       completion_deadline_ms=now_ms() + 80)

            def incomplete_reply(name, payload):
                assert name == OSS_EFFECT and payload == request
                owner_socket.settimeout(1)
                assert owner_socket.recv(1) == b"x"
                assert owner_socket.recv(1) == b""
                raise EdgeRefusal("effect channel cutoff")

            client._tool = incomplete_reply
            held_peer.sendall(b"x")
            with pytest.raises(EdgeRefusal, match="effect channel cutoff"):
                client.oss_effect(request)
            assert now_ms() >= request.completion_deadline_ms - 1
            assert held_peer.recv(1) == b""


@pytest.mark.parametrize("fault", ["nonzero", "nonzero-large"])
async def test_confirmed_nonzero_settles_with_actual_exit_status(lab, fault):
    fixture, owner, responder = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        scope, lease = await bind(client, owner, "a", fixture.sources["a"], A)
        owner.fault = fault
        result = await call(client, lease, EXEC, app="marker", command=["/bin/echo"])
        payload = result["structuredContent"]
        assert result["isError"] and payload["ok"] is False
        assert payload["error"] == {"code": "EXEC_COMMAND_FAILED", "retryable": False}
        data = payload["data"]
        assert data["returncode"] == 17 and data["project"] == scope.project
        if fault == "nonzero-large":
            assert data["output_truncated"] is True
            assert data["stdout"] == "é" * 1024 and data["stderr"] == "a" * 2047
        else:
            assert data["output_truncated"] is False
            assert data["stdout"] == "fixture-marker" and data["stderr"] == "fixture-error"
        assert len(owner.calls) == len(owner.retirements) == 1
        assert not responder._oss_scope_held(scope)
        assert app.state.workerbee_projects.by_id[A].cutover.posture()["admission"] == "open"


async def test_exec_completes_after_proof_expiry_under_same_owner(lab):
    fixture, owner, responder = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        scope, lease = await bind(client, owner, "a", fixture.sources["a"], A)
        owner.fault = "long"
        result = await call(client, lease, EXEC, app="marker", command=["/bin/echo"])
        assert result["structuredContent"]["data"]["returncode"] == 0
        window, = owner.windows
        assert window.dispatch_deadline_ms < owner.clock() < window.completion_deadline_ms
        assert owner.retirements == [(scope, window)]
        assert not responder._oss_scope_held(scope)
        assert app.state.workerbee_projects.by_id[A].cutover.posture()["admission"] == "open"


@pytest.mark.parametrize("lab", [(2_500, 2_500), (60_000, 60_000)], indirect=True)
async def test_session_start_uses_owner_configured_completion(lab):
    fixture, owner, responder = lab
    budget = fixture.edge.oss.oss_session_start_completion_ms
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        scope, lease = await bind(client, owner, "a", fixture.sources["a"], A)

        def stock_completion():
            window = owner.windows[-1]
            assert 0 < window.completion_deadline_ms - owner.clock() <= budget
            owner.offset_ms += 20_000 if budget == 60_000 else 100

        owner.in_call = stock_completion
        result = await call(client, lease, SESSION_START)
        assert result["structuredContent"]["data"]["running"] is False
        window, = owner.windows
        assert (owner.clock() > window.dispatch_deadline_ms) == (budget == 60_000)
        assert owner.clock() < window.completion_deadline_ms
        assert owner.retirements == [(scope, window)]
        assert not responder._oss_scope_held(scope)
        assert app.state.workerbee_projects.by_id[A].cutover.posture()["admission"] == "open"


@pytest.mark.parametrize("lab", [(2_500, 60_000), (60_000, 2_500), (60_000, 60_000)], indirect=True)
async def test_session_start_requires_matching_caps_and_fresh_dispatch(lab):
    fixture, owner, responder = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        scope, _ = await bind(client, owner, "a", fixture.sources["a"], A)
    budget = fixture.edge.oss.oss_session_start_completion_ms
    matching = budget == responder.oss_session_start_completion_ms
    with fixture.edge.oss.client() as client:
        proof = client.verify(owner.identity)
        assert proof.expires_ms - proof.issued_ms == 15_000
        request = OssEffectRequest(
            proof=proof, scope=scope, call=OssSessionStart(goal="inert"),
            completion_deadline_ms=proof.issued_ms + (60_000 if matching else 2_500),
            session_start_completion_ms=60_000 if budget == 60_000 else None,
        )
        if matching:
            owner.offset_ms += PROOF_TTL_MS
            with pytest.raises(EdgeRefusal, match="cutoff expired"):
                client.oss_effect(request)
            assert len(client.sent) == 1  # Only Verify was sent.
            with pytest.raises(EdgeRefusal, match="dispatch expired"):
                client._tool(OSS_EFFECT, request)
        else:
            with pytest.raises(EdgeRefusal, match="completion budget mismatch"):
                client.oss_effect(request.model_copy(update={
                    "session_start_completion_ms": None if budget == 60_000 else 60_000,
                }))
            assert len(client.sent) == 1
            with pytest.raises(EdgeRefusal, match="completion budget mismatch"):
                client.oss_effect(request)
        args = client.sent[-1]["arguments"]
        assert ("session_start_completion_ms" in args) == (budget == 60_000)
        with closing(responder._connect()) as db:
            assert db.execute("SELECT state FROM proofs WHERE nonce=?", (proof.nonce,)).fetchone() == ("issued",)
        assert not owner.calls and not owner.retirements and not responder._oss_scope_held(scope)


@pytest.mark.parametrize("lab", [(60_000, 60_000)], indirect=True)
async def test_session_start_timeout_after_send_holds_uncertain_project(lab):
    fixture, owner, responder = lab
    async with fixture.serve() as (client, app):
        await register(client, app, fixture, "a")
        scope, lease = await bind(client, owner, "a", fixture.sources["a"], A)

        def lost_stock_response():
            owner.offset_ms += owner.windows[-1].completion_deadline_ms - owner.clock()
            raise TimeoutError("modeled response timeout after stock dispatch")

        owner.in_call = lost_stock_response
        owner.fault = "transport"
        assert (await call(client, lease, SESSION_START))["isError"]
        assert len(owner.calls) == 1 and owner.calls[0][0] == SESSION_START
        assert owner.retirements == [(scope, owner.windows[0])]
        assert responder._oss_scope_held(scope)
        assert app.state.workerbee_projects.by_id[A].cutover.posture()["admission"] == "recovery_required"
        expect(await gateway(client, lease, "tools/call", name=SESSION_START, arguments={}), 409)
        assert len(owner.calls) == 1
