from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_pbx import terminal_delivery
from agent_pbx.agent_messaging import AgentMessagingService
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.mcp_tools import create_mcp_asgi_app
from agent_pbx.operator import OperatorService
from agent_pbx.operator_assignment_delivery import OperatorAssignmentDeliveryRequest
from agent_pbx.schemas import ReportCreateRequest
from agent_pbx.store import Store
from agent_pbx.tui import AgentPBXTUI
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
            report = service.store.create_report(
                FORK, ReportCreateRequest(
                    project="agent-pbx-operator", status="done", summary="During the retry",
                    detail="A concurrent report must stay deferred until terminal evidence settles.",
                    metadata={"campaign_id": campaign["campaign_id"], "assignment_id": assignment["assignment_id"]},
                ),
            )
            assert service.store.reconcile_operator_terminal_report(report["report_id"])["status"] == "deferred_workflow"
            assert service.campaign_status(campaign_id=campaign["campaign_id"])[0]["status"] == "running"
            owner = next(agent for agent in service.store.list_agents() if agent["agent_id"] == OWNER)
            assert owner["active_campaign_count"] == 1
            assert sends == []
        finally:
            release.set()
        settled = first.result(timeout=10)
        assert settled["retry"]["outcome"] == "delivered"
    restarted = OperatorService(Store(service.store.path))
    closed = restarted.campaign_status(campaign_id=campaign["campaign_id"])[0]
    assert closed["status"] == "complete"
    assert closed["assignments"][0]["last_report_id"] == report["report_id"]
    owner = next(agent for agent in restarted.store.list_agents() if agent["agent_id"] == OWNER)
    assert owner["active_campaign_count"] == 0
    events = [
        event["payload"] for event in restarted.store.list_subject_events(
            campaign["campaign_id"], event_type="operator_campaign_event",
        ) if event["payload"].get("campaign_event_id")
    ]
    assert [event["event_type"] for event in events] == [
        "assignment_delivery_retry_reserved", "assignment_delivery_retry_settled",
    ]
    assert events[1]["campaign_event_id"] == settled["event_id"]
    assert all(event["operator_agent_id"] == OWNER and event["fork_agent_id"] == FORK for event in events)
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
    assert receipt["acknowledgement_provenance"] == {
        "kind": "recipient_acknowledgement", "actor_agent_id": FORK, "recipient_session_id": current_thread,
    }


def test_active_retry_remains_visible_after_restart_and_bounded_event_history(delivery):
    client, service, fork, _, sends = delivery
    campaign, assignment, original, binding, _ = start(service, fork)
    cid, aid = campaign["campaign_id"], assignment["assignment_id"]
    claim = service.assignment_delivery_receipts.record_or_reserve(
        cid, aid, OperatorAssignmentDeliveryRequest(**binding),
    )
    for i in range(26):
        service.store.add_operator_campaign_event(
            campaign_id=cid, assignment_id=aid, operator_agent_id=OWNER,
            event_type="fixture_note", summary=f"Event {i}",
        )
    restarted = OperatorService(Store(service.store.path))
    client.app.state.operator_service = restarted
    active = client.get("/v2/operator/campaigns", params={"status": "running"}).json()["campaigns"]
    assert active[0]["assignments"][0]["outstanding_delivery_retry_id"] == claim["request_id"]
    detail = client.get(f"/v2/operator/campaigns/{cid}").json()
    assert not any(item["event_id"] == claim["event_id"] for item in detail["events"])
    assert "delivery retry unresolved" in AgentPBXTUI(server="http://fixture.invalid").format_campaign_detail(detail)
    with pytest.raises(ValueError, match="assignment_delivery_retry"):
        restarted.report_assignment(
            operator_agent_id=OWNER, campaign_id=cid, assignment_id=aid,
            state="complete", summary="Premature close", detail="The hold must prevent closing.",
        )
    with pytest.raises(ValueError, match="assignment_delivery_retry"):
        restarted.finish_campaign(
            operator_agent_id=OWNER, campaign_id=cid, status="complete",
            summary="Premature finish", detail="The hold must prevent finishing.",
        )
    with pytest.raises(ValueError, match="reservation changed"):
        restarted.assignment_delivery_receipts.settle_retry(
            claim, OWNER, {**original["result"], "request_id": claim["request_id"], "outcome": "delivered"},
        )
    assert restarted.campaign_status(campaign_id=cid)[0]["assignments"][0]["outstanding_delivery_retry_id"] == claim["request_id"]
    assert restarted.store.get_operator_campaign_assignment(aid) == assignment
    assert sends == []


