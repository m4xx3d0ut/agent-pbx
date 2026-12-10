from __future__ import annotations

import hashlib
import grp
import json
import os
import pwd
import stat
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx import workerbee_direct_bind as direct_bind
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.workerbee_application import WorkerBeeBindingProjectionService
from agent_pbx.workerbee_access import WorkerBeeAccessPolicyService, WORKERBEE_CALLER_ADMISSIONS_ENV
from agent_pbx.workerbee_edge_composition import ManagedEdgeWorkspaceService
from agent_pbx.workerbee_gateway import (
    WORKERBEE_GATEWAY_V2_API_VERSION,
    WORKERBEE_MUTATING_TOOLS,
    WORKERBEE_PROFILE_LOCAL_DEPLOY,
    WORKERBEE_PROFILE_OBSERVE,
    WORKERBEE_PROFILE_REVIEW,
    WorkerBeeGatewayAuthMiddleware,
    WorkerBeeGatewayError,
    WorkerBeeGatewayProxy,
    WorkerBeeGatewayService,
)
from agent_pbx.workerbee_modes import (
    WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATIONS,
    WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE,
)
from agent_pbx.workerbee_cutover import WorkerBeeCutoverError
from agent_pbx.workerbee_runtime import WorkerBeeRuntimeRegistry
from agent_pbx.workerbee_policy import WorkerBeeWorkspacePolicyService
from agent_pbx.workerbee_workspace import WorkerBeeWorkspaceService
from agent_pbx.store import Store


