from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from agent_pbx.agent_messaging import AgentMessagingService, MessageRouteError, MessagingIdentity
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store
from agent_pbx.terminal_delivery import IdleTargetDeliveryOutcome


@pytest.fixture
def lane(tmp_path: Path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(AgentRegisterRequest(
        agent_id="operator", project="ops", agent_type="operator",
        metadata={"codex_session_id": "operator-thread", "default_source_caller_agent_id": "caller"},
    ))
    store.register_agent(AgentRegisterRequest(
        agent_id="caller", project="project", metadata={"codex_session_id": "caller-thread"},
    ))
    store.register_agent(AgentRegisterRequest(
        agent_id="another", project="other", metadata={"codex_session_id": "other-thread"},
    ))
    messaging = AgentMessagingService(
        store, tmp_path / "messages.sqlite", orchestrator="", audience="local",
    )
    return store, messaging, MessagingIdentity("operator", "operator-thread", "operator")


def assignment(store, title):
    campaign = store.create_operator_campaign(
        operator_agent_id="operator", title=title, objective=title, criteria=[],
        assignments=[{
            "target_agent_id": "caller", "title": title, "prompt": title,
            "criteria": [], "delivery_topology": "direct_caller",
        }],
    )
    return campaign["assignments"][0]["assignment_id"]


def send(messaging, actor, text, assignment_id=None, message_id=None):
    return messaging.send(
        actor, recipient_id="caller", message=text, message_id=message_id or str(uuid4()),
        assignment_id=assignment_id,
    )


def test_only_current_work_and_fresh_conversation_deliver_once(lane, monkeypatch):
    store, messaging, actor = lane
    outdated = assignment(store, "old")
    active = assignment(store, "active")
    amended = assignment(store, "changed")
    old = send(messaging, actor, "stale kickoff", outdated)
    current = send(messaging, actor, "active work", active)
    changed = send(messaging, actor, "before amendment", amended)
    conversation = send(messaging, actor, "fresh acknowledgment")
    store.update_operator_assignment(outdated, state="complete", complete=True)
    with store.connect() as db:
        db.execute("UPDATE operator_campaign_assignments SET prompt=? WHERE assignment_id=?", ("new brief", amended))

    delivered = []

    def terminal(request):
        assert request.before_send is None or request.before_send()
        delivered.append(request.payload["message_id"])
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.DELIVERED, reason_code="input_prompt_delivered")

    monkeypatch.setattr(messaging.delivery, "deliver", terminal)
    messaging.deliver_due()
    messaging.deliver_due()
    assert sorted(delivered) == sorted([current["id"], conversation["id"]])
    assert messaging.status(actor, old["id"])["reason"] == "work_item_no_longer_active"
    assert messaging.status(actor, changed["id"])["reason"] == "work_item_superseded"
    assert send(messaging, actor, "stale kickoff", outdated, old["id"])["state"] == "blocked"
    with pytest.raises(ValueError, match="different exact request"):
        send(messaging, actor, "active work", None, current["id"])


def test_work_ending_during_admission_cannot_paste(lane, monkeypatch):
    store, messaging, actor = lane
    active = assignment(store, "changing")
    queued = send(messaging, actor, "ready for paste", active)

    def terminal(request):
        assert request.before_send()
        store.update_operator_assignment(active, state="complete", complete=True)
        assert not request.before_send()
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.BLOCKED, reason_code="handoff_approval_no_longer_current")

    monkeypatch.setattr(messaging.delivery, "deliver", terminal)
    messaging.deliver_due()
    assert messaging.status(actor, queued["id"])["reason"] == "work_item_no_longer_active"


def test_route_refusal_lists_only_allowed_peer(lane):
    _, messaging, actor = lane
    with pytest.raises(MessageRouteError) as exc:
        messaging.send(actor, recipient_id="another", message="test", message_id=str(uuid4()))
    assert exc.value.permitted_peers == ["caller"]


def test_messaging_credential_cannot_use_controller_rest(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite", token="controller-secret"))
    app.state.store.register_agent(AgentRegisterRequest(
        agent_id="caller", project="demo", metadata={"codex_session_id": "current-thread"},
    ))
    client = TestClient(app)
    result = client.post(
        "/v2/agents/caller/messaging-credential",
        headers={"Authorization": "Bearer controller-secret"},
        json={"codex_session_id": "current-thread"},
    )
    assert result.status_code == 200, result.text
    headers = {"Authorization": f"Bearer {result.json()['token']}"}
    assert client.get("/v1/auth/check", headers=headers).status_code == 403
    assert client.post(
        "/v2/agents/caller/messaging-credential",
        headers=headers, json={"codex_session_id": "current-thread"},
    ).status_code == 403
