import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_pbx.agent_messaging import MessagingIdentity
from agent_pbx.joplin_evidence import read_handoff_note
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store
from agent_pbx import tui


def test_parked_writer_cannot_release_or_renew_replacement(tmp_path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(AgentRegisterRequest(agent_id="caller", project="demo"))
    pane = {
        "entity_id": "caller", "server_mode": "dedicated", "server_id": "demo",
        "socket_path": "/tmp/runtime.sock", "session_name": "demo", "pane_id": "%1",
    }
    store.upsert_tmux_runtime_mapping(**pane)
    parked = store.acquire_tmux_writer_lease("caller", client_id="tui", ttl_seconds=30)
    store.upsert_tmux_runtime_mapping(**{**pane, "pane_id": "%2"})
    replacement = store.acquire_tmux_writer_lease("caller", client_id="tui", ttl_seconds=30)
    with pytest.raises(ValueError, match="parked tmux writer lease changed"):
        store.release_tmux_writer_lease("caller", client_id="tui", expected_updated_at=parked["updated_at"])
    with pytest.raises(ValueError, match="parked tmux writer lease changed"):
        store.acquire_tmux_writer_lease(
            "caller", client_id="tui", ttl_seconds=30, expected_updated_at=parked["updated_at"],
        )
    assert store.get_tmux_runtime_mapping("caller") == replacement


@pytest.mark.asyncio
async def test_tui_parks_draft_and_releases_only_empty_composer(monkeypatch):
    app = tui.AgentPBXTUI(server="http://127.0.0.1:8765", token="test")
    agent = "caller"
    mapping = {
        "state": "ready", "writer_client_id": app.tmux_terminal_client_id,
        "writer_lease_active": True, "writer_lease_expires_at": time.time() + 30,
        "pane_id": "%1", "pane_pid": 50, "process_start_ticks": 100, "updated_at": 123.0,
        "socket_path": "/tmp/runtime.sock",
    }
    app.embedded_terminal_agent_id = agent
    app.tmux_runtime_mapping_by_agent[agent] = mapping
    assert app.park_embedded_tmux_writer()
    app.embedded_terminal_agent_id = None
    frame = tui.tmux_support.TmuxPaneFrame(50, 4, 0, ("draft",))
    monkeypatch.setattr(tui.tmux_support, "capture_pane_frame", lambda *a, **kw: frame)
    monkeypatch.setattr(tui, "runtime_process_start_ticks", lambda pid: 100)
    empty = Mock(return_value=False)
    monkeypatch.setattr(tui, "codex_composer_is_empty", empty)
    monkeypatch.setattr(app, "fetch_tmux_runtime_mapping", AsyncMock(return_value=mapping))
    release = AsyncMock(return_value=True)
    acquire = AsyncMock(return_value=mapping)
    monkeypatch.setattr(app, "release_tmux_writer_lease", release)
    monkeypatch.setattr(app, "acquire_tmux_writer_lease", acquire)
    await app.renew_parked_tmux_writers()
    acquire.assert_awaited_once_with(agent, expected_updated_at=123.0)
    release.assert_not_awaited()
    empty.return_value = True
    await app.renew_parked_tmux_writers()
    release.assert_awaited_once_with(agent, expected_updated_at=123.0)
    assert agent not in app.parked_tmux_writers


def test_exact_shared_joplin_revision_requires_source_and_assigned_fork():
    handoff = {
        "status": "acknowledged", "expires_at": time.time() + 60,
        "target_operator_fork_id": "fork-record", "target_operator_agent_id": "operator-b",
        "source_agent_id": "operator-a", "source_operator_agent_id": "operator-a",
        "artifact_bundle": [{"kind": "joplin_note", "note_id": "note", "revision": "rev"}],
    }
    fork = {
        "fork_agent_id": "fork-a", "fork_codex_session_id": "retained-thread",
        "logical_operator_agent_id": "operator-b",
    }
    store = SimpleNamespace(
        get_operator_handoff=Mock(return_value=handoff),
        get_operator_fork=Mock(return_value=fork),
        get_agent=Mock(return_value={"agent_id": "operator-a"}),
    )
    body = {"id": "note", "parent_id": "project", "title": "Evidence", "revision": "rev"}
    joplin = SimpleNamespace(get_note_for_agent=Mock(return_value=body))
    identity = MessagingIdentity("fork-a", "retained-thread", "operator")
    assert read_handoff_note(store, joplin, identity, "handoff", "note")["note_link"].endswith("id=note")
    with pytest.raises(ValueError, match="outside this exact assigned fork"):
        read_handoff_note(store, joplin, MessagingIdentity("fork-a", "next-thread", "operator"), "handoff", "note")
    with pytest.raises(ValueError, match="exact revision"):
        read_handoff_note(store, joplin, identity, "handoff", "different-note")
    body["revision"] = "next"
    with pytest.raises(ValueError, match="revision changed"):
        read_handoff_note(store, joplin, identity, "handoff", "note")
    handoff["source_agent_id"] = "third-party"
    with pytest.raises(ValueError, match="proposing Operator"):
        read_handoff_note(store, joplin, identity, "handoff", "note")
    assert joplin.get_note_for_agent.call_count == 2
