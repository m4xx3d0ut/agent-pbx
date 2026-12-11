from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from agent_pbx.api import create_app
from agent_pbx.codex_cli import CodexModelOption
from agent_pbx.config import ServerConfig
from agent_pbx.managed_runtime import ManagedRuntimeService
from agent_pbx.mcp_inventory import (
    MCP_TOOL_MANIFEST_METADATA_KEY,
    MCP_TOOL_MANIFEST_STORE_KEY,
)
from agent_pbx.runtime_tmux import (
    MAX_GENERATED_UNIX_SOCKET_PATH_BYTES,
    RuntimeTmuxPane,
    resolve_runtime_tmux_server,
)
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store


def model(slug: str, *levels: str) -> CodexModelOption:
    return CodexModelOption(
        slug=slug,
        display_name=slug,
        default_reasoning_level=levels[0],
        supported_reasoning_levels=levels,
        service_tiers=(),
        default_service_tier="",
        visibility="list",
        shell_type="responses",
        supported_in_api=True,
        supports_verbosity=True,
    )


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path.resolve()


def service(store: Store, root: Path) -> ManagedRuntimeService:
    return ManagedRuntimeService(
        store,
        project_roots=(root,),
        codex_bin="/usr/bin/codex-test",
        tmux_bin="tmux-test",
        catalog_loader=lambda _command: (
            model("gpt-6.2-sol", "medium", "high", "xhigh", "max", "ultra"),
        ),
    )


def test_project_discovery_and_launch_preview_are_git_scoped(tmp_path: Path) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    (root / "plain").mkdir()
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    manifest_digest = "c" * 64
    store.set_system_metadata_json(
        MCP_TOOL_MANIFEST_STORE_KEY,
        {"schema_version": 1, "tool_count": 71, "sha256": manifest_digest},
    )
    runtime = service(store, root)

    projects = runtime.discover_projects()
    assert [item["path"] for item in projects] == [str(repo)]
    preview = runtime.preview_launch(project_path=str(repo))
    assert preview["agent_id"] == "codex-demo"
    assert preview["model"] == "gpt-6.2-sol"
    assert preview["runtime_server"]["effective_mode"] == "dedicated"
    assert preview["command"][0] == "/usr/bin/codex-test"
    assert preview["mcp_tool_manifest_sha256"] == manifest_digest

    with pytest.raises(ValueError, match="outside approved roots"):
        runtime.preview_launch(project_path=str(init_repo(tmp_path / "other")))


def test_project_discovery_marks_active_owner_and_refuses_duplicate(tmp_path: Path) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(
        AgentRegisterRequest(
            agent_id="existing",
            project="demo",
            metadata={"cwd": str(repo)},
        )
    )
    runtime = service(store, root)
    project = runtime.discover_projects()[0]
    assert project["owned_by"] == ["existing"]
    assert project["available"] is False
    with pytest.raises(ValueError, match="already owned"):
        runtime.preview_launch(project_path=str(repo), agent_id="new")


