from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from agent_pbx import terminal_delivery
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.operator import OperatorService
from agent_pbx.operator_assignment_delivery import OperatorAssignmentDeliveryRequest
from agent_pbx.schemas import ReportCreateRequest
from agent_pbx.store import Store
from test_operator import prepare_exact_idle_delivery_target, register_operator_and_caller


OWNER = "operator-0"
CALLER = "caller-1"
FORK = "operator-0-fork-caller-1"
TOKEN = "disposable-campaign-controller-fixture"


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    app = create_app(ServerConfig(db_path=tmp_path / "assignment.sqlite", token=TOKEN))
    service = app.state.operator_service
    store = service.store
    register_operator_and_caller(store, tmp_path)
    fork = service.ensure_fork(
        operator_agent_id=OWNER, source_caller_agent_id=CALLER,
        fork_agent_id=FORK, status="running", metadata={"pbx_mode": "report"},
    )
    _, sends = prepare_exact_idle_delivery_target(
        store, monkeypatch, service=service, agent_id=FORK, workspace=tmp_path / "caller-1",
    )
    service.idle_target_delivery.runtime_snapshot = None
    screen = {"text": "› an untouched draft"}

    def capture(*args, **kwargs):
        return screen["text"]

    monkeypatch.setattr(terminal_delivery.tmux_support, "capture_pane", capture)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    return client, service, fork, screen, sends


def start(service, fork):
    campaign = service.start_campaign(
        operator_agent_id=OWNER, title="Portable assignment", objective="Exercise receipt binding",
        criteria=[], assignments=[{"target_agent_id": CALLER, "operator_fork_id": fork["operator_fork_id"],
                                   "prompt": "Complete the exact fixture task."}],
        delivery="tmux",
    )
    assignment = campaign["assignments"][0]
    command = service.store.get_command(assignment["last_command_id"])
    binding = {
        "operator_agent_id": OWNER, "action": "retry", "original_command_id": command["command_id"],
        "recipient_agent_id": FORK, "operator_fork_id": fork["operator_fork_id"],
        "payload_sha256": command["payload"]["message_sha256"],
    }
    api_path = f"/v1/operator/campaigns/{campaign['campaign_id']}/assignments/{assignment['assignment_id']}/delivery"
    return campaign, assignment, command, binding, api_path


def test_proved_refusal_preserves_original_and_retries_once_after_restart(delivery):
    client, service, fork, screen, sends = delivery
    campaign, assignment, original, binding, url = start(service, fork)
    assert assignment["state"] == "waiting" and assignment["completed_at"] is None
    assert original["result"]["input_phase"] == "pre_paste"
    assert sends == []
    before = service.store.list_operator_campaign_events(assignment_id=assignment["assignment_id"])
    reopened = OperatorService(Store(service.store.path))
    client.app.state.operator_service = reopened
    screen["text"] = "›"
    retry = client.post(url, json=binding)
    assert retry.status_code == 200, retry.text
    response = retry.json()
    assert response["retry"]["outcome"] == "delivered"
    assert response["retry"]["command_id"] != original["command_id"]
    actual = service.store.get_command(response["retry"]["command_id"])
    assert actual["payload"]["message_sha256"] == binding["payload_sha256"]
    assert sends[0][1] == service._initial_assignment_message(campaign=campaign, assignment=assignment)
    assert client.post(url, json=binding).status_code == 409
    assert len(sends) == 1
    assert service.store.get_command(original["command_id"]) == original
    for event in before:
        assert service.store.get_operator_campaign_event(event["event_id"]) == event


@pytest.mark.parametrize("action", ["owner_relay", "human_ack"])
def test_explicit_ack_stays_separate_from_terminal_delivery_and_freeform_report(delivery, action):
    client, service, fork, screen, sends = delivery
    campaign, assignment, original, binding, url = start(service, fork)
    ident = assignment["assignment_id"]
    service.store.create_report(
        FORK,
        ReportCreateRequest(project="agent-pbx-operator", status="working", summary="Got it",
                            detail="Free form receipt claim",
                            metadata={"campaign_id": campaign["campaign_id"], "assignment_id": ident}),
    )
    assert not any(
        event["event_type"] == "assignment_delivery_acknowledged"
        for event in service.store.list_operator_campaign_events(assignment_id=ident)
    )
    with pytest.raises(ValueError, match="cannot be established by a work report"):
        service.report_assignment(
            operator_agent_id=OWNER, campaign_id=campaign["campaign_id"], assignment_id=ident,
            state="sent", summary="Claimed sent", detail="Ordinary report does not prove delivery.",
        )
    actor = FORK if action == "human_ack" else OWNER
    other_actor = OWNER if actor == FORK else FORK
    denied = client.post(url, json={**binding, "action": action, "operator_agent_id": other_actor})
    assert denied.status_code == 409 and denied.json()["detail"]["retryable"] is False
    ack = client.post(url, json={**binding, "action": action, "operator_agent_id": actor})
    assert ack.status_code == 200, ack.text
    assert ack.json()["acknowledgement"] == action
    kind = ("owner_attestation" if action == "owner_relay"
            else "controller_attested_recipient_acknowledgement")
    assert ack.json()["acknowledgement_provenance"] == {"actor_agent_id": actor, "kind": kind}
    assert ack.json()["automation"]["outcome"] == "target_not_ready"
    recorded = service.store.get_operator_campaign_event(ack.json()["event_id"])
    assert recorded["operator_agent_id"] == actor
    assert service.store.get_operator_campaign_assignment(ident) == assignment
    assert client.post(url, json={**binding, "action": action, "operator_agent_id": actor}).json() == ack.json()
    screen["text"] = "›"
    assert client.post(url, json=binding).status_code == 409
    assert not sends
    assert service.store.get_command(original["command_id"]) == original


