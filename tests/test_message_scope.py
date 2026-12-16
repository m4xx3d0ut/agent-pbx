from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from textual.app import App
from textual.color import Color
from textual.widgets import Button, Static

from agent_pbx.agent_messaging import AgentMessagingService, MessagingIdentity, messaging_identity
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.mcp_tools import build_mcp_server
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store
from agent_pbx.terminal_delivery import IdleTargetDeliveryOutcome
from agent_pbx.tui import AgentPBXTUI
from agent_pbx.ui.screens.message_scope import MessageScopeScreen
from agent_pbx.ui.screens.scope_permissions import ScopePermissionsScreen


SENDER = MessagingIdentity("source", "source-thread", "caller")
RECIPIENT = MessagingIdentity("target", "target-thread", "operator")


def register(store, identity):
    store.register_agent(AgentRegisterRequest(
        agent_id=identity.agent_id, project="fixture", agent_type=identity.agent_type,
        metadata={"codex_session_id": identity.session_id},
    ))


@pytest.fixture
def service(tmp_path: Path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    register(store, SENDER)
    register(store, RECIPIENT)
    return AgentMessagingService(store, tmp_path / "messages.sqlite", orchestrator="", audience="local", scope_requests=True)


def create_request(service, *, campaign_id=None):
    scope_id = str(uuid4())
    return service.require_message_scopes().request(
        request_id=scope_id, sender=SENDER.agent_id, recipient=RECIPIENT.agent_id,
        reason="coordinate the fixture read", message_id=scope_id, campaign_id=campaign_id,
        requested_by=SENDER.agent_id, expected_sender_session=SENDER.session_id,
    )


def send(service, row, message_id=None):
    return service.send(
        SENDER, recipient_id=RECIPIENT.agent_id, message="One bounded message.",
        message_id=message_id or row["message_id"], scope_request_id=row["request_id"],
    )


def test_exact_once_concurrent_replay_and_recipient_acknowledgement(service, monkeypatch):
    row = create_request(service)
    with pytest.raises(ValueError, match="not approved"):
        send(service, row)
    scopes = service.require_message_scopes()
    with pytest.raises(ValueError, match="unavailable for this session"):
        scopes.status(row["request_id"], RECIPIENT.agent_id, RECIPIENT.session_id)
    scopes.review(row["request_id"], "once", "owner")
    with pytest.raises(ValueError, match="one exact message ID"):
        send(service, row, str(uuid4()))
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(lambda _: send(service, row)["state"], range(2))) == ["pending", "pending"]
    native = []

    def deliver(request):
        assert request.requested_delivery == "tmux" and request.before_send()
        native.append(request.payload["message_id"])
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.DELIVERED, reason_code="input_prompt_delivered")

    monkeypatch.setattr(service.delivery, "deliver", deliver)
    service.deliver_due()
    service.deliver_due()
    assert native == [row["message_id"]]
    with pytest.raises(ValueError, match="only the current recipient"):
        service.acknowledge_message(SENDER, row["message_id"])
    assert service.acknowledge_message(RECIPIENT, row["message_id"])["delivery_phase"] == "acknowledged"
    assert service.status(SENDER, row["message_id"])["state"] == "delivered"
    assert send(service, row)["acknowledged_at"] > 0


