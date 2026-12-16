import asyncio
import json
from pathlib import Path
import sys
from hashlib import sha256
from email.message import Message
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from textual.app import App, SystemCommand
from textual.widgets import Input

from agent_pbx import api, scope_microk8s
from agent_pbx.agent_messaging import MessagingIdentity, messaging_identity
from agent_pbx.config import ServerConfig
from agent_pbx.mcp_tools import build_mcp_server
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.scope_host import HostOperation
from agent_pbx.scope_loopback import parse_read
from agent_pbx.scope_permissions import SCOPE_TOOLS, ScopePermissions, USE_SECONDS
from agent_pbx.store import Store
from agent_pbx.ui.palette_history import CommandInput, PaletteCommandHistory, PbxCommandPalette
from agent_pbx.ui.screens.scope_permissions import ScopePermissionsScreen, ScopeReviewSession

OWNER = "owner-local-review-fixture"
CALLER = MessagingIdentity("codex-agent-pbx", "caller-thread", "caller")
OPERATOR = MessagingIdentity("operator-0", "operator-thread", "operator")


def test_scope_review_persistence_modes_use_only_a_private_key_file(tmp_path):
    path = tmp_path / "scope-review.key"
    path.write_text(OWNER)
    path.chmod(0o600)
    assert ScopeReviewSession(key=OWNER, mode="off").initial_key() == ""
    assert ScopeReviewSession(key=OWNER).initial_key() == OWNER
    assert ScopeReviewSession(mode="file", key_file=str(path)).initial_key() == OWNER
    linked = tmp_path / "linked.key"
    linked.symlink_to(path)
    with pytest.raises(OSError):
        ScopeReviewSession(mode="file", key_file=str(linked)).initial_key()
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        ScopeReviewSession(mode="file", key_file=str(path)).initial_key()


@pytest.mark.asyncio
async def test_selecting_scope_permissions_from_the_palette_needs_one_escape():
    class ReviewApp(App):
        def get_system_commands(self, screen):
            yield SystemCommand(
                "/scope permissions", "Review scope requests",
                lambda: self.push_screen(ScopePermissionsScreen()),
            )

    history = PaletteCommandHistory()
    app = ReviewApp()
    async with app.run_test(size=(144, 48)) as pilot:
        original = app.screen
        palette = PbxCommandPalette(history)
        await app.push_screen(palette)
        palette.query_one(CommandInput).value = "/scope permissions"
        await pilot.pause(0.4)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ScopePermissionsScreen)
        assert history.entries == ("/scope permissions",)
        await pilot.press("escape")
        assert app.screen is original


def register(store, actor, root):
    store.register_agent(
        AgentRegisterRequest(
            agent_id=actor.agent_id,
            project="rosie",
            agent_type=actor.agent_type,
            metadata={"cwd": str(root), "codex_session_id": actor.session_id},
        )
    )