@pytest.mark.parametrize("drift", ["payload", "recipient", "fork", "generation", "draft"])
def test_retry_denies_drift(delivery, monkeypatch, drift):
    client, service, fork, screen, sends = delivery
    _, assignment, _, binding, url = start(service, fork)
    screen["text"] = "›"
    if drift in {"payload", "recipient", "fork"}:
        field = {"payload": "payload_sha256", "recipient": "recipient_agent_id", "fork": "operator_fork_id"}[drift]
        binding[field] = "f" * 64
        assert client.post(url, json=binding).status_code >= 400
    elif drift == "generation":
        with service.store.connect() as conn:
            conn.execute(
                """UPDATE tmux_runtime_mappings
                   SET metadata_json = json_set(metadata_json, '$.runtime_generation', 'replacement')
                   WHERE entity_id = ?""",
                (FORK,),
            )
        response = client.post(url, json=binding)
        assert response.json()["retry"]["outcome"] == "stale_mapping"
    else:
        screen["text"] = "› a newly occupied draft"
        response = client.post(url, json=binding)
        assert response.json()["retry"]["outcome"] == "target_not_ready"
    assert sends == []
    assert service.store.get_operator_campaign_assignment(assignment["assignment_id"]) == assignment


def test_terminal_ambiguous_attempt_can_be_attested_but_never_retried(delivery, monkeypatch):
    client, service, fork, screen, sends = delivery
    screen["text"] = "›"

    def interrupted(*args, **kwargs):
        sends.append("entered send")
        raise RuntimeError("simulated uncertain paste")

    monkeypatch.setattr(terminal_delivery.tmux_support, "send_text", interrupted)
    campaign, assignment, original, binding, url = start(service, fork)
    ident = assignment["assignment_id"]
    assert original["result"]["input_phase"] == "unknown"
    assert campaign["status"] == "blocked" and assignment["state"] == "blocked"
    assert client.post(url, json=binding).status_code == 409
    ack = client.post(url, json={**binding, "action": "owner_relay"})
    assert ack.status_code == 200, ack.text
    assert ack.json()["automation"]["outcome"] == "ambiguous"
    assert service.store.get_operator_campaign_assignment(ident) == assignment
    assert service.store.get_operator_campaign(campaign["campaign_id"])["completed_at"] == campaign["completed_at"]
    assert sends == ["entered send"]


def test_one_concurrent_retry_reservation(delivery, monkeypatch):
    _, service, fork, _, sends = delivery
    campaign, assignment, _, binding, _ = start(service, fork)
    entered, release = Event(), Event()

    def capture(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return "›"

    monkeypatch.setattr(terminal_delivery.tmux_support, "capture_pane", capture)
    args = {"campaign_id": campaign["campaign_id"], "assignment_id": assignment["assignment_id"],
            "request": OperatorAssignmentDeliveryRequest(**binding)}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.act_on_assignment_delivery, **args)
        try:
            assert entered.wait(10)
            with pytest.raises(ValueError, match="already acknowledged or retry reserved"):
                pool.submit(service.act_on_assignment_delivery, **args).result(timeout=10)
            with pytest.raises(ValueError, match="retry is in flight or unresolved"):
                service.act_on_assignment_delivery(
                    **{**args, "request": OperatorAssignmentDeliveryRequest(**{**binding, "action": "owner_relay"})},
                )
            with pytest.raises(ValueError, match="retry is in flight or unresolved"):
                service.send_followup(
                    operator_agent_id=OWNER, campaign_id=campaign["campaign_id"],
                    target_agent_id=CALLER, assignment_id=assignment["assignment_id"],
                    message="A competing new follow-up.", delivery="tmux",
                )
            assert sends == []
        finally:
            release.set()
        assert first.result(timeout=10)["retry"]["outcome"] == "delivered"
    assert len(sends) == 1


