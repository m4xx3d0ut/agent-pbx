import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from textual.app import App
from textual.widgets import Button

from agent_pbx.agent_messaging import MessagingIdentity
from agent_pbx.agent_plugins.coordinator_tracks import (
    CheckpointAcceptance, CoordinatorTracks, Progress, TrackDecision, TrackWake, WorkSet,
)
from agent_pbx.agent_plugins.repository import PluginConflict
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store
from agent_pbx.terminal_delivery import IdleTargetDeliveryOutcome
from agent_pbx.ui.screens.coordinator import CoordinatorScreen


def test_public_coordinator_draft_review_and_exact_assignee(tmp_path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    director = MessagingIdentity("codex-plugin-apbx", str(uuid4()), "caller", "fixture-director")
    assignee = MessagingIdentity("fixture-author", str(uuid4()), "caller", "fixture-assignee")
    for actor in (director, assignee):
        store.register_agent(AgentRegisterRequest(
            agent_id=actor.agent_id, project="fixture", metadata={"codex_session_id": actor.session_id},
        ))
    admitted = False
    tracks = CoordinatorTracks(store, director.agent_id, lambda: admitted)
    tracks.initialize()
    draft_arg = WorkSet.model_validate({
        "workset_id": str(uuid4()), "title": "Portable setup",
        "tracks": [{"key": "setup", "title": "Review example setup", "objective": "Verify site",
                    "checkpoints": [{"key": "preflight", "assignee": assignee.agent_id,
                                     "title": "Verify revisions", "criteria": ["Matching revision"],
                                     "next_action": "Read the exact source receipt"}]}],
    })
    with pytest.raises(PluginConflict):
        tracks.propose(director, draft_arg)
    admitted = True
    row, = tracks.propose(director, draft_arg)["tracks"]
    campaign, plan = row["campaign_id"], row["plan_revision"]
    assert tracks.status(assignee)["tracks"] == []
    assert not store.get_operator_campaign(campaign)
    tracks.decision(director.session_id, campaign, TrackDecision(plan_revision=plan, action="approve"), "owner")
    update = Progress(update_id=str(uuid4()), plan_revision=plan,
                      expected_revision=0, state="ready", evidence="Matching release verified")
    with pytest.raises(PluginConflict):
        tracks.progress(director, campaign, "preflight", update)
    tracks.progress(assignee, campaign, "preflight", update)
    request = CheckpointAcceptance(plan_revision=plan, expected_revision=1)
    result = tracks.accept(director.session_id, campaign, "preflight", request, "owner")
    assert result["state"] == "accepted" and result["evidence"] == ""
    assert tracks.accept(director.session_id, campaign, "preflight", request, "owner") == result


def test_saved_wake_survives_restart_and_preserves_legacy_approval(tmp_path):
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    director = MessagingIdentity("codex-plugin-apbx", str(uuid4()), "caller", "fixture-director")
    store.register_agent(AgentRegisterRequest(
        agent_id=director.agent_id, project="fixture", metadata={"codex_session_id": director.session_id},
    ))
    tracks = CoordinatorTracks(store, director.agent_id, lambda: True,
                               tool_readback=lambda *_: {"state": "ready", "missing": []})
    tracks.initialize()
    plan = WorkSet.model_validate({
        "workset_id": str(uuid4()), "title": "Confirm wake recovery",
        "tracks": [{"key": "wake", "title": "Read one receipt", "objective": "Verify wake delivery",
                    "checkpoints": [{"key": "proof", "assignee": director.agent_id, "title": "Read status",
                                     "criteria": ["Exact receipt"], "next_action": "Read the receipt"}]}],
    })

    def approve(workset):
        row, = tracks.propose(director, workset)["tracks"]
        return tracks.decision(director.session_id, row["campaign_id"],
                               TrackDecision(plan_revision=row["plan_revision"], action="approve"), "owner")

    legacy = approve(plan)
    with store.connect() as connection:
        connection.execute("DROP TABLE coordinator_track_wake_intents")
    tracks.initialize()
    current = approve(plan.model_copy(update={"workset_id": str(uuid4())}))
    assert current["wake"]["state"] == "awaiting_close"

    commands = []

    def deliver(request):
        assert request.before_send()
        assert request.expected_codex_session_id == director.session_id
        assert request.payload["tracks"][0]["campaign_id"] == current["campaign_id"]
        commands.append(request.request_id)
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.DELIVERED,
                               reason_code="input_prompt_delivered", command_id=str(uuid4()))

    delivery = SimpleNamespace(deliver=deliver)
    tracks = CoordinatorTracks(store, director.agent_id, lambda: True, tool_readback=tracks.tool_readback)
    tracks.initialize()
    close = TrackWake(resume_pending=True)
    tracks.retry_wakes(delivery)
    assert tracks.wake(director.session_id, "another-owner", close, delivery)["outcome"] == "none_ready"
    assert commands == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: tracks.wake(director.session_id, "owner", close, delivery), range(2)))
    sent, = [result for result in outcomes if result["outcome"] == "delivered"]
    assert commands == [sent["request_id"]]
    rows = {row["campaign_id"]: row for row in tracks.status(director)["tracks"]}
    assert rows[legacy["campaign_id"]]["wake"] is None
    wake = rows[current["campaign_id"]]["wake"]
    assert (wake["target_thread"], wake["command_id"]) == (director.session_id, sent["command_id"])