@pytest.mark.parametrize("boundary", ["revoke", "thread", "campaign", "expiry"])
def test_delivery_revalidates_scope_after_admission(service, monkeypatch, boundary):
    campaign_id = None
    if boundary == "campaign":
        campaign = service.store.create_operator_campaign(
            operator_agent_id=RECIPIENT.agent_id, title="Scope fixture", objective="Verify bounded permission",
            criteria=[], assignments=[{"target_agent_id": SENDER.agent_id, "title": "review", "prompt": "review",
                                       "criteria": [], "delivery_topology": "direct_caller"}],
        )
        campaign_id = campaign["campaign_id"]
    row = create_request(service, campaign_id=campaign_id)
    policy = {"campaign": "until_campaign_end", "expiry": "once"}.get(boundary, "until_revoked")
    scopes = service.require_message_scopes()
    scopes.review(row["request_id"], policy, "owner")
    send(service, row)

    def refuse(request):
        assert request.before_send()
        if boundary == "revoke":
            scopes.review(row["request_id"], "revoke", "owner")
        elif boundary == "thread":
            register(service.store, MessagingIdentity(RECIPIENT.agent_id, "new-thread", RECIPIENT.agent_type))
        elif boundary == "campaign":
            with service.store.connect() as db:
                db.execute("UPDATE operator_campaigns SET status='complete', completed_at=1 WHERE campaign_id=?", (campaign_id,))
        else:
            with service._connect() as db:
                db.execute("UPDATE agent_message_scope_requests SET expires_at=1 WHERE request_id=?", (row["request_id"],))
        assert request.before_send() is False
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.BLOCKED, reason_code="fixture")

    monkeypatch.setattr(service.delivery, "deliver", refuse)
    service.deliver_due()
    assert service.status(SENDER, row["message_id"])["state"] == "blocked"


@pytest.mark.parametrize("policy", ["once", "until_revoked"])
def test_scoped_reply_follows_each_delivered_message_and_is_used_once(service, monkeypatch, policy):
    scopes = service.require_message_scopes()
    row = create_request(service)
    scope_id = row["request_id"]
    assert not row["allow_reply"]
    assert scopes.review(scope_id, policy, "owner", allow_reply=True)["allow_reply"]
    seen = []

    def delivered(request):
        assert request.before_send()
        seen.append(request.message)
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.DELIVERED, reason_code="input_prompt_delivered")

    monkeypatch.setattr(service.delivery, "deliver", delivered)
    def reply(parent, message_id):
        return service.send(RECIPIENT, recipient_id=SENDER.agent_id, message="The reply",
                            message_id=message_id, reply_to=parent)

    parents = [scope_id] if policy == "once" else [str(uuid4()), str(uuid4())]
    for parent in parents:
        send(service, row, parent)
        with pytest.raises(ValueError, match="delivered message"):
            reply(parent, str(uuid4()))
        service.deliver_due()
        assert "owner approved one reply" in seen[-1]
        message_id = str(uuid4())
        with ThreadPoolExecutor(max_workers=2) as executor:
            accepted = list(executor.map(lambda _: reply(parent, message_id), range(2)))
        assert all(result["reply_grant_parent"] == parent for result in accepted)
        with pytest.raises(ValueError, match="already has an authorized reply"):
            reply(parent, str(uuid4()))
        service.deliver_due()
        assert reply(parent, message_id)["state"] == "delivered"
        assert "owner approved one reply" not in seen[-1]
        with pytest.raises(ValueError, match="paired relationship"):
            service.send(SENDER, recipient_id=RECIPIENT.agent_id, message="A reply to the reply",
                         message_id=str(uuid4()), reply_to=message_id)


def test_revoked_scope_blocks_admitted_reply_before_delivery(service, monkeypatch):
    scopes = service.require_message_scopes()
    row = create_request(service)
    parent = row["message_id"]
    scopes.review(parent, "until_revoked", "owner", allow_reply=True)
    monkeypatch.setattr(service.delivery, "deliver", lambda _request: SimpleNamespace(
        outcome=IdleTargetDeliveryOutcome.DELIVERED, reason_code="input_prompt_delivered",
    ))
    send(service, row)
    service.deliver_due()
    reply_id = str(uuid4())
    service.send(RECIPIENT, recipient_id=SENDER.agent_id, message="Pending reply",
                 message_id=reply_id, reply_to=parent)
    scopes.review(parent, "revoke", "owner")
    service.deliver_due()
    receipt = service.status(RECIPIENT, reply_id)
    assert receipt["state"] == "blocked"
    assert "revoked" in receipt["reason"]


