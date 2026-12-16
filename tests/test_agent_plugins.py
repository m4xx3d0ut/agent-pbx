from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import pytest

from agent_pbx.agent_plugins import contracts
from agent_pbx.agent_plugins.cron import Cron
from agent_pbx.agent_plugins.packages import inspect_wheel
from agent_pbx.agent_plugins.repository import PluginConflict
from agent_pbx.agent_plugins.runner import RunnerQualification, WorkerResult
from agent_pbx.agent_plugins.service import PluginService
from agent_pbx.store import Store

ARTIFACT = "a" * 64
PROVIDER = "pbx.project.workerbee_catalog_summary"
NOW = 1_800_000_000
WHEEL = "pbx_probe-0.1.0-py3-none-any.whl"
MANIFEST = {
    "api_version": contracts.MANIFEST_VERSION, "plugin_id": "test.probe",
    "display": {"name": "Probe", "badge": "TEST", "accent": "#267E79"},
    "requested_capabilities": [PROVIDER],
    "config_schema": {"type": "object", "additionalProperties": False},
}


def wheel_data(*, manifest=MANIFEST, extra=None):
    dist = "pbx_probe-0.1.0.dist-info"
    files = {
        "pbx_probe/__init__.py": b"raise AssertionError('wheel inspection must not import this file')",
        "pbx_probe/agent-pbx-plugin.json": contracts.encode(manifest),
        f"{dist}/METADATA": b"Name: pbx-probe\nVersion: 0.1.0\n",
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist}/entry_points.txt": b"[agent_pbx.agent_plugins.v1]\ntest.probe = pbx_probe:run\n",
        **(extra or {}),
    }
    record = "".join(
        f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')},{len(raw)}\n"
        for path, raw in files.items()
    )
    files[f"{dist}/RECORD"] = f"{record}{dist}/RECORD,,\n".encode()
    data = io.BytesIO()
    with ZipFile(data, "w") as wheel:
        for path, raw in files.items():
            wheel.writestr(path, raw)
    return data.getvalue()


def provenance(origin="reviewed-fixture"):
    return {
        "kind": "wheel", "origin": origin, "source_sha256": "b" * 64,
        "executor_sha256": ARTIFACT, "dependency_sha256": "c" * 64,
    }


class InertRunner:
    def __init__(self, *, status="success", cleanup="reaped-fixture", eligible=True):
        self.status, self.cleanup, self.eligible = status, cleanup, eligible
        self.calls = []

    def qualification(self):
        return RunnerQualification(ARTIFACT, True, True, True, True, True, True, NOW + 1000) if self.eligible else None

    def execute(self, supervisor, wheel, receipt, request, timeout_seconds):
        self.calls.append((supervisor, receipt, contracts.request(contracts.decode(request)), timeout_seconds))
        return WorkerResult(self.status, contracts.encode({
            "api_version": contracts.RESULT_VERSION, "level": "warning", "summary": "Fixture alert",
            "alert_key": "probe-warning",
        }), self.cleanup)

    def reconcile(self, supervisor):
        return self.cleanup


def prepared(tmp_path: Path, runner=None, clock=lambda: NOW, providers=None):
    database = tmp_path / "pbx.sqlite"
    Store(database).init()
    service = PluginService(database, enabled=True, runner=runner, clock=clock, providers=providers)
    path = tmp_path / WHEEL
    path.write_bytes(wheel_data())
    artifact = service.stage_wheel(path, provenance())
    repo = service.repository
    repo.activate("test.probe", artifact, expected=None, reviewed_capabilities=[PROVIDER], now=NOW)
    repo.configure("plugin-probe", "test.probe", "project-fixture", {}, now=NOW)
    repo.grant("plugin-probe", "project-fixture", artifact, [PROVIDER], now=NOW)
    repo.set_schedule("plugin-probe", "*/5 * * * *", now=NOW)
    repo.set_paused("plugin-probe", False, now=NOW)
    return service, artifact