def test_managed_launch_atomically_registers_agent_and_mapping(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    manifest_digest = "c" * 64
    store.set_system_metadata_json(
        MCP_TOOL_MANIFEST_STORE_KEY,
        {"schema_version": 1, "tool_count": 71, "sha256": manifest_digest},
    )
    runtime = service(store, root)
    commands: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        if argv[0] == "tmux-test":
            commands.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "%17\n", "")
        return real_run(argv, **kwargs)

    pane = RuntimeTmuxPane(
        session_name="agent-pbx-codex-demo-12345678",
        window_id="@1",
        window_name="codex",
        pane_id="%17",
        pane_pid=123,
        cwd=str(repo),
        current_command="codex",
        title="demo",
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.subprocess.run", fake_run)
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.ensure_dedicated_runtime_server",
        lambda _identity: True,
    )
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.restore_dedicated_runtime_exit_policy",
        lambda _identity: None,
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.validate_tmux_socket", lambda _path: (True, ""))
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.list_runtime_panes",
        lambda _identity: (pane,) if commands else (),
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.process_start_ticks", lambda _pid: 99)
    monkeypatch.setattr(runtime, "_runtime_session_name", lambda _agent_id: pane.session_name)
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.managed_tmux_launch_environment",
        lambda env, *_args, **_kwargs: {**env, "PATH": "/private/bin:/usr/bin"},
    )

    result = runtime.launch(
        project_path=str(repo),
        token="secret",
        source_codex_session_id="source-session-1",
    )

    assert result["launched"] is True
    assert store.get_agent("codex-demo")["metadata"]["tmux_pane_id"] == "%17"  # type: ignore[index]
    assert store.get_tmux_runtime_mapping("codex-demo")["process_start_ticks"] == 99  # type: ignore[index]
    assert any("AGENT_PBX_AGENT_ID=codex-demo" in item for item in commands[0])
    assert any("AGENT_PBX_REPORTING_AGENT_ID=codex-demo" in item for item in commands[0])
    assert any("AGENT_PBX_AGENT_TYPE=caller" in item for item in commands[0])
    assert any("AGENT_PBX_AGENT_PROJECT=demo" in item for item in commands[0])
    assert any(f"AGENT_PBX_CWD={repo}" in item for item in commands[0])
    assert any("AGENT_PBX_PBX_MODE=report" in item for item in commands[0])
    assert any(
        "AGENT_PBX_WORKERBEE_MCP_PROFILE=local-deploy" in item
        for item in commands[0]
    )
    assert any("AGENT_PBX_SOURCE_CODEX_SESSION_ID=source-session-1" in item for item in commands[0])
    assert any("AGENT_PBX_MANAGED_BOOTSTRAP_ID=" in item for item in commands[0])
    assert any("CODEX_NON_INTERACTIVE=1" in item for item in commands[0])
    assert any("AGENT_PBX_CODEX_MODEL=gpt-6.2-sol" in item for item in commands[0])
    assert any("AGENT_PBX_CODEX_REASONING_EFFORT=medium" in item for item in commands[0])
    assert any("AGENT_PBX_CODEX_REASONING_SUMMARY=detailed" in item for item in commands[0])
    assert any("AGENT_PBX_CODEX_VERBOSITY=high" in item for item in commands[0])
    assert any(
        f"AGENT_PBX_MCP_TOOL_MANIFEST_SHA256={manifest_digest}" in item
        for item in commands[0]
    )
    assert any("PATH=/private/bin:/usr/bin" in item for item in commands[0])
    assert commands[0][-1].startswith("exec ")
    assert "check_for_update_on_startup=false" in commands[0][-1]
    assert "mcp_servers.agent-pbx=" in commands[0][-1]
    assert "default_tools_approval_mode" in commands[0][-1]
    assert "pbx_register_agent" in commands[0][-1]
    assert "pbx_report_turn" in commands[0][-1]
    assert "source_codex_session_id: source-session-1" in commands[0][-1]
    metadata = store.get_agent("codex-demo")["metadata"]  # type: ignore[index]
    assert metadata["managed_bootstrap_state"] == "delivered"
    assert metadata["source_codex_session_id"] == "source-session-1"
    assert metadata["workerbee_mcp_profile"] == "local-deploy"
    assert metadata["workerbee_profile_intent"]["profile"] == "local-deploy"
    assert metadata[MCP_TOOL_MANIFEST_METADATA_KEY] == manifest_digest
    mapping = store.get_tmux_runtime_mapping("codex-demo")
    assert mapping is not None
    assert mapping["metadata"][MCP_TOOL_MANIFEST_METADATA_KEY] == manifest_digest

    repeated = runtime.launch(
        project_path=str(repo),
        token="secret",
        source_codex_session_id="source-session-1",
    )
    assert repeated["launched"] is False
    assert repeated["idempotent"] is True
    assert len(commands) == 1


def test_managed_launch_failure_kills_session_without_orphan_agent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    runtime = service(store, root)
    calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        if argv[0] == "tmux-test":
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "%17\n", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr("agent_pbx.managed_runtime.subprocess.run", fake_run)
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.ensure_dedicated_runtime_server",
        lambda _identity: True,
    )
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.restore_dedicated_runtime_exit_policy",
        lambda _identity: None,
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.validate_tmux_socket", lambda _path: (True, ""))
    monkeypatch.setattr("agent_pbx.managed_runtime.list_runtime_panes", lambda _identity: ())
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.managed_tmux_launch_environment",
        lambda env, *_args, **_kwargs: dict(env),
    )

    with pytest.raises(RuntimeError, match="not visible"):
        runtime.launch(project_path=str(repo))

    assert store.get_agent("codex-demo") is None
    assert any("kill-session" in call for call in calls)