def test_review_requires_controller_and_handles_deny(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_DM_SCOPE_REQUESTS", "1")
    app = create_app(ServerConfig(db_path=tmp_path / "apbx.db", token="fixture-controller"))
    register(app.state.store, SENDER)
    register(app.state.store, RECIPIENT)
    client = TestClient(app)
    owner = {"Authorization": "Bearer fixture-controller"}
    path = "/v2/messages/scopes"
    issue = client.post("/v2/agents/source/messaging-credential", headers=owner, json={"codex_session_id": SENDER.session_id})
    assert issue.status_code == 200, issue.text
    managed = {"Authorization": f"Bearer {issue.json()['token']}"}
    request_id = str(uuid4())
    body = {"request_id": request_id, "sender_id": "source", "recipient_id": "target", "reason": "Fixture"}
    assert client.post(path, headers=managed, json=body).status_code == 403
    assert client.post(path, headers=owner, json=body).status_code == 200
    assert client.get(f"{path}?summary=true", headers=owner).json() == {"pending_count": 1}
    decision_path = f"{path}/{request_id}/decision"
    assert client.post(decision_path, headers=managed, json={"decision": "once"}).status_code == 403
    assert client.post(decision_path, headers=owner, json={"decision": "deny"}).json()["state"] == "denied"
    assert client.get(f"{path}?summary=true", headers=owner).json() == {"pending_count": 0}


@pytest.mark.asyncio
async def test_scope_request_and_wait_are_only_visible_to_a_managed_agent(service):
    mcp = build_mcp_server(service.store, messaging=service)
    assert "pbx_message_scope_request" not in {tool.name for tool in await mcp.list_tools()}
    token = messaging_identity.set(SENDER)
    try:
        assert "pbx_message_scope_wait" in {tool.name for tool in await mcp.list_tools()}
        request_id = str(uuid4())
        await mcp.call_tool("pbx_message_scope_request", {
            "request_id": request_id, "recipient_id": RECIPIENT.agent_id, "reason": "Test bounded wait",
        })
        service.require_message_scopes().review(request_id, "once", "owner")
        result = await mcp.call_tool("pbx_message_scope_wait", {"request_id": request_id, "wait_seconds": 1})
        assert "approved" in str(result)
        await mcp.call_tool("pbx_message_send", {
            "recipient_id": RECIPIENT.agent_id, "message": "One approved message.",
            "message_id": request_id, "scope_request_id": request_id,
        })
        receipt = service.status(SENDER, request_id)
        assert receipt["scope_request_id"] == request_id
        assert receipt["state"] == "pending"
    finally:
        messaging_identity.reset(token)


@pytest.mark.asyncio
async def test_review_modal_exposes_exact_pair_and_approval_choices(service):
    row = create_request(service)
    initial = {
        "requests": [row],
        "roster": [{"id": identity.agent_id, "type": identity.agent_type} for identity in (SENDER, RECIPIENT)],
    }
    calls = []

    async def api(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "POST":
            return service.require_message_scopes().review(
                row["request_id"], payload["decision"], "owner", allow_reply=payload["allow_reply"],
            )
        return {**initial, "requests": service.require_message_scopes().list()}

    app = App()
    screen = MessageScopeScreen(SimpleNamespace(message_scope_payload=api), initial, SENDER.agent_id)
    async with app.run_test(size=(140, 38)) as pilot:
        await app.push_screen(screen)
        await pilot.pause()
        assert "source-thread → target-thread" in str(screen.query_one("#dm-scope-detail", Static).render())
        assert screen.query_one("#until_campaign_end", Button).disabled
        await pilot.click("#dm-allow-reply")
        await pilot.click("#once")
        assert ("POST", f"/v2/messages/scopes/{row['request_id']}/decision",
                {"decision": "once", "allow_reply": True}) in calls
        assert not screen.query_one("#revoke", Button).disabled


@pytest.mark.asyncio
async def test_banner_uses_a_distinct_configurable_accent_and_pending_count(monkeypatch):
    monkeypatch.setenv("AGENT_PBX_DM_SCOPE_ACCENT", "#8855bb")
    banner = Button()
    api = AsyncMock(return_value={"pending_count": 2})
    app = SimpleNamespace(
        query_one_or_none=lambda *_args: banner,
        remote_client_role="controller",
        message_scope_payload=api,
    )
    await AgentPBXTUI.refresh_message_scope_banner(app)
    assert banner.display
    assert str(banner.label) == "DM SCOPE · 2 pending"
    assert banner.styles.background == Color.parse("#8855bb")
    api.return_value = {"pending_count": 0}
    await AgentPBXTUI.refresh_message_scope_banner(app)
    assert not banner.display


async def test_f8_cycles_dm_then_owner_permissions_then_ordinary_alerts(monkeypatch):
    monkeypatch.setenv("AGENT_PBX_DM_SCOPE_REQUESTS", "1")
    app = AgentPBXTUI(server="http://127.0.0.1:8765")
    oldest, newest = [
        {
            "request_id": request_id,
            "state": "pending",
            "policy": None,
            "sender": SENDER.agent_id,
            "recipient": RECIPIENT.agent_id,
            "sender_session": SENDER.session_id,
            "recipient_session": RECIPIENT.session_id,
            "created_at": created_at,
            "campaign_id": None,
            "message_id": request_id,
            "reason": "Request review",
        }
        for request_id, created_at in (("oldest", 10), ("newest", 20))
    ]
    requests = [newest, oldest]

    async def api(method, path, payload=None):
        assert method == "GET" and payload is None
        if path.endswith("?summary=true"):
            return {"pending_count": len(requests)}
        assert path == "/v2/messages/scopes"
        return {"roster": [], "requests": list(requests)}

    app.message_scope_payload = api
    app.open_agent_latest = AsyncMock(return_value=True)
    owner_requests = [
        {
            "id": request_id,
            "state": "pending",
            "created": created,
            "scope": {"agent": SENDER.agent_id, "operation": "read-status", "provider": "loopback"},
        }
        for request_id, created in (("scope-new", 9), ("scope-old", 8))
    ]
    owner_review = AsyncMock(
        return_value={"requests": owner_requests, "rules": [], "events": [], "operations": []}
    )
    monkeypatch.setattr("agent_pbx.ui.controllers.alerts.request_scope_review", owner_review)
    monkeypatch.setattr("agent_pbx.ui.screens.scope_permissions.request_scope_review", owner_review)
    async with app.run_test(size=(120, 40)) as pilot:
        app.scope_permissions_available = lambda: True
        app.scope_review_session.mode = "session"
        app.scope_review_session.key = "fixture-owner-review"
        app.pending_scope_permission_count = 2
        app.agents = {"caller": {"agent_id": "caller", "project": "fixture", "status": "done", "last_seen_at": 1}}
        app.unseen_latest_agent_ids = {"caller"}
        await app.refresh_message_scope_banner()
        await pilot.press("f8")
        assert isinstance(app.screen, MessageScopeScreen)
        assert app.screen.selected_id == "oldest"
        requests.remove(oldest)

        await pilot.press("f8")
        assert isinstance(app.screen, MessageScopeScreen)
        assert app.screen.selected_id == "newest"
        assert app.screen.query_one("#once", Button).disabled is False
        await pilot.press("f8")
        await pilot.pause()
        assert isinstance(app.screen, ScopePermissionsScreen)
        assert app.screen._selected()[1]["id"] == "scope-old"
        await pilot.press("f8")
        assert app.screen._selected()[1]["id"] == "scope-new"
        await pilot.press("f8")
        assert not isinstance(app.screen, (MessageScopeScreen, ScopePermissionsScreen))
        app.open_agent_latest.assert_awaited_once_with("caller")
        assert all(call.args[3:] == ("", None) for call in owner_review.await_args_list)
