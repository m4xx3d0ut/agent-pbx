import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from agent_pbx.agent_messaging import MESSAGE_SCOPE_TOOLS, MESSAGE_TOOLS, AgentMessagingService, MessagingIdentity, MessageRouteError
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.scope_permissions import SCOPE_TOOLS
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store
from agent_pbx.terminal_delivery import IdleTargetDeliveryOutcome
from agent_pbx.tui import AgentPBXTUI


ROOT = "codex-agent-pbx"


def register(store, agent, *, operator=False, pair=None, thread=None):
    metadata = {"codex_session_id": thread or f"thread-{agent}", "pbx_mode": "report"}
    if pair:
        metadata["default_source_caller_agent_id"] = pair
    store.register_agent(AgentRegisterRequest(
        agent_id=agent, project="test", agent_type="operator" if operator else "caller",
        metadata=metadata,
    ))


def identity(agent, *, operator=False):
    return MessagingIdentity(agent, f"thread-{agent}", "operator" if operator else "caller")


@pytest.fixture
def queue(tmp_path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    for agent in (ROOT, "caller-a", "caller-b", "unpaired"):
        register(store, agent)
    register(store, "operator-a", operator=True, pair="caller-a")
    register(store, "operator-b", operator=True, pair="caller-b")
    return AgentMessagingService(
        store, tmp_path / "messages.sqlite", orchestrator=ROOT, audience="pbx",
    )


def send(queue, sender, target, *, message_id=None, reply_to=None):
    return queue.send(
        identity(sender, operator=sender.startswith("operator-")),
        recipient_id=target, message="Review scope only",
        message_id=message_id or str(uuid4()), reply_to=reply_to,
    )


def result(name, reason=None):
    return SimpleNamespace(outcome=IdleTargetDeliveryOutcome(name), reason_code=reason or name)


def test_root_reply_pair_and_scope_denials(queue):
    calls = []
    queue.delivery.deliver = lambda request: calls.append(request) or result("delivered")
    original = send(queue, ROOT, "operator-b")
    send(queue, "caller-a", "operator-a")
    send(queue, "operator-b", "caller-b")
    with pytest.raises(ValueError, match="paired relationship"):
        send(queue, "caller-a", "operator-b")
    with pytest.raises(MessageRouteError, match="paired relationship") as denied:
        send(queue, "unpaired", "operator-b")
    assert denied.value.permitted_peers == []
    with pytest.raises(ValueError, match="delivered message"):
        send(queue, "operator-b", ROOT, reply_to=original["id"])
    queue.deliver_due()
    reply = send(queue, "operator-b", ROOT, reply_to=original["id"])
    queue.deliver_due()
    assert queue.status(identity(ROOT), reply["id"])["state"] == "delivered"
    with pytest.raises(ValueError, match="unavailable"):
        queue.status(identity("caller-a"), original["id"])
    assert len(calls) == 4


def test_retry_survives_reopen_without_duplicate_and_binds_exact_thread(queue):
    first = send(queue, ROOT, "operator-b")
    assert send(queue, ROOT, "operator-b", message_id=first["id"]) == first
    with pytest.raises(ValueError, match="different exact request"):
        send(queue, ROOT, "operator-a", message_id=first["id"])
    attempts = []
    queue.delivery.deliver = lambda r: attempts.append(r) or result(
        "blocked", "writer_lease_unavailable"
    )
    queue.deliver_due()
    row = queue.status(identity(ROOT), first["id"])
    assert row["state"] == "pending"
    assert row["reason"] == "writer_lease_unavailable"

    resumed = AgentMessagingService(
        queue.store, queue.path, orchestrator=ROOT, audience="pbx",
    )
    with resumed._connect() as connection:
        connection.execute("UPDATE agent_messages SET next_attempt=0")
    resumed.delivery.deliver = lambda r: attempts.append(r) or result("delivered")
    resumed.deliver_due()
    resumed.deliver_due()
    assert len(attempts) == 2
    assert {a.expected_codex_session_id for a in attempts} == {"thread-operator-b"}
    assert len({a.request_id for a in attempts}) == 2
    assert resumed.status(identity(ROOT), first["id"])["state"] == "delivered"
    assert resumed._get(first["id"])["body"] == ""


def test_thread_change_and_ambiguous_send_stop_without_retry(queue):
    changed = send(queue, ROOT, "operator-b")
    ambiguous = send(queue, ROOT, "operator-a")
    queue.store.merge_agent_metadata("operator-b", {"codex_session_id": "other-thread"})
    calls = []
    queue.delivery.deliver = lambda r: calls.append(r) or result("ambiguous")
    queue.deliver_due()
    queue.deliver_due()
    assert len(calls) == 1
    assert queue.status(identity(ROOT), changed["id"])["reason"] == "participant_thread_changed"
    assert queue.status(identity(ROOT), ambiguous["id"])["state"] == "ambiguous"


def test_managed_transport_rejects_changed_target_before_paste(queue):
    from agent_pbx.terminal_delivery import IdleTargetDeliveryRequest

    outcome = queue.delivery.deliver(IdleTargetDeliveryRequest(
        request_id="changed", entity_id="caller-a", message="Review",
        requested_delivery="tmux", source="agent_message", payload={},
        expected_codex_session_id="different-thread",
    ))
    assert outcome.outcome is IdleTargetDeliveryOutcome.STALE_MAPPING
    assert outcome.reason_code == "recipient_thread_changed"


@pytest.mark.asyncio
async def test_managed_launch_prepares_only_backend_independent_pbx_config(monkeypatch):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", "0")
    requests = []

    class FakeClient:
        async def post(self, path, **kwargs):
            requests.append((path, kwargs["json"]))
            return SimpleNamespace(
                json=lambda: {"token": "synthetic-agent-session-token"},
                raise_for_status=lambda: None,
            )

    tui = SimpleNamespace(token="synthetic-controller", api_client=FakeClient, capture_panel_enabled=False,
                          dm_scope_review_enabled=False)
    target = "http://127.0.0.1:8765/mcp"
    override, env = await AgentPBXTUI.prepare_agent_message_launch(
        tui, ROOT, "caller-thread", target, caller=True,
    )
    assert env == {"AGENT_PBX_TOKEN": "synthetic-agent-session-token"}
    assert override.startswith("mcp_servers.agent-pbx=")
    assert "pbx_message_send" in override and "workerbee" not in override
    override, env = await AgentPBXTUI.prepare_agent_message_launch(
        tui, "operator-b", "operator-thread", target, caller=False,
    )
    assert env == {"AGENT_PBX_MESSAGING_TOKEN": "synthetic-agent-session-token"}
    assert "agent-pbx-messages" in override and "pbx_operator_" not in override
    monkeypatch.delenv("AGENT_PBX_MESSAGING_ENABLED")
    assert await AgentPBXTUI.prepare_agent_message_launch(
        tui, ROOT, "caller-thread", target, caller=True,
    ) == (None, {})
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [True, False])
async def test_managed_dm_scope_tools_do_not_require_plugin_host(monkeypatch, caller):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_DM_SCOPE_REQUESTS", "1")
    monkeypatch.delenv("AGENT_PBX_AGENT_PLUGINS_ENABLED", raising=False)
    monkeypatch.delenv("AGENT_PBX_SCOPE_REQUESTERS", raising=False)

    class FakeClient:
        async def post(self, path, **kwargs):
            return SimpleNamespace(json=lambda: {"token": "fixture-token"}, raise_for_status=lambda: None)

    async def verify(client, mcp_url, token, *, required):
        assert required == (*MESSAGE_TOOLS, *MESSAGE_SCOPE_TOOLS)
        return set(required)

    controller = SimpleNamespace(
        token="fixture-controller", api_client=FakeClient,
        verify_scoped_message_catalogue=verify, capture_panel_enabled=False, plugin_panel_enabled=False,
    )
    override, _ = await AgentPBXTUI.prepare_agent_message_launch(
        controller, "fixture-agent", "fixture-thread", "http://127.0.0.1:8765/mcp", caller=caller,
    )
    assert all(name in override for name in MESSAGE_SCOPE_TOOLS)
    assert "pbx_plugin_dispatch_handoff" not in override


