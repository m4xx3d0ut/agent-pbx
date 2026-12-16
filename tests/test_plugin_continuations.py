from concurrent.futures import ThreadPoolExecutor
import asyncio
from dataclasses import asdict, replace
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx

import pytest

from agent_pbx.agent_plugins import contracts
from agent_pbx.agent_plugins.campaigns import CampaignGrant, CampaignTarget, PluginCampaigns
from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.operator import OperatorService
from agent_pbx.schemas import AgentRegisterRequest, CommandCreateRequest
from agent_pbx.agent_plugins.continuations import Continuations, Handoff, Thread


REPORTER = Thread("website-check", "website-thread")
KRONOS = Thread("kronos", "kronos-thread")
ROSIE = Thread("rosie", "rosie-thread")
ROOT_OP = Thread("root-op", "operator-thread")
APBX = Thread("fixture-apbx", "apbx-thread")
PLAN = Handoff(
    workflow_id="6cabb315-c05b-4191-921f-560465c07e28",
    plan_revision="a" * 64,
    run_id="website-review",
    check_step=0,
    reporter=REPORTER,
    sender=KRONOS,
    recipient=ROSIE,
    scope_id="5a53cd27-5ee4-4e46-b816-5e430aac4f69",
    predicate_field="update_required",
    expected=True,
    message="Review the pinned website evidence and propose the approved lab workflow.",
    expires_at=200,
)


def record(ledger, fields, *, reporter=REPORTER, now=110):
    return ledger.result(
        PLAN.workflow_id, reporter=reporter, run_id=PLAN.run_id,
        check_step=PLAN.check_step, evidence_id="check-receipt-42", fields=fields, now=now,
    )


def pbx_receipt(state, *, phase=None):
    return {
        "id": PLAN.message_id,
        "sender": KRONOS.agent,
        "recipient": ROSIE.agent,
        "scope_request_id": PLAN.scope_id,
        "state": state,
        "delivery_phase": phase or state,
    }


def test_exact_authentic_result_one_durable_claim_and_recovery(tmp_path):
    path = tmp_path / "continuations.sqlite"
    ledger = Continuations(path)
    assert ledger.arm(PLAN, now=100)["state"] == "waiting"
    with pytest.raises(contracts.ContractError, match="thread"):
        record(ledger, {"update_required": True}, reporter=Thread(REPORTER.agent, "superseded"))
    assert ledger.get(PLAN.workflow_id)["state"] == "waiting"
    assert record(ledger, {"update_required": True})["state"] == "ready"
    assert record(ledger, {"update_required": True})["message_id"] == PLAN.message_id
    with pytest.raises(contracts.ContractError, match="different"):
        record(ledger, {"update_required": False})
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: ledger.claim(PLAN.workflow_id, now=120), range(2)))
    claims = [claim for claim in results if claim is not None]
    assert len(claims) == 1
    assert claims[0]["message_id"] == PLAN.message_id
    assert claims[0]["evidence_id"] == "check-receipt-42"
    restarted = Continuations(path)
    restarted.recover(now=123)
    assert restarted.get(PLAN.workflow_id)["reason"] == "dispatch_outcome_unknown"
    assert restarted.claim(PLAN.workflow_id, now=124) is None
    with pytest.raises(contracts.ContractError, match="receipt"):
        restarted.readback(
            PLAN.workflow_id, pbx_receipt("delivered") | {"recipient": "wrong-recipient"},
            now=125,
        )
    assert restarted.readback(PLAN.workflow_id, pbx_receipt("delivered"), now=126)["state"] == "delivered"
    assert restarted.readback(
        PLAN.workflow_id, pbx_receipt("delivered", phase="acknowledged"), now=127,
    )["state"] == "acknowledged"
    assert restarted.readback(PLAN.workflow_id, pbx_receipt("pending"), now=128)["state"] == "acknowledged"


@pytest.mark.parametrize(("fields", "now", "state", "reason"), [
    ({"update_required": False}, 110, "skipped", "predicate_false"),
    ({"update_required": 1}, 110, "held", "predicate_unavailable"),
    ({}, 110, "held", "predicate_unavailable"),
    ({"update_required": True}, 200, "held", "grant_expired"),
])
def test_nonqualifying_results_have_no_send_authority(tmp_path, fields, now, state, reason):
    ledger = Continuations(tmp_path / "continuations.sqlite")
    ledger.arm(PLAN, now=100)
    outcome = record(ledger, fields, now=now)
    assert (outcome["state"], outcome["reason"]) == (state, reason)
    assert ledger.claim(PLAN.workflow_id, now=now) is None