def test_historical_terminal_refusal_without_phase_can_be_attested_but_not_retried(delivery):
    client, service, fork, screen, sends = delivery
    campaign, assignment, original, binding, url = start(service, fork)
    ident = assignment["assignment_id"]
    with service.store.connect() as conn:
        conn.execute(
            "UPDATE commands SET result_json = json_remove(result_json, '$.input_phase') WHERE command_id = ?",
            (original["command_id"],),
        )
        conn.execute(
            """
            UPDATE operator_campaign_events
            SET command_id = NULL, detail_json = json_remove(
                detail_json, '$.delivery_error.input_phase', '$.payload_sha256', '$.pre_paste_retry_candidate'
            )
            WHERE assignment_id = ? AND event_type = 'dispatch_failed'
            """,
            (ident,),
        )
        conn.execute(
            """UPDATE operator_campaign_assignments SET state = 'blocked', last_command_id = NULL,
                       completed_at = updated_at WHERE assignment_id = ?""",
            (ident,),
        )
    service.store.reconcile_operator_campaign_terminal_state(campaign["campaign_id"])
    historical = service.store.get_operator_campaign_assignment(ident)
    screen["text"] = "›"
    assert client.post(url, json=binding).status_code == 409
    attestation = client.post(url, json={**binding, "action": "owner_relay"})
    assert attestation.status_code == 200, attestation.text
    assert attestation.json()["automation"]["outcome"] == "target_not_ready"
    assert attestation.json()["automation"]["input_phase"] is None
    assert service.store.get_operator_campaign_assignment(ident) == historical
    assert sends == []


def test_unsettled_retry_cannot_be_replayed_or_attested_after_restart(delivery):
    client, service, fork, screen, sends = delivery
    campaign, assignment, original, binding, url = start(service, fork)
    service.assignment_delivery_receipts.record_or_reserve(
        campaign["campaign_id"], assignment["assignment_id"], OperatorAssignmentDeliveryRequest(**binding),
    )
    client.app.state.operator_service = OperatorService(Store(service.store.path))
    screen["text"] = "›"
    assert client.post(url, json=binding).status_code == 409
    assert client.post(url, json={**binding, "action": "owner_relay"}).status_code == 409
    assert service.store.get_command(original["command_id"]) == original
    assert sends == []


def test_ordinary_followup_leaves_terminal_assignment_intact(delivery):
    _, service, fork, screen, sends = delivery
    campaign, assignment, _, _, _ = start(service, fork)
    ident = assignment["assignment_id"]
    service.report_assignment(
        operator_agent_id=OWNER, campaign_id=campaign["campaign_id"], assignment_id=ident,
        state="blocked", summary="Fixture closed", detail="Owner closed the fixture assignment.",
    )
    service.store.reconcile_operator_campaign_terminal_state(campaign["campaign_id"])
    closed = service.store.get_operator_campaign_assignment(ident)
    screen["text"] = "›"
    with service.store.connect() as conn:
        conn.execute("UPDATE operator_campaigns SET objective = 'Later title context' WHERE campaign_id = ?",
                     (campaign["campaign_id"],))
    with pytest.raises(ValueError, match="initial assignment delivery requires the guarded retry"):
        service.send_followup(
            operator_agent_id=OWNER, campaign_id=campaign["campaign_id"],
            target_agent_id=CALLER, assignment_id=ident,
            message=service._initial_assignment_message(campaign=campaign, assignment=assignment),
            delivery="tmux",
        )
    assert sends == []
    sent = service.send_followup(
        operator_agent_id=OWNER, campaign_id=campaign["campaign_id"],
        target_agent_id=CALLER, assignment_id=ident, message="Ordinary new follow-up.", delivery="tmux",
    )
    assert sent["status"] == "sent" and sends[0][1] == "Ordinary new follow-up."
    assert service.store.get_operator_campaign_assignment(ident) == closed


def test_recipient_credential_is_joined_to_current_fork_thread(delivery):
    _, service, fork, _, _ = delivery
    current_thread = "retained-fork-thread"
    with service.store.connect() as conn:
        conn.execute(
            "UPDATE operator_forks SET fork_codex_session_id = ? WHERE operator_fork_id = ?",
            (current_thread, fork["operator_fork_id"]),
        )
    campaign, assignment, _, binding, _ = start(service, fork)
    request = OperatorAssignmentDeliveryRequest(**{**binding, "action": "human_ack", "operator_agent_id": FORK})
    args = {"campaign_id": campaign["campaign_id"], "assignment_id": assignment["assignment_id"], "request": request}
    with pytest.raises(ValueError, match="current fork thread"):
        service.act_on_assignment_delivery(**args, authenticated_recipient_session_id="other-thread")
    receipt = service.act_on_assignment_delivery(**args, authenticated_recipient_session_id=current_thread)
    assert receipt["acknowledgement_provenance"] == {"kind": "recipient_acknowledgement", "actor_agent_id": FORK}
