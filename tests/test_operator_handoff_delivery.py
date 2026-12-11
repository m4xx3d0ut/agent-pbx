from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient
from textual.app import App
from textual.widgets import DataTable, Static

from agent_pbx import operator_handoff_delivery, terminal_delivery, tmux
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.operator import OperatorService
from agent_pbx.schemas import AgentRegisterRequest, CommandCreateRequest
from agent_pbx.store import Store
from agent_pbx.ui.screens.operator_handoffs import (
    OperatorHandoffApprovalConfirmScreen,
    OperatorHandoffApprovalScreen,
    handoff_approval_phase,
    handoff_retry_command,
)
from test_terminal_delivery import _patch_ready_terminal, _register_mapping, _register_target


SOURCE = "operator-cp2"
TARGET = "operator-6-fork-caller-1"


@pytest.fixture
def approval(tmp_path, monkeypatch):
    app = create_app(ServerConfig(db_path=tmp_path / "cp2.sqlite"))
    service = app.state.operator_service
    store = service.store
    store.register_agent(
        AgentRegisterRequest(agent_id=SOURCE, project="agent-pbx-operator", agent_type="operator")
    )
    _register_target(store)
    _register_mapping(store)
    service.idle_target_delivery.runtime_snapshot = lambda _id: {
        "session_id": "session-1",
        "state": "ready",
    }
    sends = []
    _patch_ready_terminal(monkeypatch, capture="› unsent reviewer draft", sent=sends)
    state = {"capture": "› unsent reviewer draft"}
    monkeypatch.setattr(
        terminal_delivery.tmux_support, "capture_pane", lambda *args, **kwargs: state["capture"]
    )
    handoff = service.create_handoff(
        operator_agent_id=SOURCE,
        source_agent_id=SOURCE,
        target_operator_agent_id=TARGET,
        message="Test exact harmless handoff payload.",
        expires_at=time.time() + 300,
    )
    return app, service, handoff, state, sends


def approve(service, handoff, prior=None, *, delivery="tmux"):
    return service.approve_handoff(
        operator_agent_id=SOURCE,
        handoff_id=handoff["handoff_id"],
        delivery=delivery,
        metadata={"retry_delivery_command_id": prior} if prior else None,
    )


@pytest.mark.parametrize("purge", [False, True], ids=["restart", "purge-and-restart"])
def test_api_refusal_and_restart_retry_preserve_attempts(approval, purge):
    app, service, handoff, state, sends = approval
    client = TestClient(app)
    base = f"/v1/operator/handoffs/{handoff['handoff_id']}"
    request = {"operator_agent_id": SOURCE, "delivery": "tmux"}
    first = client.post(base + "/approve", json=request)
    assert first.status_code == 200, first.text
    refused = first.json()
    evidence = refused["handoff"]["delivery_evidence"]
    prior = refused["command"]["command_id"]
    saved_command = service.store.get_command(prior)
    assert refused["handoff"]["status"] == "approved"
    assert evidence["phase"] == "refused"
    assert evidence["retry_available"] is True
    assert evidence["text_pasted"] is evidence["submitted_to_codex"] is False
    assert evidence["attempt_receipt"]["input_phase"] == "pre_paste"
    assert not sends
    assert client.get(base).json()["delivery_evidence"] == evidence
    assert client.post(base + "/approve", json=request).json()["command"]["command_id"] == prior

    if purge:
        assert client.delete(f"/v1/agents/{TARGET}?delete_thread=true").status_code == 200
        assert service.store.get_command(prior) == saved_command
        _register_target(service.store)

    reopened = Store(service.store.path)
    reopened.init()
    restart = OperatorService(reopened)
    restart.idle_target_delivery.runtime_snapshot = service.idle_target_delivery.runtime_snapshot
    app.state.operator_service = restart
    state["capture"] = "›"
    retry_request = {**request, "metadata": {"retry_delivery_command_id": prior}}
    resumed = client.post(base + "/approve", json=retry_request)
    assert resumed.status_code == 200, resumed.text
    delivered = resumed.json()
    current = delivered["handoff"]["delivery_evidence"]
    assert current["phase"] == "submitted"
    assert current["prior_receipt"] == evidence["attempt_receipt"]
    assert current["attempt_receipt"]["attempt"] == 2
    assert current["retry_available"] is False
    assert delivered["command"]["command_id"] != prior
    assert delivered["command"]["payload"]["message_sha256"] == refused["command"]["payload"]["message_sha256"]
    assert restart.store.get_command(prior) == saved_command
    assert restart.store.get_command(prior)["result"]["input_phase"] == "pre_paste"
    assert len(sends) == 1 and "(300s remaining)" not in sends[0]
    assert client.post(base + "/approve", json=retry_request).status_code >= 400
    assert len(sends) == 1