def test_review_binding_and_deadline_checked_again_at_claim(tmp_path):
    ledger = Continuations(tmp_path / "continuations.sqlite")
    ledger.arm(PLAN, now=100)
    with pytest.raises(contracts.ContractError, match="different reviewed plan"):
        ledger.arm(replace(PLAN, message="Different operator intent"), now=101)
    record(ledger, {"update_required": True})
    assert ledger.claim(PLAN.workflow_id, now=200) is None
    assert ledger.get(PLAN.workflow_id)["reason"] == "grant_expired"


def test_managed_agent_descriptor_limits_workspace_and_command_authority():
    descriptor = {
        "api_version": contracts.MANAGED_AGENT_VERSION,
        "namespace": "kronos",
        "workspace_kind": "owner-local",
        "capabilities": ["schedule", "scoped_messaging", "campaign_handoff"],
        "commands": [{"name": "show", "view": "schedule", "description": "Open schedules"}],
    }
    assert contracts.managed_agent(descriptor) == descriptor
    with pytest.raises(contracts.ContractError, match="workspace"):
        contracts.managed_agent(descriptor | {"workspace_kind": "/srv/storage"})
    with pytest.raises(contracts.ContractError, match="command"):
        contracts.managed_agent(descriptor | {"commands": descriptor["commands"] * 2})


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("scheduled", [False, True])
async def test_loopback_owner_and_real_scoped_pbx_queue(tmp_path, monkeypatch, scheduled):
    if scheduled:
        pytest.importorskip("pbx_cron_scheduler")
        monkeypatch.setenv("AGENT_PBX_CRON_SCHEDULER_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_DM_SCOPE_REQUESTS", "1")
    monkeypatch.setenv("AGENT_PBX_DM_SCOPE_AGENTS", ",".join((KRONOS.agent, ROSIE.agent)))
    config = ServerConfig(
        db_path=tmp_path / "pbx.sqlite", token="fixture-controller",
        agent_plugins_enabled=True,
    )
    app = create_app(config, plugin_daemon_owner=True)
    for thread in (REPORTER, KRONOS, ROSIE, ROOT_OP, APBX):
        app.state.store.register_agent(AgentRegisterRequest(
            agent_id=thread.agent, project="fixture",
            agent_type="operator" if thread == ROOT_OP else "caller",
            metadata={"codex_session_id": thread.session, "pbx_mode": "report"},
        ))
    seen = []

    def transport(request):
        if request.source == "cron_scheduler":
            assert request.before_send()
            seen.append(request)
            return SimpleNamespace(public_dict=lambda: {
                "outcome": "delivered", "command_id": "fixture-check-command",
                "reason_code": "input_submitted", "input_phase": "submitted",
                "target_identity_sha256": "a" * 64,
            })
        from agent_pbx.terminal_delivery import IdleTargetDeliveryOutcome
        assert request.before_send()
        return SimpleNamespace(outcome=IdleTargetDeliveryOutcome.DELIVERED, reason_code="input_submitted")

    monkeypatch.setattr(app.state.operator_service.idle_target_delivery, "deliver", transport)
    work = []
    def direct_preflight(*args, **kwargs):
        return {"ok": True, "resolved_delivery": "tmux"}

    def direct_transport(service, *, target, message, expected_codex_session_id, before_send, **_kwargs):
        assert before_send()
        target_id = target["agent_id"]
        work.append((target_id, expected_codex_session_id, message))
        command = service.store.create_command(CommandCreateRequest(
            agent_id=target_id, kind="send_input", payload={"message": message},
        ))
        return command | {"status": "sent"}

    monkeypatch.setattr(OperatorService, "preflight_direct_caller_delivery", direct_preflight)
    monkeypatch.setattr(OperatorService, "_deliver_idle_target_command", direct_transport)
    control = {"Authorization": "Bearer fixture-controller"}
    protocol = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }
    plan = replace(PLAN, expires_at=int(time.time()) + 120)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8765",
    ) as client:
        async def credential(agent):
            response = await client.post(
                f"/v2/agents/{agent.agent}/messaging-credential",
                headers=control, json={"codex_session_id": agent.session},
            )
            assert response.status_code == 200
            return {"Authorization": "Bearer " + response.json()["token"]}

        async def call(name, actor, **arguments):
            response = await client.post("/mcp/", headers=actor | protocol, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert response.status_code == 200, response.text
            if response.headers["content-type"].startswith("application/json"):
                payload = response.json()
            else:
                payload = next(json.loads(x[6:]) for x in response.text.splitlines() if x.startswith("data: "))
            result = payload.get("result", payload.get("error", {}))
            if not result.get("isError") and "structuredContent" not in result and result.get("content"):
                return {**result, "structuredContent": json.loads(result["content"][0]["text"])}
            return result

        kronos, rosie, reporter = [await credential(thread) for thread in (KRONOS, ROSIE, REPORTER)]
        if scheduled:
            schedule_id = str(uuid4())
            proposal = (await call(
                "pbx_scheduler_request", kronos, request_id=schedule_id,
                plan={"title": "Check fixture", "timing": {"kind": "once", "after_seconds": 1},
                      "steps": [{"target": REPORTER.agent, "prompt": "Check the reviewed fixture."}]},
            ))["structuredContent"]
            url = "/v1/scheduler/schedules/" + schedule_id
            approved = await client.post(url + "/decision", headers=control, json={
                "decision_id": str(uuid4()), "revision": 1, "plan_sha": proposal["digest"],
                "action": "approve", "value": {"mode": "once"},
            })
            assert approved.status_code == 200, approved.text
            for _ in range(40):
                runs = (await client.get(url, headers=control)).json()["runs"]
                if runs and runs[0]["state"] == "awaiting_report":
                    break
                await asyncio.sleep(0.1)
            assert runs and runs[0]["state"] == "awaiting_report"
            assert len(seen) == 1 and seen[0].expected_codex_session_id == REPORTER.session
            plan = replace(plan, run_id=runs[0]["id"], plan_revision=proposal["digest"], source="scheduler")
        armed = await client.post("/v1/plugins/continuations", headers=control, json=asdict(plan))
        assert armed.status_code == 200, armed.text
        assert armed.json()["message_id"] == plan.message_id
        assert (await client.post(
            "/v1/plugins/continuations", headers=kronos, json=asdict(plan),
        )).status_code == 403

        report = dict(
            workflow_id=plan.workflow_id, run_id=plan.run_id, check_step=plan.check_step,
            evidence_id="fixture-receipt", fields={"update_required": True},
        )
        assert (await call("pbx_plugin_record_check", rosie, **report))["isError"]
        assert (await call("pbx_plugin_record_check", control, **report))["isError"]
        if scheduled:
            assert (await call("pbx_plugin_record_check", reporter, **report))["isError"]
            arguments = {
                "run_id": plan.run_id, "step": 0, "success": True, "summary": "Review needed",
                "workflow_id": plan.workflow_id, "check_fields": {"update_required": True},
            }
            terminal = (await call("pbx_scheduler_report", reporter, **arguments))["structuredContent"]
            assert terminal["continuation"]["state"] == "ready"
            assert (await call("pbx_scheduler_report", reporter, **arguments))["structuredContent"] == terminal
            run = (await client.get(url, headers=control)).json()["runs"][0]
            assert run["state"] == "complete" and run["receipts"][0]["report"]["check"] == terminal["check"]
        else:
            assert (await call("pbx_plugin_record_check", reporter, **report))["structuredContent"]["state"] == "ready"
        workflow = {"workflow_id": plan.workflow_id}
        assert (await call("pbx_plugin_dispatch_handoff", rosie, **workflow))["isError"]
        assert (await call("pbx_plugin_dispatch_handoff", kronos, **workflow))["isError"]

        requested = await call(
            "pbx_message_scope_request", kronos, request_id=plan.scope_id, message_id=plan.message_id,
            recipient_id=ROSIE.agent, reason="One reviewed fixture handoff",
        )
        assert requested["structuredContent"]["state"] == "pending"
        reviewed = await client.post(
            f"/v2/messages/scopes/{plan.scope_id}/decision", headers=control, json={"decision": "once"},
        )
        assert reviewed.status_code == 200
        submitted = (await call("pbx_plugin_dispatch_handoff", kronos, **workflow))["structuredContent"]
        assert submitted["state"] == "pending"
        assert submitted["receipt"]["recipient"] == ROSIE.agent
        replay = (await call("pbx_plugin_dispatch_handoff", kronos, **workflow))["structuredContent"]
        assert replay["message_id"] == submitted["message_id"]
        grant = CampaignGrant(
            workflow_id=plan.workflow_id, requester=ROSIE, operator=ROOT_OP,
            title="Update review site", objective="Prepare a private preview",
            criteria=["Review fixture digest"], targets=[
                CampaignTarget(APBX, "Implement", "Prepare the fixture change.", ["Pinned bytes"]),
                CampaignTarget(REPORTER, "Verify", "Verify the fixture change.", ["Preview result"]),
            ], expires_at=int(time.time()) + 120,
        )
        assert (await client.post(
            "/v1/plugins/campaign-grants", headers=rosie, json=asdict(grant),
        )).status_code == 403
        armed_campaign = await client.post(
            "/v1/plugins/campaign-grants", headers=control, json=asdict(grant),
        )
        assert armed_campaign.status_code == 200, armed_campaign.text
        assert (await call("pbx_plugin_start_campaign", rosie, **workflow))["isError"]
        assert (await call("pbx_plugin_start_campaign", kronos, **workflow))["isError"]
        assert work == []
        for _ in range(35):
            current = (await call("pbx_message_status", rosie, message_id=plan.message_id))["structuredContent"]
            if current["state"] == "delivered":
                break
            await asyncio.sleep(0.10)
        assert current["state"] == "delivered"
        assert not (await call("pbx_message_acknowledge", rosie, message_id=plan.message_id)).get("isError")
        if scheduled:
            revoked = await client.post(
                "/v1/plugins/campaign-grants/" + plan.workflow_id + "/revoke", headers=control,
            )
            assert revoked.status_code == 200 and revoked.json()["state"] == "revoked"
            assert (await call("pbx_plugin_start_campaign", rosie, **workflow))["isError"]
            assert not work
        else:
            started = (await call("pbx_plugin_start_campaign", rosie, **workflow))["structuredContent"]
            assert started["state"] == "campaign_recorded"
            assert started["campaign_id"] == grant.campaign_id
            assert len(started["assignments"]) == 2
            campaigns = PluginCampaigns(app.state.agent_plugins.continuations, SimpleNamespace(store=app.state.store))
            review, = campaigns.acceptance(ROSIE.agent, ROSIE.session)
            assert review["owner"] == ROOT_OP.agent
            assert {row["checkpoint"]: row["criteria"] for row in review["checkpoints"]} == {
                "Implement": ["Pinned bytes"], "Verify": ["Preview result"],
            }
            assert all(row["accepted_evidence"] is None and row["remaining"] for row in review["checkpoints"])
            assert campaigns.acceptance(ROSIE.agent, KRONOS.session) == []
            assert {(target, session) for target, session, _ in work} == {
                (APBX.agent, APBX.session), (REPORTER.agent, REPORTER.session),
            }
            assert (await call("pbx_plugin_start_campaign", rosie, **workflow))["structuredContent"] == started
            assert len(work) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(76, 25), (144, 44)])
