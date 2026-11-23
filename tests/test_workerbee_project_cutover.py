"""Private ASGI proof of project-owned selection, leases and durable recovery."""

import asyncio
from contextlib import asynccontextmanager
import threading
from uuid import UUID

import httpx
import pytest

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.workerbee_cutover import WorkerBeeCutover, WorkerBeeCutoverError
from agent_pbx.workerbee_gateway import WorkerBeeGatewayError
from agent_pbx.workerbee_managed_edge import PROJECT_STATUS
from agent_pbx.workerbee_project_cutover import WorkerBeeProjectSwitch
from agent_pbx.workerbee_project_route import WorkerBeeProjectScope, project_namespace
from test_workerbee_gateway import git_repo
from test_workerbee_project_routes import fixed_config
from test_workerbee_selector_integration import expect, gateway, issue

TOKEN = {"Authorization": "Bearer disposable-controller"}
A = UUID(int=1)
B = UUID(int=2)
BACKENDS = {"oss": "native-direct", "platform_debug": "snapshot-import"}


def route(project):
    return f"/v1/projects/{project}/workerbee/route"


class Lab:
    def __init__(self, tmp_path, monkeypatch):
        self.wire = {
            "lock": threading.Lock(),
            "verifies": [],
            "dispatches": [],
            "barrier": None,
        }
        self.edge = fixed_config(tmp_path, monkeypatch, self.wire)
        self.sources = {name: tmp_path / name for name in ("a", "b", "other")}
        for path in self.sources.values():
            git_repo(path)
        self.scopes = (
            WorkerBeeProjectScope(A, self.sources["a"], ("a",), "oss"),
            WorkerBeeProjectScope(B, self.sources["b"], ("b",), "platform_debug"),
        )
        self.db = tmp_path / "pbx.sqlite"

    @asynccontextmanager
    async def serve(self, *, scopes=True):
        app = create_app(
            ServerConfig(
                db_path=self.db,
                token="disposable-controller",
                workerbee_managed_edge=self.edge,
                workerbee_project_scopes=self.scopes if scopes else (),
            )
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers=TOKEN,
                trust_env=False,
            ) as client,
        ):
            yield client, app

    async def register(self, client, name):
        expect(
            await client.post(
                "/v1/agents/register",
                json={
                    "agent_id": name,
                    "project": "default-unbound" if name == "other" else "same-label",
                    "metadata": {
                        "cwd": str(self.sources[name]),
                        "workerbee_mcp_profile": "observe-local",
                    },
                },
            )
        )

    async def bind(self, client, name, backend):
        mode = BACKENDS[backend]
        profile = expect(
            await client.put(
                f"/v2/agents/{name}/workerbee/access-profile",
                json={
                    "source_mode": mode,
                },
            )
        )
        assert profile["source_mode"] == mode
        binding = expect(
            await client.post(
                f"/v2/agents/{name}/workerbee/workspaces",
                json={
                    "source_mode": mode,
                },
            )
        )
        assert binding["backend"] == backend
        access = expect(await client.get(f"/v2/agents/{name}/workerbee/access-profile"))
        assert access["selected_backend"] == backend
        return binding, await issue(client, name, binding["binding_id"])


async def preview(client, project, revision, backend):
    return expect(
        await client.post(
            route(project) + "/preview",
            json={
                "backend": backend,
                "revision": revision,
            },
        )
    )


async def apply(client, project, plan, status=200):
    return expect(
        await client.post(
            route(project) + "/apply",
            json={
                "transaction_id": plan["transaction_id"],
                "preview_token": plan["preview_token"],
                "revision": plan["source_revision"],
                "confirm_backend": plan["target"]["backend"],
            },
        ),
        status,
    )


async def status(client, lease, project, *, token=None):
    return await gateway(
        client,
        lease,
        "tools/call",
        token=token,
        name=PROJECT_STATUS,
        arguments={"project": project},
    )