def test_stock_runner_uses_private_plugin_root_below_shared_daemon_state(tmp_path):
    from agent_pbx.cli import _stock_plugin_scratch

    shared = tmp_path / "shared"
    shared.mkdir(mode=0o775)
    shared.chmod(0o775)
    db = shared / "agent-pbx.sqlite"
    scratch = _stock_plugin_scratch(db)
    assert scratch == shared / "agent-pbx.sqlite.agent-plugins" / "scopes"
    assert scratch.parent.stat().st_mode & 0o777 == 0o700
    legacy = shared / ".agent-pbx.sqlite.plugin-scopes"
    legacy.mkdir(mode=0o700)
    assert _stock_plugin_scratch(db) == legacy


def test_wheel_validates_without_import_and_rejects_unsigned_record_and_paths():
    receipt = inspect_wheel(wheel_data(), WHEEL)
    assert receipt.entry_point == "pbx_probe:run"
    with pytest.raises(contracts.ContractError):
        inspect_wheel(wheel_data(extra={"../sitecustomize.py": b"unsafe"}), WHEEL)
    with pytest.raises(contracts.ContractError):
        inspect_wheel(wheel_data(extra={"plugin.pth": b"unsafe"}), WHEEL)
    with pytest.raises(contracts.ContractError):
        inspect_wheel(wheel_data(manifest={**MANIFEST, "requires_pbx": "unimplemented"}), WHEEL)


def test_bounded_json_schema_and_result_validation():
    with pytest.raises(contracts.ContractError):
        contracts.decode(b'{"x":1,"x":2}')
    with pytest.raises(contracts.ContractError):
        contracts.manifest({**MANIFEST, "config_schema": {"$ref": "https://invalid.example/"}})
    with pytest.raises(contracts.ContractError):
        contracts.result({"api_version": contracts.RESULT_VERSION, "level": "ok", "summary": "\x1bunsafe"})


@pytest.mark.parametrize("expression", [
    "@reboot", "0 0 30 2 *", "* * * * * echo", "* */0 * * *", "* * * * 8",
])
def test_cron_rejects_unsupported(expression):
    with pytest.raises(contracts.ContractError):
        Cron.parse(expression)


def test_cron_or_and_utc_preview():
    from datetime import datetime, timezone

    def ts(day):
        return int(datetime(2026, 12, day, tzinfo=timezone.utc).timestamp())

    parser = Cron.parse("0 0 3 12 0")
    assert parser.preview(ts(1))[:3] == [ts(3), ts(6), ts(13)]
    assert parser.previous(ts(8)) == ts(6)
    assert Cron.parse("0 0 3 12 7").preview(ts(1)) == parser.preview(ts(1))


def test_downtime_rollback_and_manual_idempotency(tmp_path):
    service, _ = prepared(tmp_path)
    repo = service.repository
    one = repo.manual("plugin-probe", "request-1", now=NOW)
    assert repo.manual("plugin-probe", "request-1", now=NOW + 1) == one
    assert repo.tick(NOW + 3600) == 1
    assert repo.tick(NOW + 3600) == repo.tick(NOW + 600) == 0
    schedule = [item for item in repo.history("plugin-probe") if item["trigger"] == "schedule"]
    assert len(schedule) == 1 and schedule[0]["due"] == NOW + 3600
    assert schedule[0]["coalesced_from"] == NOW + 300
    repo.set_paused("plugin-probe", True, now=NOW + 3601)
    assert repo.claim(NOW + 3602) is None
    assert repo.tick(NOW + 3900) == 1
    assert any(item["reason"] == "disabled" for item in repo.history("plugin-probe"))


def test_claim_race_and_interrupted_start_are_fenced(tmp_path):
    service, _ = prepared(tmp_path)
    repo = service.repository
    first = repo.manual("plugin-probe", "key-1", now=NOW)
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(repo.claim, (NOW, NOW)))
    claimed = [row for row in outcomes if row is not None]
    assert len(claimed) == 1 and claimed[0]["id"] == first
    old = claimed[0]
    repo.recover(NOW + 1)
    fresh = repo.claim(NOW + 1)
    assert fresh["id"] == first and fresh["claim"] != old["claim"]
    assert not repo.start(first, old["claim"], "wrong", NOW + 1)
    assert repo.start(first, fresh["claim"], "owned-fixture", NOW + 1)
    second = repo.manual("plugin-probe", "key-2", now=NOW + 2)
    repo.recover(NOW + 2)
    assert not repo.finish(first, fresh["claim"], "success", now=NOW + 2, cleanup="late")
    assert repo.claim(NOW + 3) is None
    assert not repo.reconciled(first, "wrong", "receipt", NOW + 3)
    assert repo.reconciled(first, "owned-fixture", "receipt", NOW + 3)
    assert repo.claim(NOW + 3)["id"] == second