@pytest.fixture(autouse=True)
def deterministic_private_primary_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep trusted-direct fixtures independent from the CI host account DB."""

    account = pwd.getpwuid(os.getuid())
    original_getgrgid = grp.getgrgid
    group = original_getgrgid(os.getgid())
    private_group = SimpleNamespace(gr_name=group.gr_name, gr_mem=())
    monkeypatch.setattr(direct_bind.pwd, "getpwall", lambda: [account])
    monkeypatch.setattr(
        direct_bind.grp,
        "getgrgid",
        lambda gid: private_group if gid == os.getgid() else original_getgrgid(gid),
    )


def git_repo(root: Path) -> None:
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "dev"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
    (root / "README.md").write_text("gateway\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


def trusted_direct_api_receipt(
    *,
    source: Path,
    selected,
    helper: Path,
    receipt_root: Path,
):
    source_stat = source.stat()
    helper_stat = helper.stat()
    source_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    source_tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    source_status = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z"],
        cwd=source,
        check=True,
        capture_output=True,
    ).stdout
    source_status_sha256 = hashlib.sha256(source_status).hexdigest()
    identity = {
        "source_commit": source_commit,
        "source_tree": source_tree,
        "source_dirty": bool(source_status),
        "source_status_sha256": source_status_sha256,
    }
    binding_id = WorkerBeeWorkspaceService._binding_id(
        selected,
        "demo",
        identity,
        source_mode="trusted-direct-bind",
    )
    account = pwd.getpwuid(os.getuid())
    group = grp.getgrgid(account.pw_gid)
    private_group = direct_bind.WorkerBeePrivateGroupIdentity(
        uid=os.getuid(),
        gid=account.pw_gid,
        username=account.pw_name,
        group_name=group.gr_name,
        primary_gid_users=tuple(
            sorted(item.pw_name for item in pwd.getpwall() if item.pw_gid == account.pw_gid)
        ),
        explicit_members=tuple(sorted(group.gr_mem)),
    )
    receipt_id = "api-receipt-1"
    workerbee_receipt_sha256 = "a" * 64
    runtime_path = "/workspace/direct-bind/demo"
    now = time.time()
    payload = {
        "schema": direct_bind.TRUSTED_DIRECT_BIND_RECEIPT_API_VERSION,
        "action": "verify-direct-bind",
        "status": "accepted",
        "receipt_id": receipt_id,
        "binding_id": binding_id,
        "workerbee_receipt_schema": direct_bind.TRUSTED_DIRECT_BIND_CANONICAL_SCHEMA,
        "workerbee_receipt_phase": "prepared",
        "workerbee_receipt_sha256": workerbee_receipt_sha256,
        "source_identity_sha256": "b" * 64,
        "source_dev": source_stat.st_dev,
        "source_ino": source_stat.st_ino,
        "source_uid": source_stat.st_uid,
        "source_gid": source_stat.st_gid,
        "source_mode": stat.S_IMODE(source_stat.st_mode),
        "source_git_commit": source_commit,
        "source_git_tree": source_tree,
        "source_git_status_sha256": source_status_sha256,
        "runtime": runtime_path,
        "backend_id": selected.backend,
        "backend_instance": selected.instance_id,
        "backend_image_digest": "sha256:" + "c" * 64,
        "backend_fingerprint": selected.fingerprint,
        "backend_generation": selected.generation,
        "mount_target_sha256": hashlib.sha256(runtime_path.encode()).hexdigest(),
        "mount_read_only": True,
        "mount_propagation": "rprivate",
        "mount_nested_count": 0,
        "private_group_uid": private_group.uid,
        "private_group_gid": private_group.gid,
        "private_group_identity_sha256": private_group.digest(),
        "path_component_identity_sha256": "d" * 64,
        "protected_mask_count": 0,
        "protected_mask_paths_sha256": hashlib.sha256(b"[]").hexdigest(),
        "helper_sha256": hashlib.sha256(helper.read_bytes()).hexdigest(),
        "helper_dev": helper_stat.st_dev,
        "helper_ino": helper_stat.st_ino,
        "helper_uid": helper_stat.st_uid,
        "helper_gid": helper_stat.st_gid,
        "helper_mode": stat.S_IMODE(helper_stat.st_mode),
        "generation_identity_sha256": "e" * 64,
        "issued_at": now - 1,
        "expires_at": now + 300,
        "release_required": True,
        "adapter_conformance_sha256": direct_bind.TRUSTED_DIRECT_BIND_ADAPTER_CONFORMANCE_SHA256,
        "adapter_receipt_sha256": "f" * 64,
    }
    receipt_root.mkdir(mode=0o700)
    receipt_path = receipt_root / f"{receipt_id}.json"
    receipt_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    receipt_path.chmod(0o600)

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(payload),
            stderr="",
        )

    return receipt_id, workerbee_receipt_sha256, runner


def services(tmp_path: Path):
    runtime = WorkerBeeRuntimeRegistry(tmp_path / "runtime")
    selected = runtime.observe(
        {
            "backend": "oss",
            "endpoint": "http://127.0.0.1:8765/mcp",
            "server_name": "K1S WorkerBee",
            "server_version": "1.30.0",
        }
    )
    workspace = WorkerBeeWorkspaceService(tmp_path / "workspaces")
    source = tmp_path / "repo"
    git_repo(source)
    binding = workspace.prepare(runtime=selected, project="demo", source_root=source)
    gateway = WorkerBeeGatewayService(tmp_path / "gateway", runtime, workspace)
    return runtime, workspace, binding, gateway


def platform_services(tmp_path: Path, *, binding_refreshed=None, failing_stage=False):
    runtime = WorkerBeeRuntimeRegistry(tmp_path / "runtime")
    selected = runtime.observe(
        {
            "backend": "platform_debug",
            "endpoint": "http://127.0.0.1:8765/mcp",
            "server_name": "K1S WorkerBee Debug",
            "server_version": "1.30.0",
        }
    )
    source = tmp_path / "repo"
    git_repo(source)

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        if failing_stage and (source / "FAIL_STAGE").exists():
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="stage failed")
        binding_id = command[command.index("--binding-id") + 1]
        commit = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "-C", str(source), "status", "--porcelain=v1", "-z"],
                check=True,
                capture_output=True,
            ).stdout
        )
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "backend": "platform_debug",
                    "runtime_workspace_path": f"/workspace/imports/{binding_id}",
                    "content_sha256": hashlib.sha256(binding_id.encode()).hexdigest(),
                    "source_commit": commit,
                    "source_dirty": dirty,
                    "receipt_path": f"/private/{binding_id}.json",
                }
            ),
            stderr="",
        )

    workspace = WorkerBeeWorkspaceService(
        tmp_path / "workspaces",
        helper_bin="/helper",
        runner=runner,
    )
    binding = workspace.prepare(
        runtime=selected,
        project="demo",
        source_root=source,
    )
    gateway = WorkerBeeGatewayService(
        tmp_path / "gateway",
        runtime,
        workspace,
        binding_refreshed=binding_refreshed,
    )
    return runtime, workspace, source, binding, gateway


def test_gateway_lease_is_private_and_scoped_to_binding(tmp_path: Path) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    assert token.startswith("apbx_")
    assert "token_hash" not in lease.public_dict()
    assert (
        lease.path_domain_receipt_sha256
        == binding.path_domain.receipt_sha256
    )
    assert gateway.validate(lease.lease_id, token) == lease
    assert (tmp_path / "gateway" / "leases" / f"{lease.lease_id}.json").stat().st_mode & 0o777 == 0o600
    with pytest.raises(WorkerBeeGatewayError) as wrong_token:
        gateway.validate(lease.lease_id, "wrong")
    assert wrong_token.value.code == "WORKERBEE_GATEWAY_AUTH_FAILED"


def test_exact_caller_admission_enables_native_oss_and_revokes_on_removal(tmp_path: Path) -> None:
    registry, _, binding, gateway = services(tmp_path)
    runtime = registry.selected()
    project_id = uuid4()
    binding = replace(binding, project="pbx-" + project_id.hex)
    source = binding.source_root
    policy_digest = binding.path_domain.workspace_policy_digest
    root = binding.path_domain.allowed_host_root
    store = Store(tmp_path / "caller.sqlite")
    store.init()
    store.register_agent(AgentRegisterRequest(
        agent_id="caller", project="fixture", agent_type="caller",
        metadata={"cwd": source, "workerbee_source_mode": "native-direct"},
    ))
    manifest = tmp_path / "caller-admissions.json"
    manifest.write_text(json.dumps({"version": 1, "callers": {
        "caller": {"project_id": str(project_id), "project": "fixture", "work_root": source,
                   "workspace_policy_digest": policy_digest},
    }}))
    manifest.chmod(0o600)
    environ = {
        WORKERBEE_CALLER_ADMISSIONS_ENV: str(manifest),
        "AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING": "trusted-workbench",
    }
    project = SimpleNamespace(project_id=project_id, revision=1, runtime=runtime,
                              runtime_project=binding.project)
    edge = SimpleNamespace(
        peers={"oss": SimpleNamespace(native_project_tools="full")},
        config=SimpleNamespace(oss=SimpleNamespace(scoped_oss_effects=False)),
        project_tools=lambda *_args, **_kwargs: SimpleNamespace(catalog=[
            SimpleNamespace(name="workerbee_v1_capabilities"),
            SimpleNamespace(name="workerbee_v1_exec"),
            SimpleNamespace(name="workerbee_v1_secret_write"),
        ]),
    )
    edge.config.oss.oss_admin_tools = ()
    workspace = ManagedEdgeWorkspaceService.__new__(ManagedEdgeWorkspaceService)
    workspace.load = lambda _binding_id: binding
    workspace.verify_runtime = lambda *_: None
    workspace.edge = edge
    gateway.workspace_service = workspace
    gateway.project_id = project_id
    gateway.project_route = lambda: project
    gateway.workspace_policy = SimpleNamespace(
        get_policy=lambda _agent: {
            "effective": {"policy": "scoped-workbench", "allowed_roots": [root]},
            "effective_digest": policy_digest, "constrained": False,
        },
        resolve_path_domain=lambda **_kwargs: SimpleNamespace(policy_digest=policy_digest, allowed_host_root=root),
    )
    gateway.effect_access = WorkerBeeAccessPolicyService(store, environ=environ)
    options = dict(agent_id="caller", codex_session_id="thread-1",
                   profile="local-deploy", workspace_binding_id=binding.binding_id)
    baseline, _ = gateway.issue(**options)
    assert "workerbee_v1_exec" not in baseline.allowed_tools
    gateway.effect_access = WorkerBeeAccessPolicyService(
        store, environ=environ, allow_caller_admissions=True,
    )
    lease, token = gateway.issue(**options)
    assert lease.caller_admission_sha256
    assert "workerbee_v1_exec" in gateway.native_allowed_tools(lease, runtime)
    assert "workerbee_v1_secret_write" not in lease.allowed_tools
    assert gateway.validate(lease.lease_id, token) == lease
    manifest.unlink()
    with pytest.raises(WorkerBeeGatewayError, match="owner-approved OSS admission"):
        gateway.validate(lease.lease_id, token)
    assert gateway.load(lease.lease_id).status == "revoked"


@pytest.mark.parametrize(
    ("tag", "accepted"),
    [
        ("localhost/workerbee-pbx-scope/build:pilot", False),
        ("localhost/workerbee-pbx-foreign:pilot", False),
        (42, False),
        ("localhost/workerbee-pbx-scope:pilot", True),
        ("localhost/workerbee-pbx-scope-build:pilot", True),
        (None, True),
    ],
)
def test_native_oss_build_checks_tag_before_dispatch(tmp_path, monkeypatch, tag, accepted):
    _, _, binding, gateway = services(tmp_path)
    profile = WORKERBEE_PROFILE_LOCAL_DEPLOY
    tool = "workerbee_v1_image_build"
    lease = SimpleNamespace(
        lease_id="fixture", agent_id="agent-1", profile=profile, working_subpath=".",
    )
    runtime = SimpleNamespace(backend="oss")
    monkeypatch.setattr(gateway, "current_binding", lambda *_args, **_kwargs: (lease, binding))
    monkeypatch.setattr(gateway, "native_allowed_tools", lambda *_args: {tool})
    monkeypatch.setattr(gateway, "_native_scope", lambda *_args, **_kwargs: SimpleNamespace(project="pbx-scope"))
    checked = []
    dispatched = []
    monkeypatch.setattr(gateway, "require_current_workspace", checked.append)
    gateway.workspace_service = SimpleNamespace(edge=SimpleNamespace(
        project_tools=lambda *_args, **kwargs: dispatched.append(kwargs["arguments"]),
    ))

    if not accepted:
        with pytest.raises(WorkerBeeGatewayError) as error:
            gateway.native_project_tools(lease, runtime, tool=tool, arguments={"tag": tag})
        assert error.value.code == "WORKERBEE_EDGE_ARGUMENT_INVALID"
        assert checked == dispatched == []
        return

    gateway.native_project_tools(lease, runtime, tool=tool, arguments={"tag": tag})
    assert checked == [lease]
    assert dispatched == [{"tag": tag}]


def test_native_oss_build_checks_checkout_before_authorizing_dispatch(tmp_path, monkeypatch):
    registry, workspace, binding, gateway = services(tmp_path)
    runtime = registry.selected()
    lease = SimpleNamespace(
        lease_id="fixture", agent_id="agent-1", profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        working_subpath=".", workspace_binding_id=binding.binding_id, expires_at=None,
    )
    tool = "workerbee_v1_image_build"
    scope = SimpleNamespace(project=binding.project)
    monkeypatch.setattr(gateway, "current_binding", lambda *_args, **_kwargs: (lease, binding))
    monkeypatch.setattr(gateway, "native_mode", lambda *_args: "full")
    monkeypatch.setattr(gateway, "native_allowed_tools", lambda *_args: {tool})
    monkeypatch.setattr(gateway, "_native_scope", lambda *_args, **_kwargs: scope)
    monkeypatch.setattr(gateway, "require_current_workspace", lambda *_args: None)
    monkeypatch.setattr(gateway, "require_scope", lambda *_args: None)
    monkeypatch.setattr(gateway, "load", lambda *_args: lease)
    monkeypatch.setattr(gateway, "_validate_current_path_policy", lambda *_args: None)
    authorized = []
    dispatched = []

    def forward(_runtime, *, before_dispatch, **kwargs):
        before_dispatch()
        dispatched.append(kwargs["arguments"])

    monkeypatch.setattr(workspace, "edge", SimpleNamespace(project_tools=forward), raising=False)
    monkeypatch.setattr(registry, "cutover", SimpleNamespace(
        authorize_project_effect=lambda *args, **kwargs: authorized.append((args, kwargs)),
    ))
    args = {"tag": "localhost/workerbee-demo:pilot"}
    gateway.native_project_tools(lease, runtime, tool=tool, arguments=args)
    assert len(authorized) == 1 and dispatched == [args]

    (Path(binding.source_root) / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    with pytest.raises(WorkerBeeCutoverError) as error:
        gateway.native_project_tools(lease, runtime, tool=tool, arguments=args)
    assert error.value.code == "WORKERBEE_WORKSPACE_REFRESH_REQUIRED"
    assert len(authorized) == 1 and dispatched == [args]


def test_gateway_successor_and_startup_reconciliation_keep_one_current_lease(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    first, first_token = gateway.issue(
        agent_id="agent-1",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    current, _current_token = gateway.issue(
        agent_id="agent-1",
        codex_session_id="thread-2",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    orphan, _orphan_token = gateway.issue(
        agent_id="agent-2",
        codex_session_id="thread-3",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    revoked = gateway.revoke_superseded_for_agent(
        "agent-1", keep_lease_id=current.lease_id
    )

    assert [item.lease_id for item in revoked] == [first.lease_id]
    with pytest.raises(WorkerBeeGatewayError) as predecessor:
        gateway.validate(first.lease_id, first_token)
    assert predecessor.value.code == "WORKERBEE_GATEWAY_LEASE_REVOKED"
    repaired = gateway.reconcile_active_references(
        {"agent-1": current.lease_id}
    )
    assert repaired["kept_lease_ids"] == [current.lease_id]
    assert repaired["revoked_lease_ids"] == [orphan.lease_id]
    assert [item.lease_id for item in gateway.active_leases()] == [current.lease_id]


def test_app_startup_repairs_historical_active_gateway_duplicates(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))
    legacy_runtime = WorkerBeeRuntimeRegistry(app.state.workerbee_runtime.state_root)
    selected = legacy_runtime.observe(
        {
            "backend": "oss",
            "endpoint": "http://127.0.0.1:8765/mcp",
            "server_name": "K1S WorkerBee",
            "server_version": "1.30.0",
        }
    )
    binding = app.state.workerbee_workspaces.prepare(
        runtime=selected,
        project="demo",
        source_root=repo,
    )
    app.state.store.register_agent(
        AgentRegisterRequest(
            agent_id="demo-agent",
            project="demo",
            metadata={"cwd": str(repo)},
        )
    )
    legacy_gateway = WorkerBeeGatewayService(
        app.state.workerbee_gateway.state_root, legacy_runtime, app.state.workerbee_workspaces,
    )
    predecessor, _predecessor_token = legacy_gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    current, _current_token = legacy_gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-2",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    app.state.store.merge_agent_metadata(
        "demo-agent",
        {"workerbee_gateway_lease_id": current.lease_id},
    )

    with TestClient(app) as client:
        assert client.get("/v1/agents").status_code == 200

    assert app.state.workerbee_gateway.load(predecessor.lease_id).status == "revoked"
    assert app.state.workerbee_gateway.load(current.lease_id).status == "active"
    events = app.state.store.list_events(limit=20)
    repaired = next(
        item for item in events if item["type"] == "workerbee_gateway_startup_reconciled"
    )
    assert repaired["payload"]["revoked_count"] == 1
    assert repaired["payload"]["kept_count"] == 1


def test_binding_projection_updates_agent_and_operator_fork_records(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(
        AgentRegisterRequest(
            agent_id="operator-1",
            project="agent-pbx-operator",
            agent_type="operator",
            metadata={"agent_type": "operator", "operator_role": "root"},
        )
    )
    store.register_agent(
        AgentRegisterRequest(
            agent_id="caller-1",
            project="demo",
            metadata={"cwd": str(binding.source_root), "codex_session_id": "source-1"},
        )
    )
    fork_agent_id = "operator-1-fork-caller-1"
    stale = {
        "agent_type": "operator",
        "operator_role": "fork",
        "logical_operator_id": "operator-1",
        "source_caller_agent_id": "caller-1",
        "source_codex_session_id": "source-1",
        "workerbee_workspace_binding_id": "binding-stale",
        "workerbee_runtime_workspace_path": "/workspace/stale",
    }
    store.register_agent(
        AgentRegisterRequest(
            agent_id=fork_agent_id,
            project="demo",
            agent_type="operator",
            metadata={**stale, "cwd": str(binding.source_root)},
        )
    )
    store.create_operator_fork(
        logical_operator_agent_id="operator-1",
        fork_agent_id=fork_agent_id,
        source_caller_agent_id="caller-1",
        source_codex_session_id="source-1",
        cwd=str(binding.source_root),
        metadata=stale,
    )
    lease, _token = gateway.issue(
        agent_id=fork_agent_id,
        codex_session_id="fork-thread",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    store.merge_agent_metadata(
        fork_agent_id,
        {"workerbee_gateway_lease_id": lease.lease_id},
    )
    store.merge_operator_fork_metadata(
        fork_agent_id,
        {"workerbee_gateway_lease_id": lease.lease_id},
    )

    projected = WorkerBeeBindingProjectionService(store).reconcile(
        lease,
        binding,
        event_type="workerbee_binding_reconciled",
    )
    fork = store.get_operator_fork_for_agent(fork_agent_id)

    assert projected["metadata"]["workerbee_workspace_binding_id"] == binding.binding_id
    assert projected["metadata"]["workerbee_workspace_source_root"] == str(
        binding.source_root
    )
    assert projected["metadata"]["workerbee_runtime_workspace_path"] == (
        binding.runtime_workspace_path
    )
    assert fork is not None
    assert fork["metadata"]["workerbee_workspace_binding_id"] == binding.binding_id
    assert fork["metadata"]["workerbee_runtime_workspace_path"] == (
        binding.runtime_workspace_path
    )


def test_gateway_rejects_path_domain_receipt_drift_and_migrates_v2(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    lease_path = gateway.state_root / "leases" / f"{lease.lease_id}.json"
    legacy = lease.private_dict()
    legacy["api_version"] = WORKERBEE_GATEWAY_V2_API_VERSION
    legacy.pop("path_domain_receipt_sha256")
    lease_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert (
        gateway.load(lease.lease_id).path_domain_receipt_sha256
        == binding.path_domain.receipt_sha256
    )

    drifted = lease.private_dict()
    drifted["path_domain_receipt_sha256"] = "f" * 64
    lease_path.write_text(json.dumps(drifted), encoding="utf-8")
    with pytest.raises(WorkerBeeGatewayError) as failure:
        gateway.validate(lease.lease_id, token)
    assert failure.value.code == "WORKERBEE_PATH_DOMAIN_RECEIPT_DRIFT"


def test_gateway_revalidates_binding_callback_on_restart_use(tmp_path: Path) -> None:
    runtime_registry, workspace, binding, _gateway = services(tmp_path)
    validated: list[tuple[str, str]] = []
    gateway = WorkerBeeGatewayService(
        tmp_path / "gateway-restart",
        runtime_registry,
        workspace,
        binding_validated=lambda lease, current: validated.append(
            (lease.lease_id, current.binding_id)
        ),
    )
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    assert gateway.validate(lease.lease_id, token) == lease
    assert gateway.current_binding(lease.lease_id) == (lease, binding)
    assert validated == [
        (lease.lease_id, binding.binding_id),
        (lease.lease_id, binding.binding_id),
    ]


def test_gateway_session_start_refreshes_platform_snapshot_on_same_lease(
    tmp_path: Path,
) -> None:
    refreshes: list[tuple[str, str]] = []

    def record(previous, refreshed, _binding):  # type: ignore[no-untyped-def]
        refreshes.append(
            (previous.workspace_binding_id, refreshed.workspace_binding_id)
        )

    _runtime, _workspace, source, binding, gateway = platform_services(
        tmp_path,
        binding_refreshed=record,
    )
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    (source / "README.md").write_text("refreshed\n", encoding="utf-8")

    refreshed, refreshed_binding, changed = gateway.refresh_workspace(lease)

    assert changed is True
    assert refreshed.lease_id == lease.lease_id
    assert refreshed.token_hash == lease.token_hash
    assert refreshed.workspace_binding_id != binding.binding_id
    assert refreshed_binding.binding_id == refreshed.workspace_binding_id
    assert gateway.validate(lease.lease_id, token) == refreshed
    assert gateway.prepare_arguments(
        refreshed,
        "workerbee_v1_session_start",
        {"goal": "deploy r3"},
    )["workspace_path"] == refreshed_binding.runtime_workspace_path
    assert refreshes == [(binding.binding_id, refreshed_binding.binding_id)]


def test_gateway_workspace_refresh_is_noop_when_source_is_unchanged(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, _source, binding, gateway = platform_services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    refreshed, refreshed_binding, changed = gateway.refresh_workspace(lease)

    assert changed is False
    assert refreshed == lease
    assert refreshed_binding == binding


def test_gateway_rejects_stale_platform_mutation_until_session_refresh(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, source, binding, gateway = platform_services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    (source / "README.md").write_text("pending deployment\n", encoding="utf-8")

    with pytest.raises(WorkerBeeGatewayError) as stale:
        gateway.require_current_workspace(lease)

    assert stale.value.code == "WORKERBEE_WORKSPACE_REFRESH_REQUIRED"
    assert "workerbee_v1_session_start" in stale.value.remediation


def test_gateway_failed_platform_refresh_preserves_prior_lease(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, source, binding, gateway = platform_services(
        tmp_path,
        failing_stage=True,
    )
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    (source / "README.md").write_text("pending deployment\n", encoding="utf-8")
    (source / "FAIL_STAGE").write_text("1\n", encoding="utf-8")

    with pytest.raises(WorkerBeeGatewayError) as failure:
        gateway.refresh_workspace(lease)

    assert failure.value.code == "WORKERBEE_WORKSPACE_STAGE_FAILED"
    assert gateway.validate(lease.lease_id, token) == lease


@pytest.mark.parametrize(
    "profile",
    [WORKERBEE_PROFILE_OBSERVE, WORKERBEE_PROFILE_REVIEW],
)
def test_gateway_read_only_profiles_do_not_refresh_platform_snapshot(
    tmp_path: Path,
    profile: str,
) -> None:
    _runtime, _workspace, source, binding, gateway = platform_services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=profile,
        workspace_binding_id=binding.binding_id,
    )
    (source / "README.md").write_text("changed\n", encoding="utf-8")

    refreshed, refreshed_binding, changed = gateway.refresh_workspace(lease)

    assert changed is False
    assert refreshed == lease
    assert refreshed_binding == binding


@pytest.mark.asyncio
async def test_gateway_proxy_session_start_uses_refreshed_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runtime, _workspace, source, binding, gateway = platform_services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    (source / "README.md").write_text("r3\n", encoding="utf-8")
    calls: list[tuple[str, dict[str, object]]] = []

    @asynccontextmanager
    async def fake_transport(endpoint):  # type: ignore[no-untyped-def]
        assert endpoint == "http://127.0.0.1:8765/mcp"
        yield object(), object(), None

    class FakeSession:
        def __init__(self, _read, _write):  # type: ignore[no-untyped-def]
            pass

        async def __aenter__(self):  # type: ignore[no-untyped-def]
            return self

        async def __aexit__(self, *_args):  # type: ignore[no-untyped-def]
            return None

        async def initialize(self) -> None:
            return None

        async def call_tool(self, name, arguments, **_kwargs):  # type: ignore[no-untyped-def]
            calls.append((name, arguments))
            return object()

    monkeypatch.setattr(
        "agent_pbx.workerbee_gateway.streamablehttp_client",
        fake_transport,
    )
    monkeypatch.setattr(
        "agent_pbx.workerbee_gateway.ClientSession",
        FakeSession,
    )

    await WorkerBeeGatewayProxy(gateway).call_tool(
        lease,
        "workerbee_v1_session_start",
        {"goal": "deploy r3"},
    )

    refreshed = gateway.load(lease.lease_id)
    assert refreshed.workspace_binding_id != binding.binding_id
    refreshed_binding = gateway.workspace_service.load(
        refreshed.workspace_binding_id
    )
    assert calls == [
        (
            "workerbee_v1_session_start",
            refreshed_binding.session_start_args(goal="deploy r3"),
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "root_path", "expected_rewritten"),
    [
        ("/abc123", "", "/"),
        ("/workerbee-mcp/abc123", "/workerbee-mcp", "/workerbee-mcp/"),
    ],
)
async def test_gateway_auth_resolves_mounted_lease_path_and_rewrites_transport_root(
    path: str,
    root_path: str,
    expected_rewritten: str,
    tmp_path: Path,
) -> None:
    validated: list[tuple[str, str]] = []
    downstream_scopes: list[dict[str, object]] = []

    class Service:
        runtime_registry = WorkerBeeRuntimeRegistry(tmp_path / "runtime")

        @staticmethod
        def validate(lease_id: str, token: str) -> None:
            validated.append((lease_id, token))

    async def downstream(scope, _receive, _send):
        downstream_scopes.append(dict(scope))

    middleware = WorkerBeeGatewayAuthMiddleware(downstream, Service())  # type: ignore[arg-type]
    scope = {
        "type": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": root_path,
        "headers": [(b"authorization", b"Bearer test-token")],
    }

    await middleware(scope, None, None)  # type: ignore[arg-type]

    assert validated == [("abc123", "test-token")]
    assert downstream_scopes[0]["path"] == expected_rewritten
    assert downstream_scopes[0]["raw_path"] == expected_rewritten.encode()


def test_gateway_auth_rejects_missing_or_extra_route_segments() -> None:
    assert WorkerBeeGatewayAuthMiddleware._route_lease_id(  # noqa: SLF001
        {"path": "/workerbee-mcp", "root_path": "/workerbee-mcp"}  # type: ignore[arg-type]
    ) == ""
    assert WorkerBeeGatewayAuthMiddleware._route_lease_id(  # noqa: SLF001
        {
            "path": "/workerbee-mcp/abc123/extra",
            "root_path": "/workerbee-mcp",
        }  # type: ignore[arg-type]
    ) == ""


def test_gateway_injects_exact_session_binding_and_project_scope(tmp_path: Path) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    arguments = gateway.prepare_arguments(
        lease,
        "workerbee_v1_session_start",
        {"cwd": "/wrong", "project": "demo", "goal": "deploy"},
    )
    assert arguments["cwd"] == binding.runtime_workspace_path
    assert arguments["project"] == "demo"

    status_args = gateway.prepare_arguments(lease, "workerbee_v1_project_status", {})
    assert status_args["project"] == "demo"
    with pytest.raises(WorkerBeeGatewayError) as scope_error:
        gateway.prepare_arguments(
            lease, "workerbee_v1_project_status", {"project": "other"}
        )
    assert scope_error.value.code == "WORKERBEE_PROJECT_SCOPE_MISMATCH"


def test_gateway_automatic_scoped_workbench_transition_keeps_lease(
    tmp_path: Path,
) -> None:
    runtime, workspace, binding, _gateway = services(tmp_path)
    target_repo = tmp_path / "git" / "other"
    target_repo.parent.mkdir()
    git_repo(target_repo)
    nested = target_repo / "service"
    nested.mkdir()
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    policy = WorkerBeeWorkspacePolicyService(store, environ={})
    policy.set_policy(
        agent_id=None,
        policy="scoped-workbench",
        request_mode="automatic",
        allowed_roots=[str(tmp_path)],
        managed_scratch_root=None,
        profile_label="Workbench",
        updated_by="test",
    )
    path_policy = policy.resolve_path_domain(
        agent_id="demo-agent",
        source_root=binding.source_root,
    )
    binding = workspace.prepare(
        runtime=runtime.selected(),
        project=binding.project,
        source_root=binding.source_root,
        allowed_host_root=path_policy.allowed_host_root,
        workspace_policy_digest=path_policy.policy_digest,
    )
    gateway = WorkerBeeGatewayService(
        tmp_path / "gateway-policy",
        runtime,
        workspace,
        workspace_policy=policy,
    )
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    moved, moved_binding, changed = gateway.transition_workspace(
        lease,
        {"cwd": str(nested)},
    )

    assert changed is True
    assert moved.lease_id == lease.lease_id
    assert moved.token_hash == lease.token_hash
    assert moved.workspace_binding_id == moved_binding.binding_id
    assert moved_binding.source_root == str(target_repo.resolve())
    assert moved.project == "other"
    assert moved.working_subpath == "service"
    assert gateway.validate(lease.lease_id, token) == moved
    prepared = gateway.prepare_arguments(
        moved, "workerbee_v1_session_start", {"goal": "test other"}
    )
    assert prepared["cwd"] == str(target_repo.resolve() / "service")
    assert prepared["project"] == "other"


def test_gateway_approval_transition_is_pending_until_controller_applies(
    tmp_path: Path,
) -> None:
    runtime, workspace, binding, _gateway = services(tmp_path)
    target_repo = tmp_path / "other"
    git_repo(target_repo)
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    policy = WorkerBeeWorkspacePolicyService(store, environ={})
    policy.set_policy(
        agent_id=None,
        policy="scoped-workbench",
        request_mode="approval",
        allowed_roots=[str(tmp_path)],
        managed_scratch_root=None,
        profile_label="Safe",
        updated_by="test",
    )
    gateway = WorkerBeeGatewayService(
        tmp_path / "gateway-policy",
        runtime,
        workspace,
        workspace_policy=policy,
    )
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_OBSERVE,
        workspace_binding_id=binding.binding_id,
    )

    with pytest.raises(WorkerBeeGatewayError) as approval:
        gateway.transition_workspace(lease, {"cwd": str(target_repo)})
    assert approval.value.code == "WORKERBEE_WORKSPACE_APPROVAL_REQUIRED"
    pending = policy.list_transitions("demo-agent")
    assert len(pending) == 1
    assert pending[0]["status"] == "pending"
    assert gateway.load(lease.lease_id).workspace_binding_id == binding.binding_id
    with pytest.raises(WorkerBeeGatewayError) as repeated:
        gateway.transition_workspace(lease, {"cwd": str(target_repo)})
    assert repeated.value.code == "WORKERBEE_WORKSPACE_APPROVAL_REQUIRED"
    assert len(policy.list_transitions("demo-agent")) == 1

    moved, moved_binding, changed = gateway.apply_transition(
        pending[0]["transition_id"], approved_by="controller"
    )
    assert changed is True
    assert moved.workspace_binding_id == moved_binding.binding_id
    assert policy.get_transition(pending[0]["transition_id"])["status"] == "applied"
    # Workspace mobility does not broaden the observe-only tool profile.
    assert "workerbee_v1_manifest_deploy_local" not in moved.allowed_tools


def test_gateway_disabled_agent_request_still_allows_explicit_controller_bind(
    tmp_path: Path,
) -> None:
    runtime, workspace, binding, _gateway = services(tmp_path)
    target_repo = tmp_path / "other"
    git_repo(target_repo)
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    policy = WorkerBeeWorkspacePolicyService(store, environ={})
    policy.set_policy(
        agent_id=None,
        policy="scoped-workbench",
        request_mode="disabled",
        allowed_roots=[str(tmp_path)],
        managed_scratch_root=None,
        profile_label="Controller only",
        updated_by="test",
    )
    gateway = WorkerBeeGatewayService(
        tmp_path / "gateway-policy",
        runtime,
        workspace,
        workspace_policy=policy,
    )
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_OBSERVE,
        workspace_binding_id=binding.binding_id,
    )

    with pytest.raises(WorkerBeeGatewayError) as disabled:
        gateway.transition_workspace(lease, {"cwd": str(target_repo)})
    assert disabled.value.code == "WORKERBEE_WORKSPACE_REQUEST_DISABLED"

    moved, _binding, changed = gateway.transition_workspace(
        lease,
        {"cwd": str(target_repo)},
        controller_approved=True,
        requested_by="controller",
    )
    assert changed is True
    assert moved.project == "other"


def test_gateway_transition_revert_restores_prior_binding(tmp_path: Path) -> None:
    runtime, workspace, binding, _gateway = services(tmp_path)
    target_repo = tmp_path / "other"
    git_repo(target_repo)
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    policy = WorkerBeeWorkspacePolicyService(store, environ={})
    policy.set_policy(
        agent_id=None,
        policy="scoped-workbench",
        request_mode="automatic",
        allowed_roots=[str(tmp_path)],
        managed_scratch_root=None,
        profile_label="Workbench",
        updated_by="test",
    )
    path_policy = policy.resolve_path_domain(
        agent_id="demo-agent",
        source_root=binding.source_root,
    )
    selected = runtime.selected()
    assert selected is not None
    binding = workspace.prepare(
        runtime=selected,
        project=binding.project,
        source_root=binding.source_root,
        allowed_host_root=path_policy.allowed_host_root,
        workspace_policy_digest=path_policy.policy_digest,
    )
    gateway = WorkerBeeGatewayService(
        tmp_path / "gateway-policy",
        runtime,
        workspace,
        workspace_policy=policy,
    )
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_REVIEW,
        workspace_binding_id=binding.binding_id,
    )
    moved, _moved_binding, _changed = gateway.transition_workspace(
        lease, {"cwd": str(target_repo)}
    )
    transition = policy.list_transitions("demo-agent")[0]

    restored, restored_binding = gateway.revert_transition(
        transition["transition_id"], reverted_by="controller"
    )

    assert restored.workspace_binding_id == binding.binding_id
    assert restored_binding == binding
    assert restored.profile == WORKERBEE_PROFILE_REVIEW
    assert policy.get_transition(transition["transition_id"])["status"] == "reverted"


def test_gateway_rejects_tools_outside_profile(tmp_path: Path) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    with pytest.raises(WorkerBeeGatewayError) as denied:
        gateway.prepare_arguments(
            lease, "workerbee_v1_manifest_deploy_remote_k1s", {}
        )
    assert denied.value.code == "WORKERBEE_TOOL_NOT_ALLOWED"


def test_gateway_k1s_profile_evidence_is_read_only_and_exactly_scoped(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    local_lease, _token = gateway.issue(
        agent_id="local-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    review_lease, _token = gateway.issue(
        agent_id="review-agent",
        codex_session_id="thread-2",
        profile=WORKERBEE_PROFILE_REVIEW,
        workspace_binding_id=binding.binding_id,
    )

    assert WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE not in WORKERBEE_MUTATING_TOOLS
    for lease in (local_lease, review_lease):
        assert WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE in lease.allowed_tools
        for operation in WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATIONS:
            arguments = {
                "operation": operation,
                "profile": "k1s-core",
                "component": "runtime",
            }
            assert gateway.prepare_arguments(
                lease,
                WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE,
                arguments,
            ) == arguments

    with pytest.raises(WorkerBeeGatewayError) as internal:
        gateway.prepare_arguments(
            review_lease,
            WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE,
            {"operation": "bootstrap"},
        )
    assert internal.value.code == (
        "WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATION_INVALID"
    )

    for invalid in (
        {"operation": "status", "project": "other"},
        {"operation": "status", "profile": 1},
        {"operation": "status", "component": False},
    ):
        with pytest.raises(WorkerBeeGatewayError) as malformed:
            gateway.prepare_arguments(
                review_lease,
                WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE,
                invalid,
            )
        assert malformed.value.code == (
            "WORKERBEE_K1S_PROFILE_EVIDENCE_ARGUMENT_INVALID"
        )


def test_gateway_tool_surface_rejects_missing_and_quarantines_unknown_without_silent_drop(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    with pytest.raises(WorkerBeeGatewayError) as missing:
        gateway.resolve_tool_surface(lease, list(lease.requested_tools[:-1]))
    assert missing.value.code == "WORKERBEE_TOOL_SURFACE_INCOMPATIBLE"
    assert "missing=" in missing.value.message

    effective = gateway.resolve_tool_surface(
        lease,
        [*lease.requested_tools, "workerbee_v1_backend_extension"],
    )
    assert "workerbee_v1_backend_extension" not in effective
    assert set(effective) == set(lease.requested_tools)
    with pytest.raises(WorkerBeeGatewayError) as denied:
        gateway.prepare_arguments(lease, "workerbee_v1_backend_extension", {})
    assert denied.value.code == "WORKERBEE_TOOL_NOT_ALLOWED"


def test_gateway_revalidates_trusted_direct_bind_before_source_consuming_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runtime, workspace, binding, gateway = services(tmp_path)
    direct_binding = replace(
        binding,
        source_mode="trusted-direct-bind",
        workspace_strategy="trusted_direct_bind",
    )
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    direct_lease = replace(lease, source_mode="trusted-direct-bind")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(workspace, "load", lambda _binding_id: direct_binding)
    monkeypatch.setattr(
        workspace,
        "revalidate_trusted_direct",
        lambda selected, runtime: calls.append((selected.binding_id, runtime.backend)),
    )

    gateway.prepare_arguments(
        direct_lease,
        "workerbee_v1_project_status",
        {},
    )
    gateway.prepare_arguments(
        direct_lease,
        "workerbee_v1_capabilities",
        {},
    )

    assert calls == [(binding.binding_id, "oss")]


def test_gateway_local_deploy_allows_scoped_restart_only_for_mutating_profile(
    tmp_path: Path,
) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    local_lease, _token = gateway.issue(
        agent_id="deploy-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    observe_lease, _token = gateway.issue(
        agent_id="observe-agent",
        codex_session_id="thread-2",
        profile=WORKERBEE_PROFILE_OBSERVE,
        workspace_binding_id=binding.binding_id,
    )

    restart_args = gateway.prepare_arguments(
        local_lease,
        "workerbee_v1_workload_restart",
        {"app": "web"},
    )
    assert restart_args == {"app": "web", "project": "demo"}
    assert "workerbee_v1_workload_restart" in WORKERBEE_MUTATING_TOOLS

    with pytest.raises(WorkerBeeGatewayError) as denied:
        gateway.prepare_arguments(
            observe_lease,
            "workerbee_v1_workload_restart",
            {"app": "web"},
        )
    assert denied.value.code == "WORKERBEE_TOOL_NOT_ALLOWED"


def test_gateway_generation_change_requires_rebind(tmp_path: Path) -> None:
    runtime, _workspace, binding, gateway = services(tmp_path)
    lease, token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )
    runtime.observe(
        {
            "backend": "oss",
            "endpoint": "http://127.0.0.1:8765/mcp",
            "server_name": "K1S WorkerBee",
            "server_version": "1.30.0",
        },
        force_generation=True,
    )

    with pytest.raises(WorkerBeeGatewayError) as stale:
        gateway.validate(lease.lease_id, token)
    assert stale.value.code == "WORKERBEE_BACKEND_REBIND_REQUIRED"


@pytest.mark.asyncio
async def test_gateway_tracks_active_mutations(tmp_path: Path) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    async with gateway.mutation(lease, "workerbee_v1_manifest_deploy_local"):
        assert gateway.impact()["mutation_count"] == 1
    assert gateway.impact()["mutation_count"] == 0


@pytest.mark.asyncio
async def test_gateway_tracks_workload_restart_as_mutation(tmp_path: Path) -> None:
    _runtime, _workspace, binding, gateway = services(tmp_path)
    lease, _token = gateway.issue(
        agent_id="demo-agent",
        codex_session_id="thread-1",
        profile=WORKERBEE_PROFILE_LOCAL_DEPLOY,
        workspace_binding_id=binding.binding_id,
    )

    async with gateway.mutation(lease, "workerbee_v1_workload_restart"):
        assert gateway.impact()["mutation_count"] == 1
    assert gateway.impact()["mutation_count"] == 0


def test_gateway_api_prepares_workspace_and_issues_one_time_token(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "oss",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee",
                    "server_version": "1.30.0",
                    "config_path": "/tmp/selector.env",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        registered = client.post(
            "/v1/agents/register",
            json={
                "agent_id": "demo-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_mcp_profile": "local-deploy",
                    "workerbee_source_mode": "native-direct",
                },
            },
        )
        assert registered.status_code == 200

        prepared = client.post(
            "/v2/agents/demo-agent/workerbee/workspaces",
            json={},
        )
        assert prepared.status_code == 200
        binding = prepared.json()
        assert binding["backend"] == "oss"
        assert binding["runtime_workspace_path"] == str(repo)

        issued = client.post(
            "/v2/agents/demo-agent/workerbee/leases",
            json={
                "codex_session_id": "thread-1",
                "profile": "local-deploy",
                "workspace_binding_id": binding["binding_id"],
            },
        )
        assert issued.status_code == 200
        lease_payload = issued.json()
        assert lease_payload["token"].startswith("apbx_")
        assert lease_payload["gateway_url"].endswith(
            f"/workerbee-mcp/{lease_payload['lease']['lease_id']}"
        )
        receipt = (
            tmp_path
            / "workerbee-runtime"
            / "gateway"
            / "leases"
            / f"{lease_payload['lease']['lease_id']}.json"
        ).read_text(encoding="utf-8")
        assert lease_payload["token"] not in receipt

        successor = client.post(
            "/v2/agents/demo-agent/workerbee/leases",
            json={
                "codex_session_id": "thread-2",
                "profile": "local-deploy",
                "workspace_binding_id": binding["binding_id"],
            },
        )
        assert successor.status_code == 200
        successor_payload = successor.json()
        assert successor_payload["lease"]["lease_id"] != (
            lease_payload["lease"]["lease_id"]
        )
        assert app.state.workerbee_gateway.load(
            lease_payload["lease"]["lease_id"]
        ).status == "revoked"
        metadata = app.state.store.get_agent("demo-agent")["metadata"]
        assert metadata["workerbee_gateway_lease_id"] == (
            successor_payload["lease"]["lease_id"]
        )
        assert [
            item.lease_id for item in app.state.workerbee_gateway.active_leases()
        ] == [successor_payload["lease"]["lease_id"]]

        revoked = client.delete(
            f"/v2/agents/demo-agent/workerbee/leases/{successor_payload['lease']['lease_id']}"
        )
        assert revoked.status_code == 200
        assert revoked.json()["status"] == "revoked"


def test_gateway_api_snapshot_import_uses_effective_source_policy(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    helper = tmp_path / "workspace-helper"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o700)
    app = create_app(
        ServerConfig(
            db_path=tmp_path / "pbx.sqlite",
            workerbee_trusted_direct_helper_bin=helper,
        )
    )

    active = {
        "ready": True,
        "backend": "platform_debug",
        "endpoint": "http://127.0.0.1:8765/mcp",
        "server_name": "K1S WorkerBee Debug",
        "server_version": "2.3.0rc2",
    }

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {"active": active}

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        binding_id = command[command.index("--binding-id") + 1]
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "backend": "platform_debug",
                    "runtime_workspace_path": f"/workspace/imports/{binding_id}",
                    "content_sha256": hashlib.sha256(binding_id.encode()).hexdigest(),
                    "source_commit": subprocess.run(
                        ["git", "rev-parse", "HEAD"],
                        cwd=repo,
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip(),
                    "source_dirty": False,
                    "receipt_path": f"/private/{binding_id}.json",
                }
            ),
            stderr="",
        )

    app.state.workerbee_switcher = Selector()
    app.state.workerbee_workspaces.runner = runner
    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "snapshot-agent",
                "project": "demo",
                "metadata": {"cwd": str(repo)},
            },
        ).status_code == 200

        prepared = client.post(
            "/v2/agents/snapshot-agent/workerbee/workspaces",
            json={"source_mode": "snapshot-import"},
        )

        assert prepared.status_code == 200
        assert prepared.json()["source_mode"] == "snapshot-import"
        assert prepared.json()["runtime_workspace_path"].startswith(
            "/workspace/imports/"
        )


def test_gateway_api_rejects_source_policy_mismatch_and_constrained_state(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "oss",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "WorkerBee OSS",
                    "server_version": "2.3.0rc2",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "policy-agent",
                "project": "demo",
                "metadata": {"cwd": str(repo)},
            },
        ).status_code == 200
        mismatch = client.post(
            "/v2/agents/policy-agent/workerbee/workspaces",
            json={"source_mode": "native-direct"},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["detail"]["code"] == (
            "WORKERBEE_SOURCE_MODE_POLICY_MISMATCH"
        )

        selected = client.put(
            "/v2/agents/policy-agent/workerbee/access-profile",
            json={"source_mode": "native-direct"},
        )
        assert selected.status_code == 200
        prepared = client.post(
            "/v2/agents/policy-agent/workerbee/workspaces",
            json={"source_mode": "native-direct"},
        )
        assert prepared.status_code == 200
        assert prepared.json()["source_mode"] == "native-direct"

        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "constrained-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_source_mode": "trusted-direct-bind",
                },
            },
        ).status_code == 200
        constrained = client.post(
            "/v2/agents/constrained-agent/workerbee/workspaces",
            json={
                "source_mode": "trusted-direct-bind",
                "trusted_direct_bind_receipt_id": "unused-receipt",
                "trusted_direct_bind_receipt_sha256": "a" * 64,
            },
        )
        assert constrained.status_code == 409
        assert constrained.json()["detail"]["code"] == (
            "WORKERBEE_SOURCE_MODE_CEILING"
        )


def test_gateway_api_trusted_direct_bind_is_disabled_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    monkeypatch.setenv(
        "AGENT_PBX_WORKERBEE_SOURCE_MODE_CEILING_JSON",
        json.dumps(["snapshot-import", "trusted-direct-bind"]),
    )
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "platform_debug",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee Debug",
                    "server_version": "2.3.0rc2",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "direct-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_source_mode": "trusted-direct-bind",
                },
            },
        ).status_code == 200
        readback = client.get(
            "/v2/agents/direct-agent/workerbee/access-profile"
        )
        assert readback.status_code == 200
        assert readback.json()["trusted_direct_bind"]["enabled"] is False

        prepared = client.post(
            "/v2/agents/direct-agent/workerbee/workspaces",
            json={
                "source_mode": "trusted-direct-bind",
                "trusted_direct_bind_receipt_id": "missing-receipt",
                "trusted_direct_bind_receipt_sha256": "a" * 64,
            },
        )

        assert prepared.status_code == 409
        assert prepared.json()["detail"]["code"] == (
            "WORKERBEE_TRUSTED_DIRECT_BIND_VERIFIER_UNAVAILABLE"
        )


def test_gateway_api_admits_fully_configured_trusted_direct_bind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    helper = tmp_path / "trusted-direct-helper"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o700)
    receipt_root = tmp_path / "receipts"
    monkeypatch.setenv(
        "AGENT_PBX_WORKERBEE_SOURCE_MODE_CEILING_JSON",
        json.dumps(["snapshot-import", "trusted-direct-bind"]),
    )
    app = create_app(
        ServerConfig(
            db_path=tmp_path / "pbx.sqlite",
            workerbee_trusted_direct_helper_bin=helper,
            workerbee_trusted_direct_receipt_root=receipt_root,
            workerbee_trusted_direct_approved_roots=(repo,),
            workerbee_trusted_direct_administrator_ceiling=True,
        )
    )
    active = {
        "ready": True,
        "backend": "platform_debug",
        "endpoint": "http://127.0.0.1:8765/mcp",
        "server_name": "K1S WorkerBee Debug",
        "server_version": "2.3.0rc2",
    }

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {"active": active}

    app.state.workerbee_switcher = Selector()
    legacy = WorkerBeeRuntimeRegistry(app.state.workerbee_runtime.state_root)
    selected = legacy.observe(active)
    receipt_id, receipt_sha256, runner = trusted_direct_api_receipt(
        source=repo,
        selected=selected,
        helper=helper,
        receipt_root=receipt_root,
    )
    assert app.state.workerbee_workspaces.trusted_direct_verifier is not None
    app.state.workerbee_workspaces.trusted_direct_verifier.runner = runner

    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "direct-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_source_mode": "trusted-direct-bind",
                },
            },
        ).status_code == 200
        readback = client.get(
            "/v2/agents/direct-agent/workerbee/access-profile"
        )
        assert readback.json()["trusted_direct_bind"] == {
            "configured": True,
            "enabled": True,
            "helper_configured": True,
            "receipt_store_configured": True,
            "approved_root_count": 1,
            "administrator_ceiling": True,
        }

        prepared = client.post(
            "/v2/agents/direct-agent/workerbee/workspaces",
            json={
                "source_mode": "trusted-direct-bind",
                "trusted_direct_bind_receipt_id": receipt_id,
                "trusted_direct_bind_receipt_sha256": receipt_sha256,
            },
        )

        assert prepared.status_code == 200
        assert prepared.json()["source_mode"] == "trusted-direct-bind"
        assert prepared.json()["helper_receipt_id"] == receipt_id
        assert prepared.json()["helper_receipt_sha256"] == receipt_sha256
        assert prepared.json()["helper_adapter_receipt_sha256"] != receipt_sha256
        assert prepared.json()["capability_evidence_sha256"] not in {
            receipt_sha256,
            prepared.json()["helper_adapter_receipt_sha256"],
        }


def test_gateway_api_enforces_effective_profile_for_trusted_and_review_leases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    active = {
        "ready": True,
        "backend": "oss",
        "endpoint": "http://127.0.0.1:8765/mcp",
        "server_name": "WorkerBee OSS",
        "server_version": "2.3.0rc2",
    }

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {"active": active}

    monkeypatch.delenv("AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING", raising=False)
    denied_app = create_app(ServerConfig(db_path=tmp_path / "denied.sqlite"))
    denied_app.state.workerbee_switcher = Selector()
    with TestClient(denied_app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "denied-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_mcp_profile": "trusted-workbench",
                    "workerbee_source_mode": "native-direct",
                },
            },
        ).status_code == 200
        binding = client.post(
            "/v2/agents/denied-agent/workerbee/workspaces",
            json={"source_mode": "native-direct"},
        ).json()
        denied = client.post(
            "/v2/agents/denied-agent/workerbee/leases",
            json={
                "profile": "trusted-workbench",
                "workspace_binding_id": binding["binding_id"],
            },
        )
        assert denied.status_code == 409
        assert denied.json()["detail"]["code"] == (
            "WORKERBEE_ACCESS_PROFILE_POLICY_MISMATCH"
        )

    monkeypatch.setenv(
        "AGENT_PBX_WORKERBEE_ACCESS_PROFILE_CEILING",
        "trusted-workbench",
    )
    allowed_app = create_app(ServerConfig(db_path=tmp_path / "allowed.sqlite"))
    allowed_app.state.workerbee_switcher = Selector()
    with TestClient(allowed_app) as client:
        for agent_id, metadata in (
            (
                "trusted-agent",
                {
                    "cwd": str(repo),
                    "workerbee_mcp_profile": "trusted-workbench",
                    "workerbee_source_mode": "native-direct",
                },
            ),
            (
                "review-agent",
                {
                    "cwd": str(repo),
                    "access_mode": "review_readonly",
                    "workerbee_source_mode": "native-direct",
                },
            ),
        ):
            assert client.post(
                "/v1/agents/register",
                json={
                    "agent_id": agent_id,
                    "project": "demo",
                    "metadata": metadata,
                },
            ).status_code == 200

        trusted_binding = client.post(
            "/v2/agents/trusted-agent/workerbee/workspaces",
            json={"source_mode": "native-direct"},
        ).json()
        trusted = client.post(
            "/v2/agents/trusted-agent/workerbee/leases",
            json={
                "profile": "trusted-workbench",
                "workspace_binding_id": trusted_binding["binding_id"],
            },
        )
        assert trusted.status_code == 200
        assert trusted.json()["lease"]["profile"] == "trusted-workbench"

        review_binding = client.post(
            "/v2/agents/review-agent/workerbee/workspaces",
            json={"source_mode": "native-direct"},
        ).json()
        review_denied = client.post(
            "/v2/agents/review-agent/workerbee/leases",
            json={
                "profile": "local-deploy",
                "workspace_binding_id": review_binding["binding_id"],
            },
        )
        assert review_denied.status_code == 409
        assert review_denied.json()["detail"]["code"] == (
            "WORKERBEE_ACCESS_PROFILE_POLICY_MISMATCH"
        )
        review = client.post(
            "/v2/agents/review-agent/workerbee/leases",
            json={
                "profile": "review-readonly",
                "workspace_binding_id": review_binding["binding_id"],
            },
        )
        assert review.status_code == 200
        assert review.json()["lease"]["profile"] == "review-readonly"


def test_gateway_api_manages_workspace_policy_and_controller_transition(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "git" / "first"
    target = tmp_path / "git" / "second"
    repo.parent.mkdir()
    git_repo(repo)
    git_repo(target)
    nested = target / "service"
    nested.mkdir()
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "oss",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee",
                    "server_version": "1.30.0",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "demo-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_mcp_profile": "local-deploy",
                    "workerbee_source_mode": "native-direct",
                },
            },
        ).status_code == 200
        binding = client.post(
            "/v2/agents/demo-agent/workerbee/workspaces", json={}
        ).json()
        issued = client.post(
            "/v2/agents/demo-agent/workerbee/leases",
            json={
                "codex_session_id": "thread-1",
                "profile": "local-deploy",
                "workspace_binding_id": binding["binding_id"],
            },
        )
        assert issued.status_code == 200

        saved = client.put(
            "/v2/agents/demo-agent/workerbee/workspace-policy",
            json={
                "policy": "scoped-workbench",
                "request_mode": "automatic",
                "allowed_roots": [str(tmp_path / "git")],
                "managed_scratch_root": str(tmp_path / "git" / ".scratch"),
                "profile_label": "Test Workbench",
            },
        )
        assert saved.status_code == 200
        assert saved.json()["effective"]["profile_label"] == "Test Workbench"
        current_policy_digest = saved.json()["effective_digest"]

        preview = client.post(
            "/v2/agents/demo-agent/workerbee/workspace-transitions/preview",
            json={"cwd": str(nested)},
        )
        assert preview.status_code == 200
        assert preview.json()["target"]["working_subpath"] == "service"
        applied = client.post(
            "/v2/agents/demo-agent/workerbee/workspace-transitions",
            json={"cwd": str(nested)},
        )
        assert applied.status_code == 200
        assert applied.json()["changed"] is True
        assert applied.json()["lease"]["project"] == "second"
        assert applied.json()["workspace_binding"]["binding_id"] != binding["binding_id"]
        assert applied.json()["workspace_binding"]["path_domain"][
            "workspace_policy_digest"
        ] == current_policy_digest
        assert applied.json()["workspace_binding"]["path_domain"][
            "allowed_host_root"
        ] == str((tmp_path / "git").resolve())
        transitions = client.get(
            "/v2/agents/demo-agent/workerbee/workspace-transitions"
        )
        assert transitions.status_code == 200
        assert transitions.json()[0]["status"] == "applied"

        reverted = client.post(
            "/v2/agents/demo-agent/workerbee/workspace-transitions/"
            f"{transitions.json()[0]['transition_id']}/revert"
        )
        assert reverted.status_code == 409
        assert reverted.json()["detail"]["code"] == (
            "WORKERBEE_WORKSPACE_POLICY_DIGEST_DRIFT"
        )


def test_gateway_api_manages_backend_aware_snapshot_policy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    (repo / "site-output").mkdir()
    (repo / "site-output" / "index.html").write_text("demo\n", encoding="utf-8")
    (repo / "site-output" / "app.css").write_text("body{}\n", encoding="utf-8")
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "platform_debug",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee Debug",
                    "server_version": "1.30.0",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        app.state.workerbee_runtime.observe(Selector().status()["active"])
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "demo-agent",
                "project": "demo",
                "metadata": {"cwd": str(repo)},
            },
        ).status_code == 200

        initial = client.get(
            "/v2/agents/demo-agent/workerbee/snapshot-policy"
        )
        assert initial.status_code == 200
        assert initial.json()["applicable"] is True
        assert initial.json()["effective"]["policy"] == "tracked"

        saved = client.put(
            "/v2/agents/demo-agent/workerbee/snapshot-policy",
            json={
                "source_root": str(repo),
                "policy": "safe-working-tree",
                "include_paths": [],
                "profile_label": "Trusted test",
            },
        )
        assert saved.status_code == 200
        assert saved.json()["effective"]["policy"] == "safe-working-tree"

        preview = client.get(
            "/v2/agents/demo-agent/workerbee/snapshot-policy/preview"
        )
        assert preview.status_code == 200
        assert preview.json()["selection"]["include_paths"] == ["site-output"]

        inherited = client.delete(
            "/v2/agents/demo-agent/workerbee/snapshot-policy"
        )
        assert inherited.status_code == 200
        assert inherited.json()["effective"]["policy"] == "tracked"


def test_gateway_api_requires_explicit_access_profile_and_restart(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))
    legacy = WorkerBeeRuntimeRegistry(app.state.workerbee_runtime.state_root)
    legacy.observe(
        {
            "backend": "oss",
            "endpoint": "http://127.0.0.1:8765/mcp",
            "server_name": "WorkerBee OSS",
            "server_version": "2.3.0rc2",
        }
    )
    catalog_fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "workerbee_tool_catalogs_rc2.json").read_text(
            encoding="utf-8"
        )
    )

    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "demo-agent",
                "project": "demo",
                "metadata": {"cwd": str(repo)},
            },
        ).status_code == 200

        initial = client.get(
            "/v2/agents/demo-agent/workerbee/access-profile"
        )
        assert initial.status_code == 200
        assert initial.json()["effective_profile"] == "local-deploy"
        assert initial.json()["source_mode"] == "snapshot-import"
        assert initial.json()["selected_backend"] == "oss"
        contract = initial.json()["tool_surface_contract"]
        assert set(contract["required_tools"]).issubset(catalog_fixture["oss_tools"])
        assert contract["reviewed_optional_tools"] == []
        assert contract["unknown_backend_tool_policy"] == "quarantine-deny-and-warn"

        empty = client.put(
            "/v2/agents/demo-agent/workerbee/access-profile",
            json={},
        )
        assert empty.status_code == 409
        assert empty.json()["detail"]["code"] == "WORKERBEE_POLICY_EMPTY_UPDATE"

        saved = client.put(
            "/v2/agents/demo-agent/workerbee/access-profile",
            json={
                "access_profile": "local-deploy",
                "source_mode": "native-direct",
            },
        )
        assert saved.status_code == 200
        assert saved.json()["effective_profile"] == "local-deploy"
        assert saved.json()["source_mode"] == "native-direct"
        assert saved.json()["execution_lane"] == "interactive-gateway"
        assert saved.json()["requires_restart_on_change"] is True

        agent = app.state.store.get_agent("demo-agent")
        assert agent is not None
        assert agent["metadata"]["workerbee_mcp_profile"] == "local-deploy"
        assert agent["metadata"]["workerbee_source_mode"] == "native-direct"

        direct_bind = client.put(
            "/v2/agents/demo-agent/workerbee/access-profile",
            json={"source_mode": "trusted-direct-bind"},
        )
        assert direct_bind.status_code == 409
        assert direct_bind.json()["detail"]["code"] == (
            "WORKERBEE_SOURCE_MODE_CEILING"
        )

        controlled = client.put(
            "/v2/agents/demo-agent/workerbee/access-profile",
            json={"execution_lane": "controlled-run"},
        )
        assert controlled.status_code == 409
        assert controlled.json()["detail"]["code"] == (
            "WORKERBEE_CONTROLLED_RUN_AUTHORITY_SEPARATE"
        )

        with pytest.raises(WorkerBeeCutoverError, match="differs from committed selection"):
            app.state.workerbee_runtime.observe(
                {
                    "backend": "platform_debug",
                    "endpoint": "http://127.0.0.1:9876/mcp",
                    "server_name": "WorkerBee Platform Debug",
                    "server_version": "2.3.0rc2",
                }
            )
        readback = client.get("/v2/agents/demo-agent/workerbee/access-profile")
        assert readback.status_code == 200
        assert readback.json()["selected_backend"] == "oss"
        assert app.state.workerbee_runtime.cutover.posture()["admission"] == "recovery_required"


@pytest.mark.parametrize(
    "profile",
    [WORKERBEE_PROFILE_OBSERVE, WORKERBEE_PROFILE_REVIEW],
)
def test_gateway_api_allows_pre_registration_read_only_launch_candidates(
    tmp_path: Path,
    profile: str,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "oss",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee",
                    "server_version": "1.30.0",
                    "config_path": "/tmp/selector.env",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        prepared = client.post(
            "/v2/agents/new-launch/workerbee/workspaces",
            json={
                "project": "demo",
                "source_root": str(repo),
                "source_mode": "native-direct",
            },
        )
        assert prepared.status_code == 200

        issued = client.post(
            "/v2/agents/new-launch/workerbee/leases",
            json={
                "profile": profile,
                "workspace_binding_id": prepared.json()["binding_id"],
            },
        )
        assert issued.status_code == 200
        assert issued.json()["lease"]["profile"] == profile


def test_gateway_api_rejects_pre_registration_local_deploy_candidate(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "oss",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee",
                    "server_version": "1.30.0",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        prepared = client.post(
            "/v2/agents/new-launch/workerbee/workspaces",
            json={
                "project": "demo",
                "source_root": str(repo),
                "source_mode": "native-direct",
            },
        )
        assert prepared.status_code == 200

        issued = client.post(
            "/v2/agents/new-launch/workerbee/leases",
            json={
                "profile": WORKERBEE_PROFILE_LOCAL_DEPLOY,
                "workspace_binding_id": prepared.json()["binding_id"],
            },
        )
        assert issued.status_code == 409
        assert issued.json()["detail"]["code"] == "WORKERBEE_ACCESS_PROFILE_UNAPPROVED"


def test_selected_appliance_status_requires_binding_without_host_cli_fallback(
    tmp_path: Path,
) -> None:
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "platform_debug",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee Debug",
                    "server_version": "1.30.0",
                }
            }

    class HostCliMustNotRun:
        def status_for_agent(self, _agent):  # type: ignore[no-untyped-def]
            raise AssertionError("host OSS CLI status must not be merged into appliance status")

    app.state.workerbee_switcher = Selector()
    app.state.workerbee = HostCliMustNotRun()
    with TestClient(app) as client:
        app.state.workerbee_runtime.observe(Selector().status()["active"])
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "debug-agent",
                "project": "demo",
                "metadata": {"cwd": str(tmp_path)},
            },
        ).status_code == 200

        response = client.get("/v1/agents/debug-agent/workerbee")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status_source"] == "selected_mcp"
        assert payload["selected_runtime"]["backend"] == "platform_debug"
        assert payload["error"]["code"] == "WORKERBEE_WORKSPACE_BINDING_REQUIRED"


def test_selected_appliance_status_uses_bound_selected_mcp(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))
    calls: list[tuple[str, str, dict[str, object]]] = []

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "platform_debug",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee Debug",
                    "server_version": "1.30.0",
                }
            }

    class Binding:
        project = "demo"

        def public_dict(self):  # type: ignore[no-untyped-def]
            return {
                "binding_id": "wb-binding-refreshed",
                "project": self.project,
                "backend": "platform_debug",
                "runtime_workspace_path": "/workspace/imports/wb-binding-refreshed",
            }

    class Workspaces:
        def load(self, binding_id):  # type: ignore[no-untyped-def]
            assert binding_id == "wb-binding-refreshed"
            return Binding()

        def verify_runtime(self, _binding, runtime):  # type: ignore[no-untyped-def]
            assert runtime.backend == "platform_debug"

    class Gateway:
        def impact(self):  # type: ignore[no-untyped-def]
            return {"active_leases": [], "active_mutations": {}, "mutation_count": 0}

        def load(self, lease_id):  # type: ignore[no-untyped-def]
            assert lease_id == "lease-1"

            class Lease:
                agent_id = "debug-agent"
                status = "active"
                revoked_at = None
                workspace_binding_id = "wb-binding-refreshed"
                backend = selection.backend
                backend_generation = selection.generation
                backend_instance_id = selection.instance_id
                backend_fingerprint = selection.fingerprint
                expires_at = None
                source_mode = "snapshot-import"

            return Lease()

        def current_binding(self, lease_id, *, reconcile_metadata):  # type: ignore[no-untyped-def]
            assert reconcile_metadata is False
            return self.load(lease_id), Binding()

    class HostCliMustNotRun:
        def status_for_agent(self, _agent):  # type: ignore[no-untyped-def]
            raise AssertionError("host OSS CLI status must not be merged into appliance status")

    async def selected_call(endpoint, tool, arguments):  # type: ignore[no-untyped-def]
        calls.append((endpoint, tool, arguments))
        return {
            "data": {
                "mode": "lazy",
                "project_status": {
                    "running": False,
                    "status_kind": "ready",
                    "state_dir": "/var/lib/workerbee/demo",
                },
            }
        }

    monkeypatch.setattr("agent_pbx.api.call_workerbee_mcp_tool", selected_call)
    app.state.workerbee_switcher = Selector()
    app.state.workerbee_workspaces = Workspaces()
    app.state.workerbee_gateway = Gateway()
    app.state.workerbee = HostCliMustNotRun()
    with TestClient(app) as client:
        selection = app.state.workerbee_runtime.observe(Selector().status()["active"])
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "debug-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(tmp_path),
                    "workerbee_workspace_binding_id": "wb-binding-old",
                    "workerbee_gateway_lease_id": "lease-1",
                },
            },
        ).status_code == 200

        response = client.get("/v1/agents/debug-agent/workerbee")
        assert response.status_code == 200
        payload = response.json()
        assert payload["available"] is True
        assert payload["status_source"] == "selected_mcp"
        assert payload["selected_runtime"]["gateway"]["projection_stale"] is True
        assert payload["workspace_binding"]["runtime_workspace_path"] == (
            "/workspace/imports/wb-binding-refreshed"
        )
        assert calls == [
            (
                "http://127.0.0.1:8765/mcp",
                "workerbee_v1_project_status",
                {"project": "demo"},
            )
        ]


def test_active_gateway_use_reconciles_same_lease_metadata_and_denies_foreign_lease(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    class Selector:
        def status(self):  # type: ignore[no-untyped-def]
            return {
                "active": {
                    "ready": True,
                    "backend": "oss",
                    "endpoint": "http://127.0.0.1:8765/mcp",
                    "server_name": "K1S WorkerBee",
                    "server_version": "1.30.0",
                }
            }

    app.state.workerbee_switcher = Selector()
    with TestClient(app) as client:
        assert client.post(
            "/v1/agents/register",
            json={
                "agent_id": "demo-agent",
                "project": "demo",
                "metadata": {
                    "cwd": str(repo),
                    "workerbee_mcp_profile": "local-deploy",
                    "workerbee_source_mode": "native-direct",
                },
            },
        ).status_code == 200
        prepared = client.post(
            "/v2/agents/demo-agent/workerbee/workspaces", json={}
        )
        assert prepared.status_code == 200
        binding = prepared.json()
        issued = client.post(
            "/v2/agents/demo-agent/workerbee/leases",
            json={
                "codex_session_id": "thread-1",
                "profile": "local-deploy",
                "workspace_binding_id": binding["binding_id"],
            },
        )
        assert issued.status_code == 200
        lease_id = issued.json()["lease"]["lease_id"]
        app.state.store.merge_agent_metadata(
            "demo-agent",
            {
                "workerbee_workspace_binding_id": "wb-stale-binding",
                "workerbee_path_domain_receipt_sha256": "f" * 64,
            },
        )

        lease, current = app.state.workerbee_gateway.current_binding(lease_id)
        metadata = app.state.store.get_agent("demo-agent")["metadata"]
        assert lease.workspace_binding_id == current.binding_id == binding["binding_id"]
        assert metadata["workerbee_workspace_binding_id"] == binding["binding_id"]
        assert metadata["workerbee_path_domain_receipt_sha256"] == (
            current.path_domain.receipt_sha256
        )
        assert metadata["workerbee_allowed_host_root"] == str(repo.resolve())

        app.state.store.merge_agent_metadata(
            "demo-agent",
            {"workerbee_gateway_lease_id": "foreign-lease"},
        )
        with pytest.raises(WorkerBeeGatewayError) as failure:
            app.state.workerbee_gateway.current_binding(lease_id)
        assert failure.value.code == "WORKERBEE_BINDING_LEASE_DRIFT"

        app.state.store.merge_agent_metadata(
            "demo-agent",
            {
                "workerbee_gateway_lease_id": lease_id,
                "workerbee_mcp_profile": "trusted-workbench",
                "workerbee_workspace_policy_digest": "e" * 64,
            },
        )
        with pytest.raises(WorkerBeeGatewayError) as stale_policy:
            app.state.workerbee_gateway.current_binding(lease_id)
        assert stale_policy.value.code == "WORKERBEE_WORKSPACE_POLICY_DIGEST_DRIFT"
        assert (
            app.state.workerbee_gateway.load(lease_id).workspace_binding_id
            == binding["binding_id"]
        )