def idle(response, project):
    row = expect(response)
    assert row["result"]["structuredContent"]["data"] == {
        "project": project,
        "state": "idle",
    }


async def test_live_asgi_two_scopes_default_and_round_trip_after_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve(scopes=False) as (client, app):
        for name in lab.sources:
            await lab.register(client, name)
        legacy_binding, legacy_a = await lab.bind(client, "a", "oss")
        _, legacy_other = await lab.bind(client, "other", "oss")
    async with lab.serve() as (client, app):
        assert (
            expect(await client.get(route(A)))["revision"],
            expect(await client.get(route(B)))["revision"],
        ) == (1, 1)
        default = app.state.workerbee_gateway
        verifies = len(lab.wire["verifies"])
        global_refusal = expect(
            await client.post(
                "/v1/workerbee/switch/preview",
                json={"target": "platform_debug"},
            ),
            409,
        )
        assert global_refusal["detail"]["code"] == "WORKERBEE_DEFAULT_EFFECT_HELD"
        assert len(lab.wire["verifies"]) == verifies
        with pytest.raises(WorkerBeeGatewayError, match="daemon default"):
            default.issue(
                agent_id="other",
                codex_session_id="cross",
                profile="observe-local",
                workspace_binding_id=legacy_binding["binding_id"],
            )
        expect(await status(client, legacy_a, "same-label"), 403)
        refused = expect(
            await client.post(
                "/v2/agents/other/workerbee/leases",
                json={
                    "profile": "observe-local",
                    "workspace_binding_id": legacy_binding["binding_id"],
                },
            ),
            409,
        )
        assert refused["detail"]["code"] == "WORKERBEE_PROJECT_SCOPE_MISMATCH"
        assert len(lab.wire["verifies"]) == verifies
        idle(await status(client, legacy_other, "default-unbound"), "default-unbound")
        _, new_other = await lab.bind(client, "other", "oss")
        assert "/workerbee-mcp/" in new_other["gateway_url"]
        idle(await status(client, new_other, "default-unbound"), "default-unbound")

        verifies = len(lab.wire["verifies"])
        expect(
            await client.post(
                "/v2/agents/a/workerbee/workspaces",
                json={
                    "project": project_namespace(B),
                    "source_mode": "native-direct",
                },
            ),
            409,
        )
        assert len(lab.wire["verifies"]) == verifies
        expect(
            await client.post(
                "/v2/agents/other/workerbee/workspaces",
                json={
                    "project": f" {project_namespace(B).upper()} ",
                    "source_mode": "native-direct",
                },
            ),
            409,
        )
        assert len(lab.wire["verifies"]) == verifies
        expect(
            await client.post(
                "/v2/agents/unregistered/workerbee/workspaces",
                json={
                    "project": "legacy-label",
                    "source_root": "~/a",
                    "source_mode": "native-direct",
                },
            ),
            409,
        )
        assert len(lab.wire["verifies"]) == verifies
        binding_a, old_a = await lab.bind(client, "a", "oss")
        binding_b, retained_b = await lab.bind(client, "b", "platform_debug")
        assert binding_a["project"] == project_namespace(A)
        assert binding_b["project"] == project_namespace(B)
        assert (
            old_a["lease"]["route_revision"]
            == retained_b["lease"]["route_revision"]
            == 1
        )
        b_owner = app.state.workerbee_projects.by_id[B]
        b_record = b_owner.gateway._lease_path(retained_b["lease"]["lease_id"])
        b_bytes = b_record.read_bytes()
        b_snapshot = expect(await client.get(route(B)))
        activity = len(lab.wire["verifies"])
        projected_b = expect(await client.get("/v1/agents/b/workerbee"))
        assert projected_b["selected_runtime"]["project_id"] == str(B)
        assert projected_b["selected_runtime"]["backend"] == "platform_debug"
        assert len(lab.wire["verifies"]) == activity
        lab.wire["barrier"] = threading.Barrier(2)
        try:
            res_a, res_b = await asyncio.gather(
                status(client, old_a, project_namespace(A)),
                status(client, retained_b, project_namespace(B)),
            )
        finally:
            lab.wire["barrier"] = None
        idle(res_a, project_namespace(A))
        idle(res_b, project_namespace(B))
        expect(
            await status(
                client, old_a, project_namespace(A), token=retained_b["token"]
            ),
            403,
        )
        # A changes to the same fixed Debug generation that B is already using.
        plan = await preview(client, A, 1, "platform_debug")
        expect(
            await client.post(
                route(B) + "/apply",
                json={
                    "transaction_id": plan["transaction_id"],
                    "preview_token": plan["preview_token"],
                    "revision": 1,
                    "confirm_backend": "platform_debug",
                },
            ),
            409,
        )
        assert (await apply(client, A, plan))["revision"] == 2
        verifies = len(lab.wire["verifies"])
        stale = expect(await status(client, old_a, project_namespace(A)), 409)
        assert stale["code"] == "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED"
        assert len(lab.wire["verifies"]) == verifies
        _, mid_a = await lab.bind(client, "a", "platform_debug")
        assert (
            mid_a["lease"]["backend_instance_id"]
            == retained_b["lease"]["backend_instance_id"]
        )
        assert (
            mid_a["lease"]["backend_generation"]
            == retained_b["lease"]["backend_generation"]
            == 2
        )
        idle(await status(client, mid_a, project_namespace(A)), project_namespace(A))
        # Reverse the logical route without increasing the OSS physical generation.
        back = await preview(client, A, 2, "oss")
        assert (await apply(client, A, back))["revision"] == 3
        access = expect(await client.get("/v2/agents/a/workerbee/access-profile"))
        assert access["selected_backend"] == "oss"
        assert access["runtime_binding"]["gateway"]["rebind_required"]
        assert access["runtime_binding"]["route_revision"] == 3
        verifies = len(lab.wire["verifies"])
        expect(await status(client, old_a, project_namespace(A)), 403)
        expect(await status(client, mid_a, project_namespace(A)), 409)
        assert len(lab.wire["verifies"]) == verifies
        _, fresh_a = await lab.bind(client, "a", "oss")
        assert fresh_a["lease"]["backend_generation"] == 1
        assert fresh_a["lease"]["route_revision"] == 3
        idle(await status(client, fresh_a, project_namespace(A)), project_namespace(A))
        assert expect(await client.get(route(B))) == b_snapshot
        assert b_record.read_bytes() == b_bytes
    with pytest.raises(ValueError, match="require their explicit owner scopes"):
        async with lab.serve(scopes=False):
            pytest.fail("A persisted project silently fell back to the default")
    async with lab.serve() as (client, app):
        assert expect(await client.get(route(A)))["revision"] == 3
        assert expect(await client.get(route(B))) == b_snapshot
        idle(await status(client, fresh_a, project_namespace(A)), project_namespace(A))
        idle(
            await status(client, retained_b, project_namespace(B)), project_namespace(B)
        )
        idle(await status(client, new_other, "default-unbound"), "default-unbound")
        assert b_record.read_bytes() == b_bytes


