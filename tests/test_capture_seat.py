from dataclasses import replace
from uuid import uuid4

import pytest

from agent_pbx.agent_messaging import MessagingIdentity
from agent_pbx.agent_plugins.repository import PluginConflict
from agent_pbx.demo.capture_broker import CaptureBroker, CaptureProfile, CaptureRequest
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store
from test_plugin_seats import enrolled, map_fixture


def test_capture_tools_discover_starting_seat_but_execute_only_for_exact_on_transition(
    enrolled, tmp_path, monkeypatch,
):
    seats, store, enrollment, messages = enrolled
    agent_id = "codex-plugin-probe"
    profile = CaptureProfile(
        "demo-director", frozenset({agent_id}), "/tmp/demo-outer.sock", "/usr/bin/tmux",
        ("http://127.0.0.1:18928",), "/usr/bin/python3", "/tmp/demo-worker", "0" * 64,
        browser_requesters=frozenset({agent_id}),
    )
    broker = CaptureBroker(tmp_path, store, profile, lambda: "test-capture-artifact",
                           seat_admission=seats.capture_admission)
    seats.has_capture_jobs = broker.has_open_jobs
    identity = MessagingIdentity(agent_id, enrollment.codex_session_id, "caller")
    try:
        assert not broker.discoverable(identity)
        start = seats.begin("probe", True)
        issued = messages.issue(agent_id, enrollment.codex_session_id)
        principal = messages.authenticate(store.verify_token(issued["token"]))
        assert broker.discoverable(principal)
        assert not broker.eligible(principal)
        assert not broker.discoverable(replace(principal, session_id=str(uuid4())))
        with pytest.raises(ValueError, match="enrolled"):
            broker.catalog(principal)

        map_fixture(store, start, enrollment)
        monkeypatch.setattr(seats.lifecycle, "_assess_mapping", lambda _mapping: {"state": "ready"})
        monkeypatch.setattr(seats, "_runtime_idle", lambda _mapping: False)
        with pytest.raises(PluginConflict, match="live proof"):
            seats.finish("probe", start["transition_id"])
        monkeypatch.setattr(seats, "_runtime_idle", lambda _mapping: True)
        seats.finish("probe", start["transition_id"])
        assert broker.catalog(principal) == {"self": True, "browser_origins": list(profile.origins)}

        for target in ("outer-window", "managed-pane"):
            with pytest.raises(ValueError, match="Other panes"):
                broker.request(principal, CaptureRequest(request_id=str(uuid4()), target=target))
        request = CaptureRequest(request_id=str(uuid4()), target="browser", selector=profile.origins[0])
        job = broker.request(principal, request)
        assert job["state"] == "pending"
        with pytest.raises(PluginConflict, match="capture jobs"):
            seats.begin("probe", False)

        # An already admitted stop can race a deferred browser request. The
        # same thread after resume must get a new approval for that job.
        seats.has_capture_jobs = None
        stop = seats.begin("probe", False)
        with store.connect() as db:
            db.execute("DELETE FROM tmux_runtime_mappings WHERE entity_id=?", (agent_id,))
        seats.finish("probe", stop["transition_id"])
        assert store.verify_token(issued["token"]) is None
        assert not broker.discoverable(identity)
        again = seats.begin("probe", True)
        map_fixture(store, again, enrollment, pane="%2")
        seats.finish("probe", again["transition_id"])
        with pytest.raises(ValueError, match="authority changed"):
            broker.approve(job["id"], job["digest"], True)
        assert not list((tmp_path / "demo-capture").glob("*/artifact-*"))
        assert broker.approve(job["id"], job["digest"], False)["state"] == "denied"
    finally:
        broker.close()


def test_capture_worker_refuses_queued_job_when_approved_pane_changes(tmp_path, monkeypatch):
    store = Store(tmp_path / "agents.sqlite")
    store.init()
    actor = MessagingIdentity("demo-director", str(uuid4()), "caller")
    store.register_agent(AgentRegisterRequest(agent_id=actor.agent_id, project="fixture",
        metadata={"cwd": str(tmp_path), "codex_session_id": actor.session_id}))
    profile = CaptureProfile(actor.agent_id, frozenset(), "/tmp/fixture", "/usr/bin/tmux", (),
                             "/usr/bin/python3", "/tmp/fixture-worker", "a" * 64)
    broker = CaptureBroker(tmp_path, store, profile, lambda: "reviewed-revision")
    ticks = [100]
    monkeypatch.setattr(broker.targets, "target", lambda *_: {"panes": [{"pane": "%12", "ticks": ticks[0]}]})
    scheduled = []
    monkeypatch.setattr(broker.pool, "submit", lambda function, job: scheduled.append((function, job)))
    try:
        job = broker.request(actor, CaptureRequest(request_id=str(uuid4()), target="outer-pane", selector="%12"))
        assert broker.approve(job["id"], job["digest"], True)["state"] == "queued"
        ticks[0] = 200
        (work, job_id), = scheduled
        work(job_id)
        row = broker.status(actor, job_id)
        assert row["state"] == "failed" and "authority changed" in row["result"]["reason"]
        assert not (broker.root / job_id).exists()
    finally:
        broker.close()