@pytest.fixture
def fixture(tmp_path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    for actor in (CALLER, OPERATOR):
        register(store, actor, tmp_path)
    calls = []
    now = [1800000000.0]

    def service():
        return ScopePermissions(
            store,
            tmp_path / "scoped.sqlite",
            frozenset({CALLER.agent_id, OPERATOR.agent_id}),
            lambda operation: calls.append(operation) or {"operation": operation},
            cluster_identity="1" * 64,
            clock=lambda: now[0],
        )

    return service, store, calls, now


def test_durable_policy_is_exact_persistent_and_revocable(fixture):
    open_service, _store, calls, now = fixture
    scopes = open_service()
    request = scopes.request(CALLER, "horizon_metadata", "Horizon review", str(uuid4()))
    assert request["state"] == "pending"
    with pytest.raises(ValueError, match="changed"):
        scopes.decide(request["id"], "wrong", "durable", OWNER)
    rule = scopes.decide(request["id"], request["digest"], "durable", OWNER)["rule"]
    first = scopes.read(CALLER, request["id"])
    assert scopes.read(CALLER, request["id"]) == first
    assert calls == ["horizon_metadata"]
    with pytest.raises(ValueError, match="different session"):
        scopes.read(OPERATOR, request["id"])

    now[0] += 14 * 86400
    scopes = open_service()
    approved = scopes.request(CALLER, "horizon_metadata", "Repeat read", str(uuid4()))
    assert approved["state"] == "approved" and approved["rule"] == rule
    assert approved["expires"] == now[0] + USE_SECONDS
    assert (
        scopes.request(OPERATOR, "horizon_metadata", "Different actor", str(uuid4()))[
            "state"
        ]
        == "pending"
    )
    assert (
        scopes.request(CALLER, "horizon_workloads", "Different scope", str(uuid4()))[
            "state"
        ]
        == "pending"
    )

    revision = scopes.propose_revision(rule, "horizon_release", OWNER)
    assert revision["replaces"] == rule and revision["state"] == "pending"
    scopes.decide(revision["id"], revision["digest"], "durable", OWNER)
    with pytest.raises(ValueError, match="revoked"):
        scopes.read(CALLER, approved["id"])
    assert (
        scopes.request(CALLER, "horizon_metadata", "Previous scope", str(uuid4()))[
            "state"
        ]
        == "pending"
    )
    new = scopes.request(CALLER, "horizon_release", "Revised scope", str(uuid4()))
    assert new["state"] == "approved"
    scopes.revoke(new["rule"], OWNER)
    with pytest.raises(ValueError, match="revoked"):
        scopes.read(CALLER, new["id"])
    assert calls == ["horizon_metadata"]
    assert {"requested", "durable", "rule_matched", "revoked", "complete"} <= {
        event["type"] for event in scopes.review()["events"]
    }


def test_once_and_denial_do_not_create_reusable_rules(fixture):
    open_service, _store, calls, now = fixture
    scopes = open_service()
    once = scopes.request(CALLER, "horizon_release", "Review", str(uuid4()))
    scopes.decide(once["id"], once["digest"], "once", OWNER)
    now[0] += USE_SECONDS + 1
    with pytest.raises(ValueError, match="current unused"):
        scopes.read(CALLER, once["id"])
    denied = scopes.request(CALLER, "horizon_release", "Another read", str(uuid4()))
    scopes.decide(denied["id"], denied["digest"], "deny", OWNER)
    with pytest.raises(ValueError, match="current unused"):
        scopes.read(CALLER, denied["id"])
    assert not scopes.review()["rules"] and not calls


def test_unconfigured_permission_proposal_can_be_reviewed_and_denied(fixture):
    open_service, _, calls, _ = fixture
    scopes = open_service()
    proposal = scopes.request(
        OPERATOR, "new_permission", "Request a new Rosie capability", str(uuid4())
    )
    assert proposal["scope"]["provider"] == "unconfigured"
    assert proposal["state"] == "pending"
    with pytest.raises(ValueError, match="Configure and re-request"):
        scopes.decide(proposal["id"], proposal["digest"], "durable", OWNER)
    scopes.decide(proposal["id"], proposal["digest"], "deny", OWNER)
    assert scopes.status(OPERATOR, proposal["id"])["state"] == "denied"
    assert not calls


def test_bound_host_command_requires_owner_and_does_not_repeat(fixture, tmp_path):
    _, store, _, _ = fixture
    binary = Path(sys.executable).resolve()
    operation = HostOperation((tmp_path.resolve(),), None)
    scopes = ScopePermissions(
        store, tmp_path / "host.sqlite", frozenset({CALLER.agent_id, OPERATOR.agent_id}),
        lambda _: pytest.fail("A host execution must use its provider"),
        cluster_identity="", operations={"host_check": operation.scope()},
        host_commands={"host_check": operation},
    )
    args = [str(binary), "-c", "print('rosie synthetic host proof')"]
    ident = str(uuid4())
    request = scopes.request(
        CALLER, "host_check", "Native host proof", ident, argv=args, cwd=str(tmp_path),
    )
    assert request["invocation"] == {"argv": args, "cwd": str(tmp_path.resolve())}
    with pytest.raises(ValueError, match="current unused"):
        scopes.execute(CALLER, ident)
    with pytest.raises(ValueError, match="different scope"):
        scopes.request(CALLER, "host_check", "Native host proof", ident, argv=args + ["different"], cwd=str(tmp_path))
    rule = scopes.decide(ident, request["digest"], "durable", OWNER)["rule"]
    with pytest.raises(ValueError, match="matching host execution"):
        scopes.read(CALLER, ident)
    finished = scopes.execute(CALLER, ident)
    assert finished["result"] == {"exit_code": 0, "output": "rosie synthetic host proof\n"}
    assert scopes.execute(CALLER, ident) == finished
    repeated = scopes.request(
        CALLER, "host_check", "Repeat read", str(uuid4()), argv=args, cwd=str(tmp_path),
    )
    assert repeated["rule"] == rule
    other_workspace = tmp_path / "other"
    other_workspace.mkdir()
    for other_args, other_cwd in (
        ([str(Path("/bin/echo").resolve()), "other"], tmp_path),
        (args, other_workspace),
    ):
        different = scopes.request(
            CALLER, "host_check", "Different command scope", str(uuid4()),
            argv=other_args, cwd=str(other_cwd),
        )
        assert different["state"] == "pending"
    scopes.revoke(rule, OWNER)
    with pytest.raises(ValueError, match="revoked"):
        scopes.execute(CALLER, repeated["id"])
    assert sum(event["type"] == "exec_started" for event in scopes.review()["events"]) == 1


def test_host_operation_requester_restriction_and_seat_revision(fixture, tmp_path):
    _, store, _, _ = fixture
    seat = MessagingIdentity("codex-plugin-coordinator", "retained", "caller")
    store.register_agent(AgentRegisterRequest(
        agent_id=seat.agent_id, project="coordinator",
        metadata={"cwd": str(tmp_path), "codex_session_id": seat.session_id},
    ))
    executable = Path("/bin/pwd").resolve(strict=True)
    operation = HostOperation((tmp_path,), (executable,), frozenset({seat.agent_id}))
    scopes = ScopePermissions(
        store, tmp_path / "seat-scopes.sqlite", frozenset({seat.agent_id, CALLER.agent_id}),
        lambda _: {}, cluster_identity="", operations={"check": operation.scope()},
        host_commands={"check": operation},
    )
    assert scopes.operation_catalog(CALLER)["operations"] == {}
    with pytest.raises(ValueError, match="unavailable"):
        scopes.request(CALLER, "check", "probe", str(uuid4()), argv=[str(executable)], cwd=str(tmp_path))
    artifact = ["a" * 64]
    scopes.seat_artifact = lambda agent, thread: artifact[0]
    request = scopes.request(seat, "check", "probe", str(uuid4()), argv=[str(executable)], cwd=str(tmp_path))
    assert request["scope"]["seat_artifact"] == artifact[0]
    scopes.decide(request["id"], request["digest"], "once", OWNER)
    artifact[0] = "b" * 64
    with pytest.raises(ValueError, match="different session or workspace"):
        scopes.execute(seat, request["id"])
    replacement = scopes.request(
        seat, "check", "Verify updated seat", str(uuid4()),
        argv=[str(executable)], cwd=str(tmp_path),
    )
    scopes.decide(replacement["id"], replacement["digest"], "once", OWNER)
    finished = scopes.execute(seat, replacement["id"])
    assert finished["result"] == {"exit_code": 0, "output": str(tmp_path) + "\n"}
    assert scopes.execute(seat, replacement["id"]) == finished
    assert sum(event["type"] == "exec_started" for event in scopes.review()["events"]) == 1


@pytest.mark.asyncio
async def test_scope_read_provider_can_wait_for_the_mcp_event_loop(fixture):
    open_service, store, _, _ = fixture
    service = open_service()
    loop = asyncio.get_running_loop()
    observation = {"status_code": 200, "fields": {"version": "fixture"}}

    async def same_loop_response():
        return observation

    def read_provider(_operation):
        future = asyncio.run_coroutine_threadsafe(same_loop_response(), loop)
        try:
            return future.result(timeout=2)
        finally:
            future.cancel()

    service.reader = read_provider
    request = service.request(CALLER, "horizon_release", "Same-loop read", str(uuid4()))
    service.decide(request["id"], request["digest"], "once", OWNER)
    server = build_mcp_server(store, scope_permissions=service)
    token = messaging_identity.set(CALLER)
    try:
        await server.call_tool("pbx_scope_read", {"request_id": request["id"]})
        completed = service.status(CALLER, request["id"])
        assert completed["state"] == "complete"
        assert completed["result"] == observation
    finally:
        messaging_identity.reset(token)


@pytest.mark.asyncio
async def test_scope_wait_observes_an_owner_decision(fixture):
    open_service, store, _, _ = fixture
    service = open_service()
    request = service.request(CALLER, "horizon_release", "Owner decision", str(uuid4()))
    server = build_mcp_server(store, scope_permissions=service)
    token = messaging_identity.set(CALLER)
    try:
        task = asyncio.create_task(server.call_tool("pbx_scope_wait", {"request_id": request["id"]}))
        await asyncio.sleep(0.05)
        assert not task.done()
        service.decide(request["id"], request["digest"], "deny", OWNER)
        assert "denied" in str(await asyncio.wait_for(task, 2))
    finally:
        messaging_identity.reset(token)


def test_exact_loopback_read_and_durable_scope(tmp_path, fixture, monkeypatch):
    _, store, _, _ = fixture
    operation = "rosie_health"
    spec = {
        "scheme": "http",
        "host": "127.0.0.1",
        "port": 8767,
        "path": "/healthz",
        "fields": ["version"],
    }
    endpoint = parse_read(spec)
    seen = []
    headers = Message()
    headers["Content-Type"] = "application/json"

    def connect(host, port, timeout):
        assert (host, port) == (spec["host"], spec["port"])
        assert timeout > 0
        return SimpleNamespace(
            request=lambda *args, **kwargs: seen.append((args, kwargs)),
            getresponse=lambda: SimpleNamespace(
                status=200,
                headers=headers,
                read=lambda limit: (
                    b'{"version":"fixture","irrelevant":"never returned"}'
                ),
            ),
            close=lambda: None,
        )

    monkeypatch.setattr("agent_pbx.scope_loopback.HTTPConnection", connect)

    def service(bound):
        return ScopePermissions(
            store,
            tmp_path / "loopback.sqlite",
            frozenset({OPERATOR.agent_id}),
            lambda _: bound.read(),
            cluster_identity="",
            operations={operation: bound.scope()},
        )

    broker = service(endpoint)
    assert broker.operation_catalog(OPERATOR)["operations"] == {
        operation: endpoint.scope()
    }
    first = broker.request(OPERATOR, operation, "Check the Rosie API", str(uuid4()))
    rule = broker.decide(first["id"], first["digest"], "durable", OWNER)["rule"]
    approved = broker.request(OPERATOR, operation, "Repeat approved read", str(uuid4()))
    result = broker.read(OPERATOR, approved["id"])["result"]
    assert result["fields"] == {"version": "fixture"}
    assert seen == [(("GET", "/healthz"), {"headers": {"Accept": "application/json"}})]
    other = service(parse_read({**spec, "port": 8768}))
    assert (
        other.request(OPERATOR, operation, "Changed port", str(uuid4()))["state"]
        == "pending"
    )
    broker.revoke(rule, OWNER)
    with pytest.raises(ValueError, match="revoked"):
        broker.read(OPERATOR, first["id"])
    assert len(seen) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"host": "192.0.2.1"},
        {"host": "localhost"},
        {"path": "//example.invalid"},
        {"path": "/a?x=1"},
    ],
)
def test_loopback_scope_refuses_other_targets(change):
    spec = {
        "scheme": "http",
        "host": "127.0.0.1",
        "port": 8767,
        "path": "/healthz",
        "fields": [],
    }
    with pytest.raises(ValueError):
        parse_read({**spec, **change})