def test_handoff_sends_use_managed_tmux_stage_guard(approval, monkeypatch):
    _, service, handoff, state, _ = approval
    prior = approve(service, handoff)["command"]["command_id"]
    other = service.create_handoff(
        operator_agent_id=SOURCE,
        source_agent_id=SOURCE,
        target_operator_agent_id=TARGET,
        message="A different harmless payload.",
    )
    state["capture"] = "›"
    sends = []

    def capture_send(pane, message, **kwargs):
        sends.append((pane, message, kwargs["on_delivery_stage"]))

    monkeypatch.setattr(terminal_delivery.tmux_support, "send_text", capture_send)
    approve(service, handoff, prior)
    approve(service, other)
    assert len(sends) == 2
    assert sends[0][0] == sends[1][0] == "%1"
    assert all(callable(stage_guard) for _, _, stage_guard in sends)
    assert sends[0][2] != sends[1][2]


def test_managed_tmux_send_uses_private_prompt_and_submit_buffers(monkeypatch):
    steps = []
    stages = []
    monkeypatch.setattr(tmux, "exit_pane_mode", lambda *args, **kwargs: False)

    def step(argv, stage, *, data=None):
        steps.append((argv[3:], stage, data))
        return "%1 0 0 0" if "display-message" in argv else ""

    monkeypatch.setattr(tmux, "_managed_tmux_delivery_step", step)
    for prompt in ("first prompt", "second prompt"):
        tmux.send_text(
            "%1", prompt, socket_path="/fixture/tmux.sock",
            on_delivery_stage=stages.append, submit_delay_seconds=0, bracketed_paste=True,
        )
    loads = [(argv[2], data) for argv, _, data in steps if argv[0] == "load-buffer"]
    pastes = [argv[argv.index("-b") + 1] for argv, _, _ in steps if argv[0] == "paste-buffer"]
    assert [data for _, data in loads] == ["first prompt", "\n", "second prompt", "\n"]
    assert pastes == [name for name, _ in loads]
    assert len(set(pastes)) == 4
    assert stages == ["paste_started", "paste_accepted", "submit_started", "submit_sent"] * 2