def test_existing_caller_rehydration_preview_preserves_identity_and_refuses_fork_source(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "private")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(
        AgentRegisterRequest(
            agent_id="legacy-private",
            project="private",
            metadata={
                "cwd": str(repo),
                "codex_session_id": "shared-session",
                "durable_reference": "preserve-me",
            },
        )
    )
    store.register_agent(
        AgentRegisterRequest(
            agent_id="operator-0",
            project="operator",
            agent_type="operator",
            metadata={"cwd": str(repo), "codex_session_id": "shared-session"},
        )
    )
    runtime = service(store, root)
    monkeypatch.setattr("agent_pbx.managed_runtime.list_runtime_panes", lambda _identity: ())

    preview = runtime.preview_rehydrate(agent_id="legacy-private", mode="fresh")

    assert preview["eligible"] is True
    assert preview["source_codex_session_id"] is None
    assert preview["historical_codex_session_id"] == "shared-session"
    assert preview["historical_session_owner_ids"] == [
        "legacy-private",
        "operator-0",
    ]
    assert preview["co_owners"] == ["operator-0"]
    assert len(preview["preview_token"]) == 64

    fork_preview = runtime.preview_rehydrate(
        agent_id="legacy-private",
        mode="fork_source",
    )
    assert fork_preview["eligible"] is False
    assert any("fork capability" in item for item in fork_preview["blockers"])


def test_existing_caller_rehydration_applies_atomically_with_fresh_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "private")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(
        AgentRegisterRequest(
            agent_id="legacy-private",
            project="private",
            metadata={
                "cwd": str(repo),
                "codex_session_id": "historical-session",
                "durable_reference": "preserve-me",
            },
        )
    )
    runtime = service(store, root)
    commands: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        if argv[0] == "tmux-test":
            commands.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "%19\n", "")
        return real_run(argv, **kwargs)

    pane = RuntimeTmuxPane(
        session_name=runtime._runtime_session_name("legacy-private"),
        window_id="@19",
        window_name="codex",
        pane_id="%19",
        pane_pid=919,
        cwd=str(repo),
        current_command="codex",
        title="private",
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.subprocess.run", fake_run)
    monkeypatch.setattr("agent_pbx.managed_runtime.list_runtime_panes", lambda _identity: ())
    preview = runtime.preview_rehydrate(agent_id="legacy-private", mode="fresh")
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.ensure_dedicated_runtime_server",
        lambda _identity: True,
    )
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.restore_dedicated_runtime_exit_policy",
        lambda _identity: None,
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.validate_tmux_socket", lambda _path: (True, ""))
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.list_runtime_panes",
        lambda _identity: (pane,) if commands else (),
    )
    monkeypatch.setattr("agent_pbx.managed_runtime.process_start_ticks", lambda _pid: 77)
    monkeypatch.setattr(
        "agent_pbx.managed_runtime.managed_tmux_launch_environment",
        lambda env, *_args, **_kwargs: dict(env),
    )

    result = runtime.rehydrate(
        agent_id="legacy-private",
        preview_token=preview["preview_token"],
        mode="fresh",
        token="secret",
    )

    assert result["rehydrated"] is True
    agent = store.get_agent("legacy-private")
    assert agent is not None
    assert agent["metadata"]["durable_reference"] == "preserve-me"
    assert "codex_session_id" not in agent["metadata"]
    assert agent["metadata"]["rehydration_previous_codex_session_id"] == (
        "historical-session"
    )
    mapping = store.get_tmux_runtime_mapping("legacy-private")
    assert mapping is not None
    assert mapping["pane_id"] == "%19"
    assert mapping["metadata"]["managed_rehydration"] is True
    assert not any(" resume " in command[-1] for command in commands)