def test_scope_flow_stays_off_until_explicitly_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", "0")
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_SCOPE_REQUESTERS", OPERATOR.agent_id)
    monkeypatch.setenv(
        "AGENT_PBX_SCOPE_REVIEW_SHA256", sha256(OWNER.encode()).hexdigest()
    )
    monkeypatch.setenv("AGENT_PBX_SCOPE_LOOPBACK_PROFILE", "/unavailable-fixture.json")
    app = api.create_app(
        ServerConfig(
            db_path=tmp_path / "pbx.sqlite",
            token="controller-fixture",
            dynamic_resources_enabled=True,
        )
    )
    assert "/v1/scope-permissions" not in {route.path for route in app.routes}
    assert not (tmp_path / "scope-permissions.sqlite").exists()


def test_campaign_approval_ends_when_campaign_closes(fixture, monkeypatch):
    open_service, store, calls, _now = fixture
    campaign = str(uuid4())
    live = {"status": "running", "operator_agent_id": OPERATOR.agent_id}
    monkeypatch.setattr(
        store,
        "get_operator_campaign",
        lambda identifier: live if identifier == campaign else None,
    )
    monkeypatch.setattr(
        store, "list_operator_campaign_assignments", lambda **_kw: [{"state": "sent"}]
    )
    scopes = open_service()
    request = scopes.request(
        CALLER, "horizon_release", "Campaign read", str(uuid4()), campaign
    )
    scopes.decide(request["id"], request["digest"], "campaign", OWNER)
    assert (
        scopes.request(CALLER, "horizon_release", "Unrelated read", str(uuid4()))[
            "state"
        ]
        == "pending"
    )
    repeat = scopes.request(
        CALLER, "horizon_release", "Campaign read", str(uuid4()), campaign
    )
    assert repeat["state"] == "approved"
    live["status"] = "done"
    with pytest.raises(ValueError, match="campaign approval ended"):
        scopes.read(CALLER, repeat["id"])
    assert not calls