def test_retry_race_has_one_attempt_and_one_send(approval, monkeypatch):
    _, service, handoff, state, sends = approval
    prior = approve(service, handoff)["command"]["command_id"]
    state["capture"] = "›"
    entered, release = Event(), Event()

    def capture(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return state["capture"]

    monkeypatch.setattr(terminal_delivery.tmux_support, "capture_pane", capture)
    with ThreadPoolExecutor(max_workers=2) as workers:
        retry = workers.submit(approve, service, handoff, prior)
        try:
            assert entered.wait(5)
            pending = service.get_handoff(handoff_id=handoff["handoff_id"])
            assert pending["delivery_evidence"]["phase"] == "dispatching"
            assert pending["delivery_evidence"]["prior_receipt"]["command_id"] == prior
            with pytest.raises(ValueError, match="exact prior refused attempt"):
                workers.submit(approve, service, handoff, prior).result(timeout=5)
            with pytest.raises(ValueError, match="does not prove a pre-paste withdrawal"):
                service.cancel_handoff(
                    operator_agent_id=SOURCE, handoff_id=handoff["handoff_id"], reason="duplicate",
                )
            assert not sends
        finally:
            release.set()
        assert retry.result(timeout=5)["handoff"]["delivery_evidence"]["phase"] == "submitted"
    assert len(sends) == 1


@pytest.mark.parametrize("drift", ["payload", "recipient", "generation", "draft", "expiry", "missing-proof"])
def test_retry_refuses_changed_or_unproven_delivery(approval, monkeypatch, drift):
    _, service, handoff, state, sends = approval
    prior = approve(service, handoff)["command"]["command_id"]
    state["capture"] = "›"
    if drift == "payload":
        service.store.update_operator_handoff(handoff["handoff_id"], artifact_bundle=["changed"])
    elif drift == "recipient":
        other = "operator-other"
        service.store.register_agent(
            AgentRegisterRequest(agent_id=other, project="agent-pbx-operator", agent_type="operator")
        )
        with service.store.connect() as conn:
            conn.execute(
                "UPDATE operator_handoffs SET target_operator_agent_id=? WHERE handoff_id=?",
                (other, handoff["handoff_id"]),
            )
    elif drift == "generation":
        _register_mapping(service.store, runtime_generation="replacement")
    elif drift == "draft":
        state["capture"] = "› typed after earlier review"
    elif drift == "expiry":
        reads = []

        def capture(*args, **kwargs):
            reads.append(True)
            if len(reads) == 2:
                monkeypatch.setattr(operator_handoff_delivery, "now_ts", lambda: handoff["expires_at"])
            return "›"

        monkeypatch.setattr(terminal_delivery.tmux_support, "capture_pane", capture)
    else:
        with service.store.connect() as conn:
            conn.execute(
                "UPDATE commands SET result_json=json_remove(result_json, '$.input_phase') WHERE command_id=?",
                (prior,),
            )

    if drift in {"payload", "recipient", "missing-proof"}:
        with pytest.raises(ValueError, match="exact prior|durable exact pre-paste"):
            approve(service, handoff, prior)
    else:
        refused = approve(service, handoff, prior)["handoff"]["delivery_evidence"]
        assert refused["phase"] == "refused"
        assert refused["retry_available"] is False
        assert refused["prior_receipt"]["command_id"] == prior
        if drift == "expiry":
            assert refused["attempt_receipt"]["reason_code"] == "handoff_approval_no_longer_current"
    assert not sends


def test_ambiguous_send_holds_without_retry(approval, monkeypatch):
    _, service, handoff, state, sends = approval
    state["capture"] = "›"

    def uncertain(*args, **kwargs):
        sends.append("send entered")
        raise RuntimeError("simulated interruption after paste")

    monkeypatch.setattr(terminal_delivery.tmux_support, "send_text", uncertain)
    held = approve(service, handoff)
    evidence = held["handoff"]["delivery_evidence"]
    assert evidence["phase"] == "ambiguous"
    assert evidence["attempt_receipt"]["input_phase"] == "unknown"
    assert evidence["text_pasted"] is evidence["submitted_to_codex"] is None
    assert not evidence["retry_available"]
    with pytest.raises(ValueError, match="exact prior refused attempt"):
        approve(service, handoff, held["command"]["command_id"])
    assert sends == ["send entered"]


@pytest.mark.parametrize("status", ["preparing", "queued"])
def test_legacy_orphaned_attempt_is_visible_and_never_replayed_after_purge(approval, status):
    app, service, handoff, state, sends = approval
    repository = service.idle_target_delivery.repository
    command, _ = repository.create_idempotent_command(
        CommandCreateRequest(agent_id=TARGET, type="send_input", payload={
            "source": "operator_handoff",
            "handoff_id": handoff["handoff_id"],
            "resolved_delivery": "queue" if status == "queued" else "tmux",
            "message": "private handoff body to purge",
            "text": "legacy body alias to purge",
        }),
        delivery_request_id="legacy-orphan",
        delivery_request_sha256="a" * 64,
        status=status,
    )
    prior = command["command_id"]
    client = TestClient(app)
    assert client.delete(f"/v1/agents/{TARGET}?delete_thread=true").status_code == 200
    retained = {**command, "status": "canceled" if status == "queued" else status,
                "payload": {key: value for key, value in command["payload"].items()
                            if key not in {"message", "text"}}}
    assert service.store.get_command(prior) == retained
    assert client.get(f"/v1/agents/{TARGET}/commands?wait_seconds=0").json() == []

    state["capture"] = "›"
    held = approve(service, handoff)
    assert held["handoff"]["delivery_evidence"]["phase"] == "ambiguous"
    assert held["handoff"]["delivery_evidence"]["prior_receipt"]["command_id"] == prior
    assert held["handoff"]["safe_to_start"] is False
    assert service.store.get_operator_handoff(handoff["handoff_id"])["command_id"] is None
    with pytest.raises(ValueError, match="exact prior refused attempt"):
        approve(service, handoff, prior)
    with pytest.raises(ValueError, match="does not prove a pre-paste withdrawal"):
        service.cancel_handoff(
            operator_agent_id=SOURCE, handoff_id=handoff["handoff_id"], reason="duplicate",
        )
    assert service.store.get_operator_handoff(handoff["handoff_id"])["status"] == "proposed"
    assert service.store.get_command(prior) == retained
    assert not sends


def test_refused_attempt_can_be_withdrawn_without_discarding_receipt(approval):
    _, service, handoff, _, sends = approval
    first = approve(service, handoff)
    before = first["command"]
    canceled = service.cancel_handoff(
        operator_agent_id=SOURCE, handoff_id=handoff["handoff_id"], reason="duplicate",
    )["handoff"]
    assert canceled["status"] == "canceled"
    assert canceled["summary"] == "Canceled after verified pre-paste refusal: duplicate."
    assert canceled["metadata"]["cancellation"]["pre_paste_command_id"] == before["command_id"]
    assert service.store.get_command(before["command_id"]) == before
    assert canceled["delivery_evidence"]["attempt_receipt"] == first["handoff"]["delivery_evidence"]["attempt_receipt"]
    with pytest.raises(ValueError, match="already terminal"):
        approve(service, handoff, before["command_id"])
    assert not sends


def test_expired_retry_fails_before_new_terminal_call(approval, monkeypatch):
    _, service, handoff, _, sends = approval
    prior = approve(service, handoff)["command"]["command_id"]
    monkeypatch.setattr(operator_handoff_delivery, "now_ts", lambda: handoff["expires_at"])
    with pytest.raises(ValueError, match="has expired"):
        approve(service, handoff, prior)
    assert service.handoff_delivery_attempts.latest(handoff["handoff_id"])["attempt"] == 1
    assert not sends


def test_legacy_and_record_only_phases_are_preserved(approval):
    _, service, handoff, _, sends = approval
    assert handoff_approval_phase(handoff) == "proposed"
    assert handoff_approval_phase({"status": "pending_launch"}) == "pending launch"
    assert handoff_approval_phase({"status": "sent", "delivery_status": "sent"}) == "sent"
    recorded = approve(service, handoff, delivery="record_only")
    assert handoff_approval_phase(recorded["handoff"]) == "record only"
    assert handoff_retry_command(recorded["handoff"]) is None
    assert recorded["command"] is None and sends == []


@pytest.mark.asyncio
async def test_aprv_displays_phase_and_requires_exact_prior_confirmation(approval):
    _, service, handoff, _, _ = approval
    outcome = approve(service, handoff)
    row = outcome["handoff"]
    command_id = outcome["command"]["command_id"]
    class ApprovalApp(App):
        CSS = "DataTable { height: 6; }"

    app = ApprovalApp()
    async with app.run_test(size=(140, 38)) as pilot:
        await app.push_screen(OperatorHandoffApprovalScreen(operator_agent_id=SOURCE, handoffs=[row]))
        table = app.screen.query_one(DataTable)
        assert "refused" in table.get_row(row["handoff_id"])
        assert command_id[:12] in table.get_row(row["handoff_id"])
        assert await pilot.click("#operator-handoff-retry")
        await pilot.pause()
        assert isinstance(app.screen, OperatorHandoffApprovalConfirmScreen)
        assert app.screen.handoff_ids == (row["handoff_id"],)
        assert app.screen.retry_command_id == command_id
        assert command_id in str(app.screen.query_one("#operator-handoff-confirm-summary", Static).render())