@pytest.mark.parametrize("status,cleanup,expected", [
    ("success", "fixture-reaped", "success"),
    ("timeout", "fixture-reaped", "timeout"),
    ("exit_nonzero", "fixture-reaped", "failed"),
    ("success", None, "interrupted"),
])
@pytest.mark.asyncio
async def test_controller_uses_exact_inputs_and_records_faults(tmp_path, status, cleanup, expected):
    runner = InertRunner(status=status, cleanup=cleanup)
    service, _ = prepared(tmp_path, runner=runner, providers={
        PROVIDER: lambda project: {
            "project_id": project, "observed_at": NOW, "tool_count": 45, "ignored": "omitted",
        },
    })
    repo = service.repository
    repo.manual("plugin-probe", "run-1", now=NOW)
    with pytest.raises(PluginConflict, match="daemon owner"):
        service.step()
    async with service.lifespan(daemon_owner=True):
        assert service.step()
        with pytest.raises(PluginConflict, match="already has a daemon owner"):
            async with service.lifespan(daemon_owner=True):
                pytest.fail("competing scheduler admitted")
    assert len(runner.calls) == 1
    assert runner.calls[0][2]["inputs"] == {PROVIDER: {"tool_count": 45, "observed_at": NOW}}
    assert repo.history("plugin-probe")[0]["state"] == expected


@pytest.mark.parametrize("gate", ["no_runner", "wrong_project", "stale_input"])
@pytest.mark.asyncio
async def test_unavailable_boundary_blocks_before_worker_admission(tmp_path, gate):
    runner = InertRunner(eligible=gate != "no_runner")
    service, _ = prepared(tmp_path, runner=runner, providers={
        PROVIDER: lambda project: {
            "project_id": "different" if gate == "wrong_project" else project,
            "observed_at": NOW - 301 if gate == "stale_input" else NOW, "tool_count": 45,
        },
    })
    service.repository.manual("plugin-probe", "blocked", now=NOW)
    async with service.lifespan(daemon_owner=True):
        assert service.step()
    assert runner.calls == []
    assert service.repository.history("plugin-probe")[0]["state"] == "blocked"


def test_exact_upgrade_and_rollback_revalidate_grants(tmp_path):
    service, initial = prepared(tmp_path)
    repo = service.repository
    path = tmp_path / WHEEL
    path.write_bytes(wheel_data(manifest={**MANIFEST, "display": {**MANIFEST["display"], "name": "v2"}}))
    with pytest.raises(PluginConflict, match="origin changed"):
        service.stage_wheel(path, provenance("unknown-owner"))
    revised = service.stage_wheel(path, provenance())
    with pytest.raises(PluginConflict, match="identity changed"):
        repo.activate("test.probe", revised, expected=None, reviewed_capabilities=[PROVIDER], now=NOW)
    repo.activate("test.probe", revised, expected=initial, reviewed_capabilities=[PROVIDER], now=NOW)
    assert repo.instance_list()[0]["paused"]
    with pytest.raises(PluginConflict, match="exact active revision"):
        repo.set_paused("plugin-probe", False, now=NOW)
    repo.activate("test.probe", initial, expected=revised, reviewed_capabilities=[PROVIDER], now=NOW)
    assert repo.instance_list()[0]["active_digest"] == initial
    with Store(repo.db.path).connect() as conn:
        body = [json.loads(row[0]) for row in conn.execute("SELECT payload_json FROM events")]
    assert not any("config" in event or "inputs" in event for event in body)