def test_managed_mcp_and_owner_review_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_MICROK8S_SCOPE_REQUESTERS", CALLER.agent_id)
    monkeypatch.setenv(
        "AGENT_PBX_SCOPE_REVIEW_SHA256", sha256(OWNER.encode()).hexdigest()
    )
    monkeypatch.setenv("AGENT_PBX_MICROK8S_SCOPE_CA_SHA256", "1" * 64)
    calls = []

    def host_read(operation, *, cluster_identity):
        assert cluster_identity == "1" * 64
        calls.append(operation)
        return {"release": {"revision": "4"}}

    monkeypatch.setattr(api, "read_horizon", host_read)
    app = api.create_app(
        ServerConfig(
            db_path=tmp_path / "pbx.sqlite",
            token="controller-fixture",
            dynamic_resources_enabled=True,
        )
    )
    register(app.state.store, CALLER, tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        path = "/v1/scope-permissions"
        controller = {"Authorization": "Bearer controller-fixture"}
        attention_path = f"{path}/attention"
        assert client.get(attention_path).status_code == 401
        assert client.get(attention_path, headers=controller).json() == {"pending": 0}
        assert client.get(path, headers=controller).status_code == 403
        assert (
            client.get(path, headers={"X-Agent-PBX-Scope-Review": OWNER}).status_code
            == 401
        )
        assert (
            client.get(
                path,
                headers={**controller, "X-Agent-PBX-Scope-Review": OWNER},
            ).json()["rules"]
            == []
        )
        minted = client.post(
            f"/v2/agents/{CALLER.agent_id}/messaging-credential",
            headers=controller,
            json={"codex_session_id": CALLER.session_id},
        )
        assert minted.status_code == 200
        managed = {
            "Authorization": "Bearer " + minted.json()["token"],
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-03-26",
        }

        def call(name, **arguments):
            response = client.post(
                "/mcp/",
                headers=managed,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert response.status_code == 200
            if response.headers["content-type"].startswith("application/json"):
                data = response.json()
            else:
                data = next(
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                )
            return data["result"]

        request_id = str(uuid4())
        request = call(
            "pbx_scope_request",
            request_id=request_id,
            operation="horizon_release",
            reason="Fixture",
        )
        assert not request.get("isError", False)
        row = request["structuredContent"]
        assert client.get(attention_path, headers=managed).status_code == 403
        assert client.get(attention_path, headers=controller).json() == {"pending": 1}
        assert call("pbx_scope_read", request_id=request_id)["isError"]
        approved = client.post(
            f"{path}/requests/{request_id}/decision",
            headers={**controller, "X-Agent-PBX-Scope-Review": OWNER},
            json={"mode": "durable", "digest": row["digest"]},
        )
        assert approved.status_code == 200
        assert client.get(attention_path, headers=controller).json() == {"pending": 0}
        received = call("pbx_scope_read", request_id=request_id)["structuredContent"]
        assert received["result"] == {"release": {"revision": "4"}}
        assert (
            call("pbx_scope_read", request_id=request_id)["structuredContent"]
            == received
        )
        assert calls == ["horizon_release"]


@pytest.mark.asyncio
@pytest.mark.parametrize("unlock_with_keyboard", [False, True], ids=["button", "enter"])
async def test_scope_menu_approves_a_standing_rule_and_shows_audit(
    fixture, unlock_with_keyboard
):
    open_service, _store, _calls, _now = fixture
    service = open_service()
    request = {}
    payloads = []
    review_session = ScopeReviewSession()
    authorized = True

    def dispatch(request_http):
        assert request_http.headers["X-Agent-PBX-Scope-Review"] == OWNER
        if not authorized:
            return httpx.Response(403)
        if request_http.method == "POST":
            assert request_http.url.path.endswith("/decision")
            payload = json.loads(request_http.content)
            payloads.append(payload)
            return httpx.Response(
                200,
                json=service.decide(
                    request["id"],
                    payload["digest"],
                    payload["mode"],
                    OWNER,
                ),
            )
        return httpx.Response(200, json=service.review())

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(dispatch),
        base_url="http://scope-fixture.invalid",
    ) as client:

        class ReviewApp(App):
            token = "controller-fixture"

            def api_client(self):
                return client

        app = ReviewApp()
        async with app.run_test(size=(150, 55)) as pilot:
            screen = ScopePermissionsScreen(review_session)
            await app.push_screen(screen)
            entry = screen.query_one(Input)
            assert screen.focused is entry
            entry.value = OWNER
            if unlock_with_keyboard:
                await pilot.press("enter")
            else:
                await pilot.click("#scope-unlock")
            assert entry.value == ""
            assert not screen.snapshot["requests"]
            request.update(service.request(CALLER, "horizon_metadata", "Review", str(uuid4())))
            await pilot.pause(2.25)
            assert len(screen.snapshot["requests"]) == 1
            await pilot.click("#scope-durable")
            assert payloads == [{"mode": "durable", "digest": request["digest"]}]
            assert screen.snapshot["rules"][0]["active"] == 1
            await pilot.click("#scope-audit")
            assert screen.audit is True
            assert any(item["type"] == "durable" for item in screen.snapshot["events"])
            # On Escape the modal closes even with text in the focused field.
            entry.value = "unsubmitted fixture"
            entry.focus()
            await pilot.press("escape")
            assert app.screen is not screen
            assert review_session.key == OWNER

            reopened = ScopePermissionsScreen(review_session)
            await app.push_screen(reopened)
            await pilot.pause()
            assert reopened.snapshot["rules"][0]["active"] == 1
            assert reopened.query_one(Input).value == ""

            authorized = False
            await reopened._refresh_unlocked()
            assert not review_session.key and not reopened.review_key
            assert not reopened.snapshot["rules"]


@pytest.mark.asyncio
async def test_mcp_scope_tools_are_filtered_by_managed_identity(fixture):
    open_service, store, _calls, _now = fixture
    server = build_mcp_server(store, scope_permissions=open_service())
    assert not set(SCOPE_TOOLS).intersection(
        tool.name for tool in await server.list_tools()
    )
    token = messaging_identity.set(CALLER)
    try:
        assert set(SCOPE_TOOLS) <= {tool.name for tool in await server.list_tools()}
    finally:
        messaging_identity.reset(token)
    token = messaging_identity.set(
        MessagingIdentity("other-agent", "other-thread", "caller")
    )
    try:
        assert not set(SCOPE_TOOLS).intersection(
            tool.name for tool in await server.list_tools()
        )
        with pytest.raises(ValueError, match="approved managed Agent"):
            await server.call_tool("pbx_scope_read", {"request_id": str(uuid4())})
    finally:
        messaging_identity.reset(token)


def test_microk8s_provider_projects_only_owned_ready_pods(tmp_path, monkeypatch):
    ca = tmp_path / "ca.crt"
    ca.write_bytes(b"fixture ca")
    digest = sha256(ca.read_bytes()).hexdigest()
    monkeypatch.setattr(scope_microk8s, "CLUSTER_CA", ca)

    def owner(kind, uid):
        return {"kind": kind, "uid": uid, "controller": True}

    def pod(name, uid):
        return {
            "metadata": {
                "name": name,
                "uid": name,
                "ownerReferences": [owner("ReplicaSet", uid)],
            },
            "spec": {"fixture": "must not escape projection"},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "containerStatuses": [
                    {"name": "horizon", "ready": True, "imageID": "digest"}
                ],
            },
        }

    queries = {
        "deployment": {
            "metadata": {
                "name": "horizon",
                "namespace": "openstack-db-recovery",
                "uid": "d",
            }
        },
        "replicasets": {
            "items": [
                {
                    "metadata": {
                        "name": "horizon-stable",
                        "uid": "r",
                        "ownerReferences": [owner("Deployment", "d")],
                    }
                }
            ]
        },
        "pods": {"items": [pod("unrelated", "foreign"), pod("horizon-serving", "r")]},
    }
    monkeypatch.setattr(scope_microk8s, "_query", lambda _app, argv: queries[argv[1]])
    result = scope_microk8s.read_horizon("horizon_workloads", cluster_identity=digest)
    assert [item["name"] for item in result["workloads"]["pods"]] == ["horizon-serving"]
    assert "fixture" not in str(result)
    with pytest.raises(ValueError, match="cluster CA changed"):
        scope_microk8s.read_horizon("horizon_workloads", cluster_identity="2" * 64)