@pytest.mark.parametrize("failure", ["target", "writer_expiry", "readback"])
async def test_restart_recovers_only_the_read_back_revision(
    tmp_path, monkeypatch, failure
):
    lab = Lab(tmp_path, monkeypatch)
    published = failure == "readback"
    expected_revision = 2 if published else 1
    async with lab.serve() as (client, app):
        await lab.register(client, "b")
        _, retained_b = await lab.bind(client, "b", "platform_debug")
        service = app.state.workerbee_projects.by_id[A]
        plan = await preview(client, A, 1, "platform_debug")
        if published:
            original = service.switch.verify_active

            def lose_readback(active):
                if active.revision == 2:
                    raise WorkerBeeCutoverError(
                        "FIXTURE_READBACK_LOST", "Publication readback interrupted"
                    )
                return original(active)

            monkeypatch.setattr(service.switch, "verify_active", lose_readback)
        elif failure == "writer_expiry":
            original = service.cutover.advance

            def expire_in_writer(*args, **options):
                if options.get("publish") is not None:
                    validate = options["validate_publication"]

                    def check():
                        # Invoked by the real SQLite writer after its CAS reads.
                        service.switch.now = lambda: plan["expires_at"] + 1
                        validate()

                    options["validate_publication"] = check
                return original(*args, **options)

            monkeypatch.setattr(service.cutover, "advance", expire_in_writer)
        else:
            original = service.switch._verify

            def lose_target(backend):
                if backend == "platform_debug":
                    raise WorkerBeeCutoverError(
                        "FIXTURE_VERIFY_LOST", "Target unavailable before publication"
                    )
                return original(backend)

            monkeypatch.setattr(service.switch, "_verify", lose_target)
        refusal = await apply(client, A, plan, status=409)
        if failure == "writer_expiry":
            assert "expired before publication" in refusal["detail"]["message"]
        closed = expect(await client.get(route(A)))
        assert closed["revision"] == expected_revision
        assert closed["admission"]["admission"] == (
            "recovery_required" if published else "draining"
        )
        idle(
            await status(client, retained_b, project_namespace(B)), project_namespace(B)
        )
        project_root = service.cutover.root
    with pytest.raises(WorkerBeeCutoverError, match="cannot run as the default"):
        WorkerBeeCutover(project_root).start()
    if failure == "target":
        original = WorkerBeeProjectSwitch.verify_active

        def unavailable_once(self, active):
            if active.project_id == A:
                raise WorkerBeeCutoverError(
                    "FIXTURE_SOURCE_OFFLINE", "Source is temporarily unavailable"
                )
            return original(self, active)

        with monkeypatch.context() as patch:
            patch.setattr(WorkerBeeProjectSwitch, "verify_active", unavailable_once)
            async with lab.serve() as (client, _app):
                held = expect(await client.get(route(A)))
                assert (
                    held["revision"] == 1
                    and held["admission"]["admission"] == "draining"
                )
                idle(
                    await status(client, retained_b, project_namespace(B)),
                    project_namespace(B),
                )
    async with lab.serve() as (client, app):
        active = expect(await client.get(route(A)))
        assert (
            active["revision"] == expected_revision
            and active["selected"] == closed["selected"]
        )
        assert (
            active["transport_identity_sha256"] == closed["transport_identity_sha256"]
        )
        assert active["admission"]["admission"] == "open"
        assert expect(await client.get(route(B)))["revision"] == 1
        idle(
            await status(client, retained_b, project_namespace(B)), project_namespace(B)
        )
        await apply(client, A, plan, status=409)
        assert expect(await client.get(route(A)))["revision"] == expected_revision


async def test_cold_default_requires_first_admitted_checkout(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch)
    async with lab.serve() as (client, app):
        observed = len(lab.wire["verifies"])
        application = app.state.workerbee_application

        def no_discovery():
            pytest.fail("The absent checkout reached a discovery boundary")

        with monkeypatch.context() as patch:
            patch.setattr(application, "refresh_runtime_selection", no_discovery)
            response = expect(
                await client.post(
                    "/v2/agents/launch/workerbee/workspaces",
                    json={
                        "project": "preparing",
                        "source_mode": "native-direct",
                    },
                ),
                409,
            )
            assert "no scoped cwd" in response["detail"]
        assert app.state.workerbee_runtime.selected() is None
        assert len(lab.wire["verifies"]) == observed
        allowed = expect(
            await client.post(
                "/v2/agents/launch/workerbee/workspaces",
                json={
                    "project": "preparing",
                    "source_root": str(lab.sources["other"]),
                    "source_mode": "native-direct",
                },
            )
        )
        assert allowed["backend"] == "oss" and allowed["source_root"] == str(
            lab.sources["other"]
        )