@pytest.mark.asyncio
async def test_opt_in_routes_stage_review_run_and_keep_agent_type_contract(tmp_path):
    import httpx

    from agent_pbx.api import create_app
    from agent_pbx.config import ServerConfig

    plain = create_app(ServerConfig(db_path=tmp_path / "default.sqlite", token="synthetic"))
    assert "/v1/plugin-agents" not in plain.openapi()["paths"]
    runner = InertRunner()
    daemon = create_app(
        ServerConfig(db_path=tmp_path / "candidate.sqlite", token="synthetic", agent_plugins_enabled=True),
        plugin_runner=runner, plugin_inputs={
            PROVIDER: lambda project: {"project_id": project, "observed_at": NOW, "tool_count": 41},
        },
    )
    controller = daemon.state.agent_plugins
    controller.clock = lambda: NOW
    headers = {"Authorization": "Bearer synthetic"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=daemon, client=("127.0.0.1", 1)),
        base_url="http://127.0.0.1",
    ) as client:
        assert (await client.get("/v1/plugin-agents")).status_code == 401
        barred = await client.get("/v1/plugin-agents", headers={**headers, "X-Forwarded-For": "192.0.2.1"})
        assert barred.status_code == 403
        client.headers.update(headers)
        staged = await client.post("/v1/plugins/stage", json={
            "filename": WHEEL, "wheel": base64.b64encode(wheel_data()).decode(),
            "provenance": provenance(),
        })
        assert staged.status_code == 200, staged.json()
        artifact = staged.json()["artifact"]
        approve = {
            "plugin_id": "test.probe", "artifact": artifact, "expected": None,
            "reviewed_capabilities": [PROVIDER],
        }
        assert (await client.post("/v1/plugins/activate", json=approve)).status_code == 200
        assert (await client.post("/v1/plugin-agents", json={
            "instance_id": "plugin-probe", "plugin_id": "test.probe", "project": "project-fixture",
            "config": {},
        })).status_code == 200
        base = "/v1/plugin-agents/plugin-probe"
        assert (await client.post(base + "/grant", json={
            "project": "project-fixture", "artifact": artifact, "providers": [PROVIDER],
        })).status_code == 200
        assert (await client.post(base + "/pause", json={"paused": False})).status_code == 200
        run = await client.post(base + "/runs", json={"request_id": "review-once"})
        assert run.status_code == 200
        assert (await client.post(base + "/runs", json={"request_id": "review-once"})).json() == run.json()
        assert runner.calls == []
        async with controller.lifespan(daemon_owner=True):
            controller.step()
        assert len(runner.calls) == 1
        read = (await client.get("/v1/plugin-agents")).json()
        assert read["instances"][0]["type"] == "Plugin"
        assert read["alerts"][0]["run_id"] == run.json()["run_id"]
        assert (await client.get("/v1/plugin-agents?project=elsewhere")).json() == {"instances": [], "alerts": []}
        assert (await client.get("/v1/agents")).json() == []
        assert (await client.post("/v1/agents/register", json={
            "agent_id": "plugin-probe", "project": "project-fixture",
        })).status_code == 409
        alert = base + "/alerts/probe-warning"
        assert (await client.post(alert, json={"run_id": "different", "acknowledge": True})).status_code == 409
        assert (await client.post(alert, json={**run.json(), "acknowledge": True})).status_code == 200
        assert (await client.get("/v1/plugin-agents")).json()["alerts"] == []


@pytest.mark.asyncio
async def test_owner_lock_and_lifespan_leave_disabled_apps_passive(tmp_path):
    service, _ = prepared(tmp_path)
    other = PluginService(service.repository.db.path, enabled=True, clock=lambda: NOW)
    async with service.lifespan(daemon_owner=False):
        assert not service.posture()["controller"]
    async with service.lifespan(daemon_owner=True):
        assert service.posture()["controller"]
        with pytest.raises(PluginConflict, match="already has a daemon owner"):
            async with other.lifespan(daemon_owner=True):
                pytest.fail("second daemon entered owner gate")
    assert not service.posture()["controller"]