async def test_kronos_schedule_review_and_actions_fit(size):
    from textual.app import App
    from textual.widgets import Button, Select, Static, TextArea

    from agent_pbx.ui.screens.scheduler import SchedulerScreen

    details = {
        "id": "fixture-schedule", "owner": {"agent_id": "fixture-kronos"},
        "revision": 1, "digest": "a" * 64, "state": "proposed", "grant": None,
        "preview_utc": [100], "runs": [],
        "plan": {"title": "Check preview", "timing": {
            "kind": "once", "start": 100, "end": None, "count": 1,
            "missed": "skip", "grace": 300, "timezone": "UTC", "fold": "first",
            "interval": None, "cron": None,
        }, "steps": [
            {"target": {"agent_id": "website-check"}, "action": "prompt",
             "timeout": 90, "prompt": "Review the pinned fixture evidence."},
        ]},
    }
    calls = []

    async def request(method, path, payload=None):
        calls.append((method, path, payload))
        return details

    async with App().run_test(size=size) as pilot:
        screen = SchedulerScreen(request, {"schedules": [{
            "id": details["id"], "owner_id": "fixture-kronos", "state": "proposed",
        }]})
        await pilot.app.push_screen(screen)
        await screen.reload(details["id"])
        await pilot.pause()
        assert "Check preview" in str(screen.query_one("#cron-review", Static)._content)
        assert screen.query_one("#cron-history", TextArea).text == "[]"
        screen.query_one("#cron-action", Select).value = "once"
        approve = screen.query_one("#cron-apply", Button)
        assert approve.region.bottom <= size[1]
        await pilot.click("#cron-apply")
        await pilot.pause()
        assert str(approve.label) == "Confirm action"
        assert all(method == "GET" for method, _, _ in calls)
        await pilot.pause(0.35)
        await pilot.click("#cron-apply")
        await pilot.pause()
        assert [body["action"] for method, _, body in calls if method == "POST"] == ["approve"]