@pytest.mark.asyncio
@pytest.mark.parametrize("daemon_scope_enabled", [True, False])
async def test_scoped_restart_checks_the_issued_credential_catalogue(tmp_path, monkeypatch, daemon_scope_enabled):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ORCHESTRATOR", ROOT)
    monkeypatch.setenv("AGENT_PBX_SCOPE_REQUESTERS", ROOT)
    monkeypatch.setenv("AGENT_PBX_SCOPE_REVIEW_SHA256", "a" * 64)
    monkeypatch.setenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", str(int(daemon_scope_enabled)))
    token = "synthetic-controller"
    app = create_app(ServerConfig(
        db_path=tmp_path / "pbx.sqlite", token=token, dynamic_resources_enabled=True,
    ))
    register(app.state.store, ROOT)
    monkeypatch.setenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", "1")
    posted = []
    base = "http://127.0.0.1:8765"
    with TestClient(app, base_url=base) as native:
        class Client:
            async def post(self, path, **kwargs):
                posted.append(path)
                kwargs.pop("timeout", None)
                return native.post(path, **kwargs)

        tui = SimpleNamespace(
            token=token, api_client=Client,
            capture_panel_enabled=False,
            dm_scope_review_enabled=False,
            verify_scoped_message_catalogue=AgentPBXTUI.verify_scoped_message_catalogue,
        )
        if daemon_scope_enabled:
            override, env = await AgentPBXTUI.prepare_agent_message_launch(
                tui, ROOT, f"thread-{ROOT}", base + "/mcp", caller=True,
            )
            assert all(name in override for name in SCOPE_TOOLS)
            assert env["AGENT_PBX_TOKEN"].startswith("apbx_")
            assert posted[-1] == base + "/mcp/"
        else:
            with pytest.raises(RuntimeError, match=r"issued credential is missing .*pbx_scope_read"):
                await AgentPBXTUI.prepare_agent_message_launch(
                    tui, ROOT, f"thread-{ROOT}", base + "/mcp", caller=True,
                )
            assert posted[-1].endswith("/revoke")