@pytest.mark.parametrize("phase", ["recovery", "shutdown"])
@pytest.mark.asyncio
async def test_cancelled_lifespan_holds_owner_until_work_settles(tmp_path, monkeypatch, phase):
    database = tmp_path / "pbx.sqlite"
    Store(database).init()
    service = PluginService(database, enabled=True, clock=lambda: NOW)
    other = PluginService(database, enabled=True, clock=lambda: NOW)
    loop = asyncio.get_running_loop()
    work_started = asyncio.Event()
    leaving = asyncio.Event()
    release_work = Event()
    step_called = Event()

    def gated_work():
        loop.call_soon_threadsafe(work_started.set)
        assert release_work.wait(10), "test did not release owned work"

    def step():
        step_called.set()
        if phase == "shutdown":
            gated_work()

    monkeypatch.setattr(service, "step", step)
    if phase == "recovery":
        monkeypatch.setattr(service.repository, "recover", lambda _now: gated_work())

    async def own_scheduler():
        async with service.lifespan(daemon_owner=True):
            if phase == "shutdown":
                await work_started.wait()
            leaving.set()

    owner = asyncio.create_task(own_scheduler())
    try:
        await asyncio.wait_for(work_started.wait(), 5)
        if phase == "shutdown":
            await asyncio.wait_for(leaving.wait(), 5)
        assert leaving.is_set() == (phase == "shutdown")
        for _ in range(2):
            assert owner.cancel()
            await asyncio.sleep(0)
            with pytest.raises(PluginConflict, match="already has a daemon owner"):
                async with other.lifespan(daemon_owner=True):
                    pytest.fail("competing daemon acquired the lock while work was in flight")
            assert not owner.done()
            assert service.posture()["controller"] == (phase == "shutdown")
        release_work.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(owner), 5)
        assert owner.cancelled()
        assert not service.posture()["controller"]
        assert leaving.is_set() == step_called.is_set() == (phase == "shutdown")
        async with other.lifespan(daemon_owner=True):
            assert other.posture()["controller"]
    finally:
        release_work.set()
        await asyncio.gather(owner, return_exceptions=True)


def test_dirty_local_source_exact_hash_and_unqualified_builder(tmp_path):
    from agent_pbx.agent_plugins.sources import local_snapshot

    allowed = tmp_path / "source"
    allowed.mkdir()
    leaf = allowed / "manifest.json"
    leaf.write_bytes(b"one")
    first = local_snapshot(allowed, allowed, "origin")
    leaf.write_bytes(b"intended local edit")
    second = local_snapshot(allowed, allowed, "origin")
    assert first.sha256 != second.sha256
    assert local_snapshot(allowed, allowed, "origin") == second
    service, _ = prepared(tmp_path)
    with pytest.raises(PluginConflict, match="qualified source staging is unavailable"):
        service.stage_source(
            str(allowed), origin="origin", reviewed_source_sha256=second.sha256,
            executor_sha256=ARTIFACT, dependency_sha256="f" * 64,
        )
    (allowed / "escape.py").symlink_to(leaf)
    with pytest.raises((contracts.ContractError, OSError)):
        local_snapshot(allowed, allowed, "origin")


def test_source_supervisor_exact_local_git_and_https_commit_contract(tmp_path, monkeypatch):
    import io
    import tarfile

    from agent_pbx.agent_plugins import sources

    allowed = tmp_path / "source"
    allowed.mkdir()
    leaf = allowed / "setup.cfg"
    leaf.write_text("fixture")
    base = sources.local_snapshot(allowed, allowed, "reviewed-local")

    class InertBuilder(InertRunner):
        def build(self, snapshot, dependency_sha256):
            self.calls.append((snapshot, dependency_sha256))
            return WHEEL, wheel_data()

        def fetch_https_git(self, repository, ref):
            assert repository == "https://example.invalid/test.git" and ref == "reviewed"
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w") as archive:
                file = tarfile.TarInfo("setup.cfg")
                file.size = len(b"fixture")
                file.mode = 0o644
                archive.addfile(file, io.BytesIO(b"fixture"))
            return data.getvalue(), "a" * 40

    builder = InertBuilder()
    service, _ = prepared(tmp_path)
    service.source_root = allowed
    service.source_supervisor = builder
    calls = []

    def local_git(root, *args):
        calls.append((root, args))
        if args[0] == "rev-parse":
            return b"a" * 40 + b"\n"
        if args[0] == "ls-tree":
            return b"100644 blob " + b"b" * 40 + b"\tsetup.cfg\0"
        assert args == ("cat-file", "blob", "b" * 40)
        return b"fixture"

    monkeypatch.setattr(sources, "_git", local_git)
    local = sources.git_snapshot(f"git+file://{allowed}@reviewed", allowed, "reviewed-fixture")
    assert local.commit == "a" * 40 and local.sha256 == base.sha256
    assert all(root == allowed for root, _ in calls)
    with pytest.raises(contracts.ContractError, match="qualified HTTPS"):
        sources.git_snapshot("git+https://example.invalid/test.git@reviewed", allowed, "reviewed-fixture")
    remote = sources.git_snapshot(
        "git+https://example.invalid/test.git@reviewed", allowed, "reviewed-fixture", builder,
        executor_sha256=ARTIFACT, now=NOW,
    )
    assert remote.commit == local.commit and remote.sha256 == local.sha256
    with pytest.raises(PluginConflict, match="reviewed bytes"):
        service.stage_source(
            ".", origin="reviewed-fixture", reviewed_source_sha256="e" * 64,
            executor_sha256=ARTIFACT, dependency_sha256="f" * 64,
        )
    assert not builder.calls
    staged = service.stage_source(
        ".", origin="reviewed-fixture", reviewed_source_sha256=base.sha256,
        executor_sha256=ARTIFACT, dependency_sha256="f" * 64,
    )
    assert service.repository.inspect(staged)["provenance"]["source_sha256"] == base.sha256