def test_existing_caller_rehydration_rejects_stale_preview_before_launch(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "private")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(
        AgentRegisterRequest(
            agent_id="legacy-private",
            project="private",
            metadata={"cwd": str(repo)},
        )
    )
    runtime = service(store, root)
    monkeypatch.setattr("agent_pbx.managed_runtime.list_runtime_panes", lambda _identity: ())
    with pytest.raises(ValueError, match="preview token"):
        runtime.rehydrate(
            agent_id="legacy-private",
            preview_token="0" * 64,
        )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux unavailable")
def test_managed_launch_on_real_dedicated_tmux_server(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("AGENT_PBX_TMUX_RUNTIME_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("SHELL", "/bin/false")
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    fake_codex = tmp_path / "codex-test"
    fake_codex.write_text("#!/bin/sh\nwhile :; do sleep 1; done\n", encoding="utf-8")
    fake_codex.chmod(0o755)
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    runtime = ManagedRuntimeService(
        store,
        project_roots=(root,),
        codex_bin=str(fake_codex),
        tmux_bin=shutil.which("tmux") or "tmux",
        catalog_loader=lambda _command: (
            model("gpt-6.2-sol", "medium", "high", "xhigh", "max", "ultra"),
        ),
    )

    result = runtime.launch(project_path=str(repo))
    mapping = result["runtime_mapping"]
    try:
        assert mapping["state"] == "ready"
        expected_socket = resolve_runtime_tmux_server("dedicated").socket_path
        assert mapping["socket_path"] == expected_socket
        assert (
            len(os.fsencode(mapping["socket_path"]))
            <= MAX_GENERATED_UNIX_SOCKET_PATH_BYTES
        )
        assert mapping["pane_pid"]
        assert store.get_agent("codex-demo") is not None
    finally:
        subprocess.run(
            [
                shutil.which("tmux") or "tmux",
                "-S",
                mapping["socket_path"],
                "kill-session",
                "-t",
                mapping["session_name"],
            ],
            capture_output=True,
        )


def test_runtime_migration_snapshot_results_and_rollback(tmp_path: Path) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    store.register_agent(
        AgentRegisterRequest(
            agent_id="agent-a",
            project="demo",
            metadata={"cwd": str(repo), "codex_session_id": "thread-a", "model": "old"},
        )
    )
    store.set_agent_starred("agent-a", starred=True)
    store.upsert_tmux_runtime_mapping(
        entity_id="agent-a",
        server_mode="dedicated",
        server_id="server-a",
        socket_path="/tmp/server-a.sock",
        session_name="runtime-a",
        pane_id="%1",
        cwd=str(repo),
        state="ready",
    )
    runtime = service(store, root)

    preview = runtime.preview_migration(target_cli_version="0.200.0")
    assert preview["eligible_count"] == 1
    batch_id = preview["batch_id"]
    recorded = runtime.record_migration_results(
        batch_id,
        [{"agent_id": "agent-a", "status": "complete", "pane_id": "%1"}],
    )
    assert recorded["status"] == "complete"

    changed = store.get_agent("agent-a")
    assert changed is not None
    store.register_agent(
        AgentRegisterRequest(
            agent_id="agent-a",
            project="demo",
            metadata={**changed["metadata"], "model": "new"},
        )
    )
    store.upsert_tmux_runtime_mapping(
        entity_id="agent-a",
        server_mode="dedicated",
        server_id="server-a",
        socket_path="/tmp/server-a.sock",
        session_name="runtime-a",
        pane_id="%9",
        cwd=str(repo),
        state="ready",
    )
    rolled_back = runtime.rollback_migration(batch_id)
    assert rolled_back["restored"] == [{"agent_id": "agent-a", "status": "restored"}]
    assert store.get_agent("agent-a")["metadata"]["model"] == "old"  # type: ignore[index]
    assert store.get_tmux_runtime_mapping("agent-a")["pane_id"] == "%1"  # type: ignore[index]


def test_runtime_migration_blocks_duplicate_session_aliases(tmp_path: Path) -> None:
    root = tmp_path / "git"
    repo_a = init_repo(root / "a")
    repo_b = init_repo(root / "b")
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    for agent_id, repo, agent_type in (
        ("caller-alias", repo_a, "caller"),
        ("operator-0", repo_b, "operator"),
    ):
        store.register_agent(
            AgentRegisterRequest(
                agent_id=agent_id,
                project=repo.name,
                agent_type=agent_type,
                metadata={"cwd": str(repo), "codex_session_id": "shared-session"},
            )
        )
        store.set_agent_starred(agent_id, starred=True)
    store.upsert_tmux_runtime_mapping(
        entity_id="operator-0",
        server_mode="dedicated",
        server_id="server-a",
        socket_path="/tmp/server-a.sock",
        session_name="runtime-operator-0",
        pane_id="%1",
        cwd=str(repo_b),
        state="ready",
    )

    preview = service(store, root).preview_migration(target_cli_version="0.200.0")
    candidates = {item["agent_id"]: item for item in preview["candidates"]}

    assert candidates["operator-0"]["eligible"] is True
    assert candidates["caller-alias"]["eligible"] is False
    assert "owned by migration candidate operator-0" in "; ".join(
        candidates["caller-alias"]["blockers"]
    )


def test_managed_runtime_api_discovers_projects_and_persists_migration(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = tmp_path / "git"
    repo = init_repo(root / "demo")
    monkeypatch.setenv("AGENT_PBX_PROJECT_ROOTS", str(root))
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite", token="secret"))
    app.state.managed_runtime.catalog_loader = lambda _command: (
        model("gpt-6.2-sol", "medium", "high", "xhigh", "max", "ultra"),
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer secret"}

    manifest = client.get("/v2/mcp/tool-manifest", headers=headers)
    assert manifest.status_code == 200
    assert manifest.json()["tool_count"] >= 1
    assert len(manifest.json()["sha256"]) == 64

    discovered = client.get("/v2/projects/discover", headers=headers)
    assert discovered.status_code == 200
    assert discovered.json()["projects"][0]["path"] == str(repo)
    preview = client.post(
        "/v2/agents/managed-launch/preview",
        headers=headers,
        json={
            "project_path": str(repo),
            "source_codex_session_id": "source-session-api",
        },
    )
    assert preview.status_code == 200
    assert preview.json()["agent_id"] == "codex-demo"
    assert preview.json()["source_codex_session_id"] == "source-session-api"
    assert preview.json()["workerbee_profile"] == "local-deploy"
    assert "check_for_update_on_startup=false" in preview.json()["command"]

    denied = client.post(
        "/v2/agents/managed-launch/preview",
        headers=headers,
        json={
            "project_path": str(repo),
            "workerbee_profile": "trusted-workbench",
        },
    )
    assert denied.status_code == 422

    external = init_repo(tmp_path / "fixture" / "copied-worktree")
    outside = client.post(
        "/v2/agents/managed-launch/preview",
        headers=headers,
        json={"project_path": str(external), "agent_id": "codex-fixture"},
    )
    assert outside.status_code == 409
    detail = outside.json()["detail"]
    assert detail["code"] == "MANAGED_PROJECT_OUTSIDE_APPROVED_ROOTS"
    assert detail["approved_roots"] == [str(root)]
    assert "pinned checkout" in detail["next_action"]
    assert app.state.store.get_agent("codex-fixture") is None

    register = client.post(
        "/v1/agents/register",
        headers=headers,
        json={
            "agent_id": "agent-a",
            "project": "demo",
            "metadata": {"cwd": str(repo), "codex_session_id": "thread-a"},
        },
    )
    assert register.status_code == 200
    migration = client.post(
        "/v2/runtime-migrations/preview",
        headers=headers,
        json={"agent_ids": ["agent-a"], "target_cli_version": "0.200.0"},
    )
    assert migration.status_code == 200
    assert migration.json()["blocked_count"] == 0
    assert migration.json()["eligible_count"] == 1
    listed = client.get("/v2/runtime-migrations", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["batches"][0]["batch_id"] == migration.json()["batch_id"]


def test_api_propagates_configured_codex_command_to_managed_runtime(
    tmp_path: Path,
) -> None:
    app = create_app(
        ServerConfig(
            db_path=tmp_path / "pbx.sqlite",
            codex_bin="/opt/agent-pbx/demo-codex",
        )
    )

    assert app.state.managed_runtime.codex_bin == "/opt/agent-pbx/demo-codex"