def test_scoped_mcp_and_controller_issuer(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ORCHESTRATOR", ROOT)
    config = ServerConfig(db_path=tmp_path / "pbx.sqlite", token="test-controller-token")
    app = create_app(config)
    register(app.state.store, ROOT)
    register(app.state.store, "operator-b", operator=True)
    init = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Authorization": "Bearer test-controller-token"}
    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        minted = client.post(
            f"/v2/agents/{ROOT}/messaging-credential", headers=headers,
            json={"codex_session_id": f"thread-{ROOT}"},
        )
        assert minted.status_code == 200
        scoped = {"Authorization": f"Bearer {minted.json()['token']}"}
        assert client.post(
            f"/v2/agents/{ROOT}/messaging-credential", headers=scoped,
            json={"codex_session_id": f"thread-{ROOT}"},
        ).status_code == 403

        def rpc(payload, auth):
            response = client.post("/mcp/", json=payload, headers={**auth, **mcp_headers})
            assert response.status_code == 200, response.text
            if response.headers["content-type"].startswith("application/json"):
                return response.json()
            return next(json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: "))

        scoped_tools = {row["name"] for row in rpc(init, scoped)["result"]["tools"]}
        assert {"pbx_message_send", "pbx_message_status", "pbx_report_turn"} <= scoped_tools
        assert "pbx_operator_deliver_caller" not in scoped_tools
        controller_tools = {row["name"] for row in rpc(init, headers)["result"]["tools"]}
        assert "pbx_message_send" not in controller_tools

        def call(name, arguments, auth):
            response = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}}, auth)
            return response.get("result", response.get("error", {}))

        request = {"message_id": str(uuid4()), "recipient_id": "operator-b", "message": "Review"}
        assert call("pbx_message_send", request, headers).get("isError") is True
        assert not call("pbx_message_send", request, scoped).get("isError", False)
        assert call("pbx_set_active", {"agent_id": "operator-b", "active": False}, scoped).get("isError")
        assert app.state.store.get_agent("operator-b")["pbx_active"]