@pytest.mark.parametrize("close_action", ["escape", "pop"])
def test_ui_track_approval_uses_exact_visible_revision_and_blank_note(close_action):
    track = {"campaign_id": str(uuid4()), "plan_revision": "b" * 64, "state": "proposed",
             "workset_title": "Demo", "title": "One track", "owner": "APBX", "objective": "Verify proposal",
             "mutable": True, "checkpoints": []}
    requests = []

    async def request(method, path, body=None):
        requests.append((method, path, body))
        if method == "GET":
            return {"tracks": [track | {"state": "active"}]}
        if path == "/works/wake":
            return {"outcome": "delivered", "tracks": [track]}
        return track | {"state": "active"}

    class Fixture(App):
        async def on_mount(self):
            await self.push_screen(CoordinatorScreen("APBX", "/works", [track], request))

    async def run():
        async with Fixture().run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            assert not pilot.app.screen.query_one("#coordinator-decision", Button).disabled
            await pilot.click("#coordinator-decision")
            await pilot.pause()
            assert all(path != "/works/wake" for _, path, _ in requests)
            if close_action == "escape":
                await pilot.press("escape")
            else:
                await pilot.app.pop_screen()
            await pilot.pause()
    asyncio.run(run())
    assert requests[0] == ("POST", f"/works/{track['campaign_id']}/decision",
                           {"plan_revision": track["plan_revision"], "action": "approve"})
    assert requests[-1] == ("POST", "/works/wake", {"resume_pending": True})


def test_catalog_coordinator_routes_default_off_and_require_exact_owner(tmp_path, monkeypatch):
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from agent_pbx.agent_messaging import AgentMessagingService
    from agent_pbx.agent_plugins.campaigns import PluginCampaigns
    from agent_pbx.agent_plugins.catalog_routes import register_catalog_routes
    from agent_pbx.agent_plugins.routes import require_local_owner
    from agent_pbx.auth import require_global_controller

    db = tmp_path / "pbx.sqlite"
    store = Store(db)
    store.init()
    director = "codex-plugin-apbx"
    thread = str(uuid4())
    store.register_agent(AgentRegisterRequest(
        agent_id=director, project="fixture", metadata={"codex_session_id": thread},
    ))
    messaging = AgentMessagingService(store, tmp_path / "dms.sqlite", orchestrator="", audience="local")
    ledger = SimpleNamespace(db=SimpleNamespace(managed=store.connect))
    monkeypatch.delenv("AGENT_PBX_COORDINATOR_AGENT", raising=False)
    legacy = PluginCampaigns(ledger, messaging)
    assert legacy.tracks is None
    monkeypatch.setenv("AGENT_PBX_COORDINATOR_AGENT", director)
    campaigns = PluginCampaigns(ledger, messaging)
    seats = SimpleNamespace(list=lambda: [{"namespace": "apbx", "agent_id": director,
                                          "codex_session_id": thread, "capabilities": ["campaign_handoff"]}])
    service = SimpleNamespace(repository=SimpleNamespace(db=SimpleNamespace(path=db)))
    app = FastAPI()
    register_catalog_routes(app, service, seats, campaigns)
    app.dependency_overrides[require_local_owner] = lambda: None

    def controller(request: Request):
        if request.headers.get("x-fixture-owner") != "yes":
            raise HTTPException(401)
        return SimpleNamespace(token_id="fixture-controller")

    app.dependency_overrides[require_global_controller] = controller
    with TestClient(app) as client:
        endpoint = "/v1/catalogs/plugin/seats/apbx/worksets"
        assert client.get(endpoint).status_code == 401
        headers = {"x-fixture-owner": "yes"}
        assert client.get(endpoint, headers=headers).status_code == 404
        campaigns.coordinator_allowed = lambda agent, session: (agent, session) == (director, thread)
        assert client.get(endpoint, headers=headers).json() == {"tracks": []}
        assert client.get(endpoint.replace("/apbx/", "/other/"), headers=headers).status_code == 404