def test_retry_reserved_after_explicit_report_precheck_still_blocks_write(delivery, monkeypatch):
    _, service, fork, _, sends = delivery
    campaign, assignment, _, binding, _ = start(service, fork)
    cid, aid = campaign["campaign_id"], assignment["assignment_id"]
    create_report = service.store.create_report

    def racing_report(*args, **kwargs):
        service.assignment_delivery_receipts.record_or_reserve(
            cid, aid, OperatorAssignmentDeliveryRequest(**binding),
        )
        return create_report(*args, **kwargs)

    monkeypatch.setattr(service.store, "create_report", racing_report)
    with pytest.raises(ValueError, match="assignment_delivery_retry"):
        service.report_assignment(
            operator_agent_id=OWNER, campaign_id=cid, assignment_id=aid,
            state="complete", summary="Lost the race", detail="This report must not commit.",
        )
    with service.store.connect() as conn:
        assert not conn.execute("SELECT 1 FROM reports WHERE summary = 'Lost the race'").fetchall()
    assert service.store.get_operator_campaign_assignment(aid) == assignment
    assert sends == []


def test_legacy_settlement_reopens_active_view_without_republication(delivery):
    client, service, fork, screen, sends = delivery
    campaign, _, _, binding, url = start(service, fork)
    cid = campaign["campaign_id"]
    screen["text"] = "›"
    settled = client.post(url, json=binding).json()
    assert settled["retry"]["outcome"] == "delivered"
    with service.store.connect() as conn:
        conn.execute(
            """UPDATE operator_campaign_events
               SET detail_json = json_remove(detail_json, '$.claim_event_id', '$.request_id')
               WHERE event_id = ?""",
            (settled["event_id"],),
        )
        conn.execute(
            "DELETE FROM events WHERE subject_id = ? AND json_extract(payload_json, '$.campaign_event_id') IS NOT NULL",
            (cid,),
        )
    restarted = OperatorService(Store(service.store.path))
    before = restarted.store.list_subject_events(cid, event_type="operator_campaign_event")
    active = restarted.campaign_status(campaign_id=cid)[0]
    assert "outstanding_delivery_retry_id" not in active["assignments"][0]
    assert restarted.store.operator_campaign_completion_blockers(cid) == []
    assert restarted.store.list_subject_events(cid, event_type="operator_campaign_event") == before
    assert len(sends) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient_first", [False, True])