@pytest.mark.asyncio
async def test_plugin_f8_uses_exact_run_and_core_approval_precedence(tmp_path, monkeypatch):
    import httpx
    from unittest.mock import AsyncMock

    from agent_pbx.api import create_app
    from agent_pbx.config import ServerConfig
    from agent_pbx.tui import AgentPBXTUI
    from agent_pbx.ui.screens.plugin_agents import PluginAgentsScreen, plugin_badge

    monkeypatch.setenv("AGENT_PBX_AGENT_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_TUI_SETTINGS_FILE", str(tmp_path / "tui.json"))
    monkeypatch.delenv("TMUX", raising=False)
    daemon = create_app(ServerConfig(
        db_path=tmp_path / "tui.sqlite", token="fixture", agent_plugins_enabled=True,
    ))
    service = daemon.state.agent_plugins
    service.clock = lambda: NOW
    service.runner = InertRunner()
    service.providers[PROVIDER] = lambda p: {"project_id": p, "observed_at": NOW, "tool_count": 40}
    path = tmp_path / WHEEL
    path.write_bytes(wheel_data())
    repo = service.repository
    artifact = service.stage_wheel(path, provenance())
    repo.activate("test.probe", artifact, expected=None, reviewed_capabilities=[PROVIDER], now=NOW)
    repo.configure("plugin-probe", "test.probe", "project-fixture", {}, now=NOW)
    repo.grant("plugin-probe", "project-fixture", artifact, [PROVIDER], now=NOW)
    repo.set_paused("plugin-probe", False, now=NOW)
    run = repo.manual("plugin-probe", "tui-exact", now=NOW)
    async with service.lifespan(daemon_owner=True):
        service.step()
    assert repo.alerts()[0]["run_id"] == run

    class QuietTUI(AgentPBXTUI):
        async def on_mount(self):
            pass

    ui = QuietTUI(server="http://127.0.0.1:8755", token="fixture", tmux_direct=False)
    core = AsyncMock()
    monkeypatch.setattr(ui, "scope_permissions_available", lambda: True)
    monkeypatch.setattr(ui._alert_navigation_controller, "_show_scope", core)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=daemon, client=("127.0.0.1", 1)),
        base_url=ui.server,
    ) as client:
        monkeypatch.setattr(ui, "api_client", lambda: client)
        async with ui.run_test(size=(148, 46)) as pilot:
            ui.pending_scope_permission_count = 1
            await ui.action_focus_next_alert()
            core.assert_called_once()
            assert not isinstance(ui.screen, PluginAgentsScreen)
            ui.pending_scope_permission_count = 0
            await ui.refresh_plugin_alerts()
            await ui.action_focus_next_alert()
            await pilot.pause()
            screen = ui.screen
            assert isinstance(screen, PluginAgentsScreen)
            assert screen.alert["run_id"] == run
            assert run in screen.query_one("#plugin-detail").text
            assert repo.alerts()[0]["seen_at"] == NOW
            await screen.perform("plugin-ack")
            assert repo.alerts() == []
    badge = plugin_badge(MANIFEST["display"], "WARNING")
    assert "TEST" in badge.plain and "WARNING" in badge.plain
    assert badge.spans[0].style == "#267E79"