async def test_controller_and_scoped_credential_receipts_are_independently_idempotent(
    delivery, tmp_path, recipient_first,
):
    client, service, fork, _, sends = delivery
    campaign, assignment, original, binding, url = start(service, fork)
    cid, aid = campaign["campaign_id"], assignment["assignment_id"]
    session = "session-fork-1"
    service.store.update_operator_fork(fork["operator_fork_id"], fork_codex_session_id=session)
    messaging = AgentMessagingService(service.store, tmp_path / "fixture-messages.sqlite",
                                      orchestrator="", audience="local")
    token = messaging.issue(FORK, session)["token"]
    app, mcp = create_mcp_asgi_app(
        service.store, ServerConfig(db_path=service.store.path, token=TOKEN), messaging=messaging,
    )

    async def recipient_ack():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as http:
            response = await http.post(
                "/", headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "pbx_operator_ack_assignment_delivery", "arguments": {
                        "campaign_id": cid, "assignment_id": aid,
                        **{key: binding[key] for key in ("original_command_id", "operator_fork_id", "payload_sha256")},
                    },
                }},
            )
        assert response.status_code == 200, response.text
        event = next(json.loads(line.removeprefix("data: ")) for line in response.text.splitlines()
                     if line.startswith("data: "))
        result = event["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    def owner_ack():
        response = client.post(url, json={**binding, "action": "owner_relay"})
        assert response.status_code == 200, response.text
        return response.json()

    async with mcp.session_manager.run():
        if recipient_first:
            recipient = await recipient_ack()
            owner = owner_ack()
        else:
            owner = owner_ack()
            recipient = await recipient_ack()
        controller = client.post(url, json={**binding, "action": "human_ack", "operator_agent_id": FORK}).json()
        assert owner_ack() == owner
        assert await recipient_ack() == recipient
    assert owner["acknowledgement_provenance"]["kind"] == "owner_attestation"
    assert recipient["acknowledgement_provenance"]["recipient_session_id"] == session
    assert controller["acknowledgement_provenance"]["kind"] == "controller_attested_recipient_acknowledgement"
    assert owner["automation"] == recipient["automation"] == controller["automation"]
    assert owner["automation"]["outcome"] == "target_not_ready"
    projected = [
        x["payload"] for x in service.store.list_subject_events(cid, event_type="operator_campaign_event")
        if x["payload"].get("campaign_event_id")
    ]
    assert len(projected) == 3
    assert {x["campaign_event_id"] for x in projected} == {owner["event_id"], recipient["event_id"], controller["event_id"]}
    assert {x["operator_agent_id"] for x in projected} == {OWNER}
    assert {x["fork_agent_id"] for x in projected} == {FORK}
    assert {x["actor_agent_id"] for x in projected} == {OWNER, FORK}
    ui = AgentPBXTUI(server="http://fixture.invalid")
    rendered = ui.format_campaign_detail(service.campaign_status(campaign_id=cid)[0])
    for label in ("owner relay attestation", "recipient ACK · session-bound", "controller-attested recipient ACK"):
        assert label in rendered
    assert service.store.get_command(original["command_id"]) == original and sends == []


def test_historical_recipient_label_remains_exact_without_losing_new_scoped_ack(delivery):
    _, service, fork, _, _ = delivery
    campaign, assignment, _, binding, _ = start(service, fork)
    cid, aid = campaign["campaign_id"], assignment["assignment_id"]
    session = "session-fork-1"
    service.store.update_operator_fork(fork["operator_fork_id"], fork_codex_session_id=session)
    request = OperatorAssignmentDeliveryRequest(**{**binding, "action": "human_ack", "operator_agent_id": FORK})
    params = {"campaign_id": cid, "assignment_id": aid, "request": request, "authenticated_recipient_session_id": session}
    old = service.act_on_assignment_delivery(**params)
    with service.store.connect() as conn:
        conn.execute(
            """UPDATE operator_campaign_events SET detail_json = json_remove(
               detail_json, '$.acknowledgement_provenance.recipient_session_id') WHERE event_id = ?""",
            (old["event_id"],),
        )
        conn.execute("DELETE FROM events WHERE json_extract(payload_json, '$.campaign_event_id') = ?", (old["event_id"],))
    historical = service.store.get_operator_campaign_event(old["event_id"])
    saved = service.act_on_assignment_delivery(**params)
    assert saved["event_id"] != old["event_id"]
    assert saved == service.act_on_assignment_delivery(**params)
    assert service.store.get_operator_campaign_event(old["event_id"]) == historical
    assert historical["detail"]["acknowledgement_provenance"] == {
        "kind": "recipient_acknowledgement", "actor_agent_id": FORK,
    }