@pytest.mark.asyncio
async def test_managed_plugin_inbox_and_history_scope_to_the_reviewed_revision(tmp_path, monkeypatch):
    from agent_pbx.tui import AgentPBXTUI
    from agent_pbx.ui.screens.plugin_agents import PluginAgentsScreen

    monkeypatch.setenv("AGENT_PBX_AGENT_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_TUI_SETTINGS_FILE", str(tmp_path / "tui.json"))
    seat = {
        "namespace": "watch", "plugin_id": "test.watch", "artifact": ARTIFACT,
        "display": {"name": "Watch"}, "commands": [{"view": "inbox"}, {"view": "history"}],
    }
    instance = {
        "id": "plugin-watch", "plugin_id": "test.watch", "active_digest": ARTIFACT,
        "display": MANIFEST["display"], "admission": "paused", "next_due": None, "project": "reviewed",
    }
    others = [instance | {"id": "plugin-other", "plugin_id": "test.other"},
              instance | {"id": "plugin-wrong-revision", "active_digest": "f" * 64}]
    run = {
        "id": "run-watch", "queued_at": NOW, "trigger": "manual", "state": "success",
        "result": {"summary": "One lead", "data": {"cards": [
            {"title": "Fixture cloud lead", "technical_lane": "cloud", "matched": ["remote"]},
        ]}},
    }
    alert = {"instance_id": instance["id"], "run_id": run["id"], "key": "new-leads"}
    roster = {"instances": [instance, *others], "alerts": [
        alert | {"instance_id": "plugin-other", "run_id": "unrelated"}, alert,
    ]}
    calls = []

    async def api(method, path, body=None):
        calls.append((method, path, body))
        return {
            "/v1/plugin-agents": roster,
            "/v1/plugins/seats": [seat],
            "/v1/plugin-agents/plugin-watch/runs": {"runs": [run]},
            "/v1/plugin-agents/plugin-watch/runs/run-watch": run,
            "/v1/plugin-agents/plugin-watch/alerts/new-leads": {},
        }[path]

    class QuietTUI(AgentPBXTUI):
        async def on_mount(self):
            pass

    ui = QuietTUI(server="http://127.0.0.1:8755", token="fixture", tmux_direct=False)
    monkeypatch.setattr(ui, "request_plugin_ui", api)
    async with ui.run_test(size=(96, 36)) as pilot:
        assert await ui.open_plugin_panel(namespace="watch", view="inbox")
        await pilot.pause()
        screen = ui.screen
        assert isinstance(screen, PluginAgentsScreen)
        assert screen.query_one("#plugin-roster").row_count == 1
        assert "Fixture cloud lead" in screen.query_one("#plugin-detail").text
        assert calls[-2][2] == {"run_id": "run-watch", "acknowledge": False}
        await screen.perform("plugin-ack")
        assert calls[-1][2] == {"run_id": "run-watch", "acknowledge": True}
        screen.dismiss()
        await pilot.pause()
        assert await ui.open_plugin_panel(namespace="watch", view="history")
        await pilot.pause()
        assert "success · manual · run-watch" in ui.screen.query_one("#plugin-detail").text
        assert calls[-1] == ("GET", "/v1/plugin-agents/plugin-watch/runs", None)


@pytest.mark.asyncio
async def test_daemon_loop_schedules_without_tui_and_restarts_without_duplicate(tmp_path):
    import asyncio

    wall = [NOW]
    runner = InertRunner()
    service, _ = prepared(tmp_path, runner=runner, clock=lambda: wall[0], providers={
        PROVIDER: lambda project: {"project_id": project, "observed_at": wall[0], "tool_count": 45},
    })

    async def wait_for_receipt():
        for _ in range(100):
            rows = await asyncio.to_thread(service.repository.history, "plugin-probe")
            if rows and rows[0]["state"] == "success":
                return rows[0]
            await asyncio.sleep(0.02)
        pytest.fail("daemon scheduler did not record the due occurrence")

    async with service.lifespan(daemon_owner=True):
        wall[0] += 300
        service.wake()
        observed = await wait_for_receipt()
        assert observed["trigger"] == "schedule" and observed["due"] == wall[0]
    restarted = PluginService(service.repository.db.path, enabled=True, runner=runner, clock=lambda: wall[0])
    async with restarted.lifespan(daemon_owner=True):
        await asyncio.to_thread(restarted.step)
    assert len(runner.calls) == 1
    assert restarted.repository.history("plugin-probe")[0]["id"] == observed["id"]
