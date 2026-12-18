from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path

import uvicorn

from . import __version__
from .agent import (
    agent_instructions_markdown,
    install_agent_instructions,
    runbook_markdown,
)
from .api import create_app, create_token_helper_app
from .config import (
    ServerConfig,
    WORKERBEE_TRUSTED_DIRECT_HELPER_ENV,
    WORKERBEE_TRUSTED_DIRECT_RECEIPT_ROOT_ENV,
    env_optional_path,
    env_workerbee_trusted_direct_admin_ceiling,
    env_workerbee_trusted_direct_roots,
    env_workerbee_trusted_direct_runtime_prefix,
)
from .compat import POLLING_ENV, compatibility_flag
from .codex_theme import (
    install_managed_codex_theme,
    managed_codex_theme_status,
    render_managed_codex_theme_status,
)
from .codex.event_bridge import (
    CODEX_EVENT_BRIDGE_BIN_ENV,
    CODEX_EVENT_BRIDGE_TRANSPORT_ENV,
    env_bridge_enabled,
    env_bridge_poll_seconds,
)
from .doctor import doctor_json, doctor_markdown, run_platform_doctor
from .dev_harness import (
    build_harness_plan,
    harness_status,
    load_harness_manifest,
    purge_harness,
    render_harness,
    resolve_harness_manifest,
    run_in_harness,
    start_harness,
    stop_harness,
)
from .envfile import load_user_env_defaults
from .joplin import (
    env_joplin_config,
)
from .pull_requests import env_pull_request_config
from .issues import env_issue_config
from .workerbee_edge_config import EDGE_CONFIG_ERROR
from .mcp_daemon import (
    load_daemon_managed_edge,
    MCPDaemonConfig,
    config_from_args,
    lan_auth_guard,
    mcp_daemon_status,
    restart_mcp_daemon,
    start_mcp_daemon_log_monitor_from_env,
    start_mcp_daemon,
    stop_mcp_daemon,
)
from .migration import (
    apply_migration,
    create_migration_backup,
    migration_dry_run,
    render_migration_result,
    rollback_migration,
    verify_migration,
)
from .remote import exec_runtime_attach, local_runtime_attach_command, ssh_attach_plan
from .sim_agent import run_sim_agent
from .sim_client import run_sim_client
from .setup_assistant import (
    apply_setup,
    build_setup_plan,
    render_setup_plan,
    resume_setup,
    rollback_setup,
)
from .workerbee_snapshot_policy import WORKERBEE_WORKFLOW_PRESETS
from .store import Store
from .tui_runtime import run_tui_recorded as run_tui
from .uat import (
    cleanup_operator_kb_flow_uat,
    compare_operator_kb_flow_uat_runs,
    codex_operator_flow_uat_matrix,
    codex_operator_flow_uat_markdown,
    operator_kb_flow_markdown,
    run_operator_kb_flow_uat,
    uat_compare_markdown,
)
from .workerbee import (
    env_workerbee_bin,
    env_workerbee_cache_seconds,
    env_workerbee_timeout_seconds,
)
from .wiki_publish import check_wiki_source, publish_wiki_stage, stage_wiki


TRUE_ENV_VALUES = {"1", "true", "yes", "on", "y", "enabled"}


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in TRUE_ENV_VALUES


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip())
    except ValueError:
        return default


def env_int_value(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def env_text(name: str, default: str) -> str:
    value = os.getenv(name, "").strip()
    return value or default


def env_text_value(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def env_path_list(name: str) -> tuple[Path, ...]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} must be a JSON list of paths") from exc
    if not isinstance(parsed, list) or any(
        not isinstance(item, str) or not item.strip() for item in parsed
    ):
        raise ValueError(f"{name} must be a JSON list of non-empty paths")
    return tuple(Path(item).expanduser() for item in parsed)


def default_host() -> str:
    return env_text("AGENT_PBX_HOST", "127.0.0.1")


def default_port() -> int:
    return env_int("AGENT_PBX_PORT", 8765)


def default_client_server() -> str:
    explicit = os.getenv("AGENT_PBX_SERVER_URL") or os.getenv("AGENT_PBX_SERVER")
    if explicit and explicit.strip():
        return explicit.strip().rstrip("/")
    return f"http://{default_host()}:{default_port()}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-pbx")
    parser.add_argument(
        "--version", action="version", version=f"agent-pbx {__version__}"
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    def add_server_flags(
        command: argparse.ArgumentParser,
        *,
        preserve_restart_defaults: bool = False,
        managed_edge: bool = True,
    ) -> None:
        host_default = (
            env_text_value("AGENT_PBX_HOST")
            if preserve_restart_defaults
            else default_host()
        )
        port_default = (
            env_int_value("AGENT_PBX_PORT")
            if preserve_restart_defaults
            else default_port()
        )
        command.add_argument("--host", default=host_default)
        command.add_argument("--port", type=int, default=port_default)
        command.add_argument("--state-root", type=Path, default=None)
        command.add_argument("--db", type=Path, default=None)
        command.add_argument("--token", default=None)
        command.add_argument("--allow-insecure-lan", action="store_true")
        command.add_argument(
            "--tls-certfile",
            type=Path,
            default=env_text_value("AGENT_PBX_TLS_CERTFILE"),
        )
        command.add_argument(
            "--tls-keyfile",
            type=Path,
            default=env_text_value("AGENT_PBX_TLS_KEYFILE"),
        )
        command.add_argument(
            "--remote-audience",
            default=env_text("AGENT_PBX_REMOTE_AUDIENCE", "agent-pbx"),
        )
        command.add_argument(
            "--remote-allowed-origin",
            action="append",
            default=None,
        )
        command.add_argument(
            "--remote-max-clients",
            type=int,
            default=env_int("AGENT_PBX_REMOTE_MAX_CLIENTS", 16),
        )
        command.add_argument(
            "--remote-message-rate",
            type=int,
            default=env_int("AGENT_PBX_REMOTE_MESSAGE_RATE", 120),
        )
        command.add_argument(
            "--remote-terminal-snapshots",
            action="store_true",
            default=env_flag("AGENT_PBX_REMOTE_TERMINAL_SNAPSHOTS"),
        )
        command.add_argument(
            "--disable-legacy-polling",
            action="store_true",
            default=None,
            help=(
                "Disable the retained v2.0 nohup polling endpoint. Native tmux "
                "and event streaming remain available."
            ),
        )
        command.add_argument(
            "--debug", action="store_true", help="Enable verbose PBX debug logs."
        )
        command.add_argument(
            "--debug-smoke",
            action="store_true",
            help=(
                "Run a five-minute TUI smoke feed from three simulated Sun Tzu agents."
            ),
        )
        command.add_argument(
            "--log-level",
            default=None,
            choices=["critical", "error", "warning", "info", "debug", "trace"],
            help="Override Uvicorn log level. Defaults to debug when --debug is set.",
        )
        if managed_edge:
            command.add_argument(
                "--workerbee-managed-edge-config",
                type=Path,
                help="Absolute path to a private WorkerBee managed-edge manifest.",
            )
        command.add_argument(
            "--workerbee-timeout",
            type=float,
            default=env_workerbee_timeout_seconds(),
            help="WorkerBee command timeout in seconds.",
        )
        command.add_argument(
            "--workerbee-cache",
            type=float,
            default=env_workerbee_cache_seconds(),
            help="WorkerBee status cache duration in seconds.",
        )

    serve = subcommands.add_parser(
        "serve", help="Run the Agent PBX HTTP/MCP service in the foreground."
    )
    add_server_flags(serve)

    agent = subcommands.add_parser(
        "agent", help="Print or install Agent PBX agent instructions."
    )
    agent_subcommands = agent.add_subparsers(dest="agent_command", required=True)
    agent_subcommands.add_parser(
        "instructions", help="Print the Agent PBX AGENTS.md block."
    )
    agent_subcommands.add_parser(
        "runbook", help="Print the Agent PBX agent usage runbook."
    )
    agent_install = agent_subcommands.add_parser(
        "install", help="Install the Agent PBX AGENTS.md block."
    )
    agent_install.add_argument("--target", type=Path, default=Path("AGENTS.md"))
    agent_install.add_argument("--check", action="store_true")
    agent_install.add_argument("--append", action="store_true")
    agent_install.add_argument("--allow-create", action="store_true")

    mcp = subcommands.add_parser("mcp", help="Manage the Agent PBX MCP daemon.")
    mcp_subcommands = mcp.add_subparsers(dest="mcp_command", required=True)
    start_mcp = mcp_subcommands.add_parser(
        "start", help="Start Agent PBX MCP in the background."
    )
    add_server_flags(start_mcp)
    start_mcp.add_argument("--timeout", type=float, default=30.0)
    stop_mcp = mcp_subcommands.add_parser(
        "stop", help="Stop the background Agent PBX MCP daemon."
    )
    stop_mcp.add_argument("--host", default=default_host())
    stop_mcp.add_argument("--port", type=int, default=default_port())
    stop_mcp.add_argument("--state-root", type=Path, default=None)
    stop_mcp.add_argument("--db", type=Path, default=None)
    stop_mcp.add_argument("--timeout", type=float, default=10.0)
    restart_mcp = mcp_subcommands.add_parser(
        "restart", help="Restart Agent PBX MCP in the background."
    )
    add_server_flags(restart_mcp, preserve_restart_defaults=True)
    restart_mcp.add_argument("--timeout", type=float, default=30.0)
    status_mcp = mcp_subcommands.add_parser(
        "status", help="Show background Agent PBX MCP status."
    )
    status_mcp.add_argument("--host", default=default_host())
    status_mcp.add_argument("--port", type=int, default=default_port())
    status_mcp.add_argument("--state-root", type=Path, default=None)
    status_mcp.add_argument("--db", type=Path, default=None)
    status_mcp.add_argument(
        "--token",
        default=None,
        help="Accepted for command symmetry; status reads local daemon metadata.",
    )
    serve_mcp = mcp_subcommands.add_parser(
        "serve", help="Serve Agent PBX MCP in the foreground."
    )
    add_server_flags(serve_mcp)

    from .agent_plugins.cli import register_parser as register_plugins_parser

    register_plugins_parser(subcommands)

    doctor = subcommands.add_parser(
        "doctor",
        help="Inspect platform, package, runtime, integration, and security readiness.",
    )
    add_server_flags(doctor, managed_edge=False)
    doctor.add_argument("--codex-bin", default=os.getenv("AGENT_PBX_TUI_CODEX_BIN", "codex"))
    doctor.add_argument("--no-service-probes", action="store_true")
    doctor.add_argument("--strict", action="store_true", help="Treat warnings as failures.")
    doctor.add_argument("--json", action="store_true")

    setup = subcommands.add_parser(
        "setup",
        help="Plan, apply, resume, or roll back a safe local workstation setup.",
    )
    setup_subcommands = setup.add_subparsers(dest="setup_command", required=True)

    def add_setup_plan_flags(command: argparse.ArgumentParser) -> None:
        command.add_argument("--config", type=Path, default=None)
        command.add_argument(
            "--project-root",
            type=Path,
            action="append",
            default=None,
            help="Approved Git parent directory; repeat for multiple roots.",
        )
        command.add_argument(
            "--runtime-server-mode",
            choices=("dedicated", "outer_if_present", "outer_required"),
            default=None,
        )
        command.add_argument("--theme", default=None)
        command.add_argument(
            "--workerbee-preset",
            choices=WORKERBEE_WORKFLOW_PRESETS,
            default=None,
            help=(
                "Configure backend-neutral WorkerBee workspace defaults; this does "
                "not switch a backend or grant deploy authority."
            ),
        )
        command.add_argument("--json", action="store_true")

    setup_plan = setup_subcommands.add_parser(
        "plan", help="Inspect dependencies and preview local config changes."
    )
    add_setup_plan_flags(setup_plan)
    setup_apply = setup_subcommands.add_parser(
        "apply", help="Atomically apply a ready setup plan with rollback evidence."
    )
    add_setup_plan_flags(setup_apply)
    for setup_command_name in ("resume", "rollback"):
        setup_command = setup_subcommands.add_parser(
            setup_command_name,
            help=(
                "Resume an interrupted setup transaction."
                if setup_command_name == "resume"
                else "Restore the config state saved before the latest setup apply."
            ),
        )
        setup_command.add_argument("--config", type=Path, default=None)
        setup_command.add_argument("--json", action="store_true")

    harness = subcommands.add_parser(
        "harness",
        help="Manage an isolated Agent PBX development and UAT harness.",
    )
    harness_subcommands = harness.add_subparsers(
        dest="harness_command", required=True
    )

    def add_harness_identity_flags(command: argparse.ArgumentParser) -> None:
        command.add_argument("--root", type=Path, default=None)
        command.add_argument("--run-id", required=True)

    for command_name in ("plan", "start"):
        command = harness_subcommands.add_parser(
            command_name,
            help=(
                "Preview a new isolated harness."
                if command_name == "plan"
                else "Create and start a new isolated harness."
            ),
        )
        add_harness_identity_flags(command)
        command.add_argument("--source-root", type=Path, default=Path.cwd())
        command.add_argument("--port", type=int, default=None)
        command.add_argument("--tmux-bin", default="tmux")
        command.add_argument(
            "--workerbee-backend",
            choices=("fixture", "oss-local", "platform-debug-bound"),
            default="fixture",
        )
        if command_name == "start":
            command.add_argument("--no-tmux", action="store_true")
            command.add_argument(
                "--allow-platform-debug",
                action="store_true",
                help="Authorize staging a task-owned binding for a live platform-debug endpoint.",
            )
            command.add_argument(
                "--workerbee-workspace-path",
                type=Path,
                default=None,
                help="WorkerBee-visible path after the snapshot is staged under its import root.",
            )
    for command_name in ("status", "stop"):
        command = harness_subcommands.add_parser(command_name)
        add_harness_identity_flags(command)
    harness_run = harness_subcommands.add_parser(
        "run", help="Run one command inside an existing isolated harness."
    )
    add_harness_identity_flags(harness_run)
    harness_run.add_argument("argv", nargs=argparse.REMAINDER)
    harness_purge = harness_subcommands.add_parser(
        "purge", help="Delete a stopped isolated harness and its artifacts."
    )
    add_harness_identity_flags(harness_purge)
    harness_purge.add_argument(
        "--confirm",
        required=True,
        help="Must exactly match --run-id.",
    )

    from .source_references import add_parser as add_references_parser

    add_references_parser(subcommands)

    wiki = subcommands.add_parser(
        "wiki", help="Check, stage, or explicitly publish the project wiki."
    )
    wiki_subcommands = wiki.add_subparsers(dest="wiki_command", required=True)
    wiki_check = wiki_subcommands.add_parser(
        "check", help="Validate versioned wiki source without external access."
    )
    wiki_check.add_argument("--source", type=Path, default=Path("docs/wiki"))
    wiki_check.add_argument("--json", action="store_true")
    wiki_stage = wiki_subcommands.add_parser(
        "stage", help="Create deterministic, reviewable wiki publication artifacts."
    )
    wiki_stage.add_argument("--source", type=Path, default=Path("docs/wiki"))
    wiki_stage.add_argument("--output", type=Path, default=Path("artifacts/wiki-stage"))
    wiki_stage.add_argument(
        "--repository-url", default="https://github.com/m4xx3d0ut/agent-pbx"
    )
    wiki_stage.add_argument("--revision", default="main")
    wiki_stage.add_argument("--json", action="store_true")
    wiki_publish = wiki_subcommands.add_parser(
        "publish", help="Publish a reviewed stage to an explicit Git wiki remote."
    )
    wiki_publish.add_argument(
        "--stage", type=Path, default=Path("artifacts/wiki-stage")
    )
    wiki_publish.add_argument("--remote", required=True)
    wiki_publish.add_argument(
        "--branch",
        default=None,
        help="Target branch; defaults to the remote wiki's advertised HEAD.",
    )
    wiki_publish.add_argument("--confirm", required=True)
    wiki_publish.add_argument("--work-root", type=Path, default=None)
    wiki_publish.add_argument("--json", action="store_true")

    codex = subcommands.add_parser("codex", help="Manage Codex integration assets.")
    codex_subcommands = codex.add_subparsers(dest="codex_command", required=True)
    codex_theme = codex_subcommands.add_parser(
        "theme", help="Inspect or install the managed Codex syntax theme."
    )
    codex_theme_subcommands = codex_theme.add_subparsers(
        dest="codex_theme_command", required=True
    )
    for command_name in ("status", "install"):
        command = codex_theme_subcommands.add_parser(command_name)
        command.add_argument("--codex-home", type=Path, default=None)
        command.add_argument("--json", action="store_true")
        if command_name == "install":
            command.add_argument("--force", action="store_true")

    migrate = subcommands.add_parser(
        "migrate",
        help="Back up, simulate, apply, verify, or roll back a v2 state migration.",
    )
    migrate_subcommands = migrate.add_subparsers(dest="migrate_command", required=True)

    def add_migration_state_flags(command: argparse.ArgumentParser) -> None:
        command.add_argument("--state-root", type=Path, default=None)
        command.add_argument("--db", type=Path, default=None)
        command.add_argument("--json", action="store_true")

    migrate_dry = migrate_subcommands.add_parser(
        "dry-run", help="Simulate migration against a temporary database copy."
    )
    add_migration_state_flags(migrate_dry)
    migrate_backup = migrate_subcommands.add_parser(
        "backup", help="Create a consistent database and local-config backup."
    )
    add_migration_state_flags(migrate_backup)
    migrate_backup.add_argument("--retention-days", type=int, default=7)
    migrate_backup.add_argument("--database-only", action="store_true")
    migrate_apply = migrate_subcommands.add_parser(
        "apply", help="Back up and apply the current additive schema migration."
    )
    add_migration_state_flags(migrate_apply)
    migrate_apply.add_argument("--retention-days", type=int, default=7)
    migrate_verify = migrate_subcommands.add_parser(
        "verify", help="Verify schema, integrity, foreign keys, and required tables."
    )
    add_migration_state_flags(migrate_verify)
    migrate_rollback = migrate_subcommands.add_parser(
        "rollback", help="Restore a verified migration backup while the daemon is stopped."
    )
    add_migration_state_flags(migrate_rollback)
    migrate_rollback.add_argument("--backup", type=Path, required=True)
    migrate_rollback.add_argument("--restore-config", action="store_true")
    migrate_rollback.add_argument("--retention-days", type=int, default=7)
    migrate_rollback.add_argument(
        "--confirm",
        required=True,
        help="Must be exactly RESTORE; a safety backup is created first.",
    )

    tui = subcommands.add_parser("tui", help="Run the Agent PBX TUI.")
    tui.add_argument("--server", default=default_client_server())
    tui.add_argument("--token", default=os.getenv("AGENT_PBX_TOKEN"))

    runtime = subcommands.add_parser("runtime", help="Attach to PBX-managed runtimes.")
    runtime_subcommands = runtime.add_subparsers(dest="runtime_command", required=True)
    runtime_attach = runtime_subcommands.add_parser(
        "attach",
        help="Attach this terminal to one local PBX-managed tmux runtime.",
    )
    runtime_attach.add_argument("--entity", required=True)
    runtime_attach.add_argument("--read-only", action="store_true")
    runtime_attach.add_argument("--state-root", type=Path, default=None)
    runtime_attach.add_argument("--db", type=Path, default=None)

    remote = subcommands.add_parser("remote", help="Build secure remote-client helpers.")
    remote_subcommands = remote.add_subparsers(dest="remote_command", required=True)
    remote_ssh = remote_subcommands.add_parser(
        "ssh-attach",
        help="Print an SSH command that attaches natively on the PBX host.",
    )
    remote_ssh.add_argument("--host", required=True)
    remote_ssh.add_argument("--entity", required=True)
    remote_ssh.add_argument("--read-only", action="store_true")
    remote_ssh.add_argument("--state-root", type=Path, default=None)
    remote_ssh.add_argument("--json", action="store_true")

    uat = subcommands.add_parser(
        "uat", help="Run operator workflow user-acceptance checks."
    )
    uat_subcommands = uat.add_subparsers(dest="uat_command", required=True)
    operator_kb_flow = uat_subcommands.add_parser(
        "operator-kb-flow",
        help="Exercise the operator KB, handoff, preflight, and alert-suppression flow.",
    )
    operator_kb_flow.add_argument("--server", default=default_client_server())
    operator_kb_flow.add_argument("--token", default=os.getenv("AGENT_PBX_TOKEN"))
    operator_kb_flow.add_argument("--project", default="agent-pbx-kb-sim")
    operator_kb_flow.add_argument("--tmux-sink", action="store_true")
    operator_kb_flow.add_argument("--tmux-session", default=None)
    operator_kb_flow.add_argument("--controlled-cwd", type=Path, default=None)
    operator_kb_flow.add_argument("--no-cleanup", action="store_true")
    operator_kb_flow.add_argument("--timeout", type=float, default=20.0)
    operator_kb_flow.add_argument("--state-root", type=Path, default=None)
    operator_kb_flow.add_argument("--tmux-bin", default="tmux")
    operator_kb_flow.add_argument(
        "--stage",
        default=None,
        help="Run one logical UAT stage plus its setup dependencies.",
    )
    operator_kb_flow.add_argument(
        "--from-stage",
        default=None,
        help="Run from one logical UAT stage through the final stage, plus setup dependencies.",
    )
    operator_kb_flow.add_argument(
        "--skip-tmux",
        action="store_true",
        help="Disable tmux delivery even if --tmux-sink is present.",
    )
    operator_kb_flow.add_argument(
        "--ci",
        action="store_true",
        help="Run the CI-safe non-tmux UAT profile with cleanup enabled.",
    )
    operator_kb_flow.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the full JSON result or Markdown summary to this path.",
    )
    operator_kb_flow.add_argument("--json", action="store_true")
    codex_operator_flow = uat_subcommands.add_parser(
        "codex-operator-flow",
        help="Print the Codex CLI/model operator spawn, fork, and review UAT matrix.",
    )
    codex_operator_flow.add_argument("--model", default="gpt-6.2-sol")
    codex_operator_flow.add_argument("--codex-cli-version", default="0.169.0")
    codex_operator_flow.add_argument("--json", action="store_true")
    codex_operator_flow.add_argument("--output", type=Path, default=None)
    uat_cleanup = uat_subcommands.add_parser(
        "cleanup", help="Retry cleanup for a persisted operator KB flow UAT run."
    )
    uat_cleanup.add_argument("--server", default=None)
    uat_cleanup.add_argument("--token", default=os.getenv("AGENT_PBX_TOKEN"))
    uat_cleanup.add_argument("--run", required=True)
    uat_cleanup.add_argument("--state-root", type=Path, default=None)
    uat_cleanup.add_argument("--timeout", type=float, default=20.0)
    uat_cleanup.add_argument("--tmux-bin", default="tmux")
    uat_cleanup.add_argument("--json", action="store_true")
    uat_cleanup.add_argument("--output", type=Path, default=None)
    uat_compare = uat_subcommands.add_parser(
        "compare", help="Compare two persisted operator KB flow UAT manifests."
    )
    uat_compare.add_argument(
        "--run",
        action="append",
        required=True,
        help="Run id to compare. Provide exactly two values in oldest-to-newest order.",
    )
    uat_compare.add_argument("--state-root", type=Path, default=None)
    uat_compare.add_argument("--json", action="store_true")
    uat_compare.add_argument("--output", type=Path, default=None)

    sim_agent = subcommands.add_parser("sim-agent", help="Run a simulated reporting agent.")
    sim_agent.add_argument("--server", default=default_client_server())
    sim_agent.add_argument("--token", default=os.getenv("AGENT_PBX_TOKEN"))
    sim_agent.add_argument("--agent-id", default="sim-agent-1")
    sim_agent.add_argument("--project", default="agent-pbx")
    sim_agent.add_argument("--once", action="store_true")
    sim_agent.add_argument("--poll-wait", type=float, default=2.0)
    sim_agent.add_argument("--transcript", type=Path, default=None)

    sim_client = subcommands.add_parser(
        "sim-client", help="Run a simulated TUI client workflow."
    )
    sim_client.add_argument("--server", default=default_client_server())
    sim_client.add_argument("--token", default=os.getenv("AGENT_PBX_TOKEN"))
    sim_client.add_argument("--agent-id", default=None)
    sim_client.add_argument("--message", default=None)
    sim_client.add_argument("--transcript", type=Path, default=None)

    demo = subcommands.add_parser(
        "demo",
        help="Inspect or run the isolated interactive Agent PBX product demo.",
    )
    demo_subcommands = demo.add_subparsers(dest="demo_command", required=True)
    demo_subcommands.add_parser(
        "contract", help="Print the versioned product-site integration contract."
    )
    demo_doctor = demo_subcommands.add_parser(
        "doctor", help="Check local browser-demo dependencies without starting services."
    )
    demo_doctor.add_argument("--tmux-bin", default="tmux")
    demo_doctor.add_argument("--json", action="store_true")
    demo_session = demo_subcommands.add_parser(
        "tui-session",
        help="Run one disposable TUI session (normally launched by the web service).",
    )
    demo_session.add_argument("--root", type=Path, default=None)
    demo_session.add_argument("--keep", action="store_true")
    demo_session.add_argument("--scenario", default="product-tour-v1")
    demo_session.add_argument("--ttl-seconds", type=int, default=900)
    demo_session.add_argument("--tmux-bin", default="tmux")
    demo_session.add_argument("--theme", default="cyberpunk")
    demo_session.add_argument("--layout", default="adaptive")
    demo_web = demo_subcommands.add_parser(
        "web", help="Serve a new isolated Agent PBX TUI for each browser connection."
    )
    demo_web.add_argument("--host", default="127.0.0.1")
    demo_web.add_argument("--port", type=int, default=8000)
    demo_web.add_argument("--public-url", default=None)
    demo_web.add_argument("--allowed-origin", action="append", default=None)
    demo_web.add_argument("--allow-public-bind", action="store_true")
    demo_web.add_argument("--max-sessions", type=int, default=8)
    demo_web.add_argument("--session-ttl-seconds", type=int, default=900)
    demo_web.add_argument("--tmux-bin", default="tmux")
    demo_web.add_argument("--debug", action="store_true")

    token_helper = subcommands.add_parser(
        "token-helper", help="Run a short-lived token pairing helper."
    )
    token_helper.add_argument("--host", default="127.0.0.1")
    token_helper.add_argument("--port", type=int, default=8766)
    token_helper.add_argument("--state-root", type=Path, default=None)
    token_helper.add_argument("--db", type=Path, default=None)
    token_helper.add_argument("--ttl", type=int, default=120)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_user_env_defaults()
    args = build_parser().parse_args(argv)
    if args.command in {"plugins", "plugin-agents"}:
        from .agent_plugins.cli import run_cli as run_plugins_cli

        return run_plugins_cli(args)
    if args.command == "references":
        from .source_references import run as run_references

        try:
            return run_references(args)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"References unavailable: {error}", file=sys.stderr)
            return 2
    if args.command == "demo":
        from .demo.contract import public_demo_contract
        from .demo.policy import PublicDemoPolicyError
        from .demo.session import (
            DemoSessionConfig,
            DemoSessionError,
            run_demo_tui_session,
        )
        from .demo.web import (
            DemoWebDependencyError,
            public_demo_doctor,
            render_public_demo_doctor,
            serve_public_demo,
        )

        try:
            if args.demo_command == "contract":
                print(json.dumps(public_demo_contract(), indent=2, sort_keys=True))
                return 0
            if args.demo_command == "doctor":
                result = public_demo_doctor(tmux_bin=args.tmux_bin)
                print(
                    json.dumps(result, indent=2, sort_keys=True)
                    if args.json
                    else render_public_demo_doctor(result)
                )
                return 0 if result["ok"] else 1
            if args.demo_command == "tui-session":
                return run_demo_tui_session(
                    DemoSessionConfig(
                        root=args.root,
                        keep=bool(args.keep),
                        scenario=args.scenario,
                        ttl_seconds=args.ttl_seconds,
                        tmux_bin=args.tmux_bin,
                        theme=args.theme,
                        layout=args.layout,
                    )
                )
            if args.demo_command == "web":
                return serve_public_demo(
                    host=args.host,
                    port=args.port,
                    public_url=args.public_url,
                    allowed_origins=tuple(args.allowed_origin or ()),
                    allow_public_bind=bool(args.allow_public_bind),
                    max_sessions=args.max_sessions,
                    session_ttl_seconds=args.session_ttl_seconds,
                    tmux_bin=args.tmux_bin,
                    debug=bool(args.debug),
                )
        except (
            DemoSessionError,
            DemoWebDependencyError,
            PublicDemoPolicyError,
            OSError,
            ValueError,
        ) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "serve":
        return _serve_foreground(args)

    if args.command == "agent":
        if args.agent_command == "instructions":
            print(agent_instructions_markdown().rstrip())
            return 0
        if args.agent_command == "runbook":
            print(runbook_markdown().rstrip())
            return 0
        if args.agent_command == "install":
            try:
                result = install_agent_instructions(
                    args.target,
                    check=args.check,
                    append=args.append,
                    allow_create=args.allow_create,
                )
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        return 0

    if args.command == "mcp":
        config = _daemon_config(args)
        if args.mcp_command == "serve":
            return _serve_foreground(args)
        if args.mcp_command == "start":
            result = start_mcp_daemon(config, timeout=args.timeout)
            _print_mcp_status(result)
            return 0 if result.get("ok", True) is not False else 1
        if args.mcp_command == "stop":
            result = stop_mcp_daemon(config, timeout=args.timeout)
            _print_mcp_status(result)
            return 0 if not result.get("error") else 1
        if args.mcp_command == "restart":
            result = restart_mcp_daemon(config, timeout=args.timeout)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result.get("ok", True) is not False else 1
        if args.mcp_command == "status":
            _print_mcp_status(mcp_daemon_status(config))
            return 0
        return 0

    if args.command == "runtime" and args.runtime_command == "attach":
        config = config_from_args(state_root=args.state_root, db_path=args.db)
        store = Store(config.resolved_db_path)
        store.init()
        try:
            command = local_runtime_attach_command(
                store,
                args.entity,
                read_only=bool(args.read_only),
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        exec_runtime_attach(command)
        return 0

    if args.command == "migrate":
        config = config_from_args(state_root=args.state_root, db_path=args.db)
        try:
            if args.migrate_command == "dry-run":
                result = migration_dry_run(config)
            elif args.migrate_command == "backup":
                result = create_migration_backup(
                    config,
                    retention_days=args.retention_days,
                    include_config=not bool(args.database_only),
                )
            elif args.migrate_command == "apply":
                result = apply_migration(
                    config,
                    retention_days=args.retention_days,
                )
            elif args.migrate_command == "verify":
                result = verify_migration(config)
            elif args.migrate_command == "rollback":
                if args.confirm != "RESTORE":
                    print("error: --confirm must be exactly RESTORE", file=sys.stderr)
                    return 2
                result = rollback_migration(
                    config,
                    args.backup,
                    restore_config=bool(args.restore_config),
                    retention_days=args.retention_days,
                )
            else:  # pragma: no cover - argparse enforces subcommands
                raise ValueError("unknown migration command")
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(
            json.dumps(result, indent=2, sort_keys=True)
            if args.json
            else render_migration_result(result)
        )
        return 0 if result.get("ok", True) else 1

    if args.command == "doctor":
        report = run_platform_doctor(
            _daemon_config(args),
            codex_command=args.codex_bin,
            probe_services=not bool(args.no_service_probes),
        )
        print(doctor_json(report) if args.json else doctor_markdown(report))
        return 1 if report.failure_count or (args.strict and report.warning_count) else 0

    if args.command == "setup":
        try:
            if args.setup_command in {"plan", "apply"}:
                plan = build_setup_plan(
                    config_path=args.config,
                    project_roots=args.project_root,
                    runtime_server_mode=args.runtime_server_mode,
                    theme=args.theme,
                    workerbee_preset=args.workerbee_preset,
                )
                if args.setup_command == "plan":
                    result = plan.public_dict()
                    rendered = render_setup_plan(plan)
                    exit_code = 0 if plan.ready else 1
                else:
                    result = apply_setup(plan)
                    rendered = json.dumps(result, indent=2, sort_keys=True)
                    exit_code = 0
            elif args.setup_command == "resume":
                result = resume_setup(args.config)
                rendered = json.dumps(result, indent=2, sort_keys=True)
                exit_code = 0
            elif args.setup_command == "rollback":
                result = rollback_setup(args.config)
                rendered = json.dumps(result, indent=2, sort_keys=True)
                exit_code = 0
            else:  # pragma: no cover - argparse enforces subcommands
                raise ValueError("unknown setup command")
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else rendered)
        return exit_code

    if args.command == "harness":
        try:
            if args.harness_command in {"plan", "start"}:
                plan = build_harness_plan(
                    source_root=args.source_root,
                    harness_root=args.root,
                    run_id=args.run_id,
                    port=args.port,
                    tmux_bin=args.tmux_bin,
                    workerbee_backend=args.workerbee_backend,
                )
                result = (
                    plan
                    if args.harness_command == "plan"
                    else start_harness(
                        plan,
                        start_tmux=not bool(args.no_tmux),
                        allow_platform_debug=bool(args.allow_platform_debug),
                        workerbee_workspace_path=args.workerbee_workspace_path,
                    )
                )
            else:
                manifest_path = resolve_harness_manifest(
                    harness_root=args.root,
                    run_id=args.run_id,
                )
                manifest = load_harness_manifest(manifest_path)
                if args.harness_command == "status":
                    result = harness_status(manifest)
                elif args.harness_command == "run":
                    argv = list(args.argv)
                    if argv[:1] == ["--"]:
                        argv = argv[1:]
                    result = run_in_harness(manifest, argv)
                elif args.harness_command == "stop":
                    result = stop_harness(manifest)
                elif args.harness_command == "purge":
                    if args.confirm != args.run_id:
                        raise ValueError("--confirm must exactly match --run-id")
                    removed = purge_harness(manifest)
                    result = {"purged": True, "path": str(removed)}
                else:  # pragma: no cover - argparse enforces subcommands
                    raise ValueError("unknown harness command")
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(render_harness(result))
        if isinstance(result, dict) and result.get("returncode"):
            return int(result["returncode"])
        return 0

    if args.command == "wiki":
        try:
            if args.wiki_command == "check":
                check = check_wiki_source(args.source)
                result = check.public_dict()
                exit_code = 0 if check.ready else 1
            elif args.wiki_command == "stage":
                result = stage_wiki(
                    args.source,
                    args.output,
                    repository_url=args.repository_url,
                    revision=args.revision,
                )
                exit_code = 0
            elif args.wiki_command == "publish":
                result = publish_wiki_stage(
                    args.stage,
                    remote=args.remote,
                    confirm=args.confirm,
                    branch=args.branch,
                    work_root=args.work_root,
                )
                exit_code = 0
            else:  # pragma: no cover - argparse enforces subcommands
                raise ValueError("unknown wiki command")
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, sort_keys=True))
        return exit_code

    if args.command == "codex" and args.codex_command == "theme":
        try:
            if args.codex_theme_command == "install":
                theme = install_managed_codex_theme(
                    codex_home=args.codex_home,
                    force=bool(args.force),
                )
            else:
                theme = managed_codex_theme_status(codex_home=args.codex_home)
        except (OSError, PermissionError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(
            json.dumps(theme.public_dict(), indent=2, sort_keys=True)
            if args.json
            else render_managed_codex_theme_status(theme)
        )
        return 0 if theme.ready else 1

    if args.command == "remote" and args.remote_command == "ssh-attach":
        try:
            plan = ssh_attach_plan(
                args.host,
                args.entity,
                read_only=bool(args.read_only),
                state_root=args.state_root,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        payload = plan.public_dict()
        print(json.dumps(payload, indent=2, sort_keys=True) if args.json else payload["shell"])
        return 0

    if args.command == "token-helper":
        config = config_from_args(state_root=args.state_root, db_path=args.db)
        store = Store(config.resolved_db_path)
        server_holder: dict[str, uvicorn.Server] = {}

        def stop_server() -> None:
            server = server_holder.get("server")
            if server is not None:
                server.should_exit = True

        app, code = create_token_helper_app(
            store, ttl_seconds=args.ttl, on_issued=stop_server
        )
        print(f"Agent PBX pairing code: {code}", flush=True)
        print("The helper exits after issuing one token.", flush=True)
        config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info")
        server = uvicorn.Server(config)
        server_holder["server"] = server
        server.run()
        return 0

    if args.command == "sim-agent":
        asyncio.run(
            run_sim_agent(
                server=args.server,
                agent_id=args.agent_id,
                project=args.project,
                token=args.token,
                once=args.once,
                poll_wait=args.poll_wait,
                transcript=args.transcript,
            )
        )
        return 0

    if args.command == "sim-client":
        asyncio.run(
            run_sim_client(
                server=args.server,
                token=args.token,
                agent_id=args.agent_id,
                message=args.message,
                transcript=args.transcript,
            )
        )
        return 0

    if args.command == "uat":
        if args.uat_command == "operator-kb-flow":
            tmux_sink = bool(args.tmux_sink)
            cleanup = not args.no_cleanup
            if args.ci:
                tmux_sink = False
                cleanup = True
            if args.skip_tmux:
                tmux_sink = False
            result = run_operator_kb_flow_uat(
                server=args.server,
                token=args.token,
                project=args.project,
                tmux_sink=tmux_sink,
                tmux_session=args.tmux_session,
                controlled_cwd=args.controlled_cwd,
                cleanup=cleanup,
                timeout=args.timeout,
                state_root=args.state_root,
                tmux_bin=args.tmux_bin,
                stage=args.stage,
                from_stage=args.from_stage,
                skip_tmux=bool(args.skip_tmux),
            )
            if args.json:
                rendered = json.dumps(result, indent=2, sort_keys=True)
            else:
                rendered = operator_kb_flow_markdown(result)
            if args.output is not None:
                _write_cli_output(args.output, _render_cli_output(args.output, result, rendered))
            print(rendered)
            return 0 if not result.get("failures") else 1
        if args.uat_command == "codex-operator-flow":
            result = codex_operator_flow_uat_matrix(
                model_slug=args.model,
                codex_cli_version=args.codex_cli_version,
            )
            if args.json:
                rendered = json.dumps(result, indent=2, sort_keys=True)
            else:
                rendered = codex_operator_flow_uat_markdown(result)
            if args.output is not None:
                _write_cli_output(args.output, _render_cli_output(args.output, result, rendered))
            print(rendered)
            return 0
        if args.uat_command == "cleanup":
            result = cleanup_operator_kb_flow_uat(
                server=args.server,
                token=args.token,
                run=args.run,
                state_root=args.state_root,
                timeout=args.timeout,
                tmux_bin=args.tmux_bin,
            )
            if args.json:
                rendered = json.dumps(result, indent=2, sort_keys=True)
            else:
                rendered = operator_kb_flow_markdown(
                    {
                        "run": result.get("run"),
                        "base": result.get("base"),
                        "project": "cleanup",
                        "failures": [],
                        "results": [
                            {
                                "stage": "cleanup",
                                "name": "retry cleanup",
                                "ok": not bool(result.get("failed_count")),
                            }
                        ],
                        "cleanup": result.get("cleanup") or [],
                    }
                )
            if args.output is not None:
                _write_cli_output(args.output, _render_cli_output(args.output, result, rendered))
            print(rendered)
            return 0 if not result.get("failed_count") else 1
        if args.uat_command == "compare":
            runs = list(args.run or [])
            if len(runs) != 2:
                print("error: uat compare requires exactly two --run values", file=sys.stderr)
                return 2
            result = compare_operator_kb_flow_uat_runs(
                run_a=runs[0],
                run_b=runs[1],
                state_root=args.state_root,
            )
            if args.json:
                rendered = json.dumps(result, indent=2, sort_keys=True)
            else:
                rendered = uat_compare_markdown(result)
            if args.output is not None:
                _write_cli_output(args.output, _render_cli_output(args.output, result, rendered))
            print(rendered)
            return 0
        return 0

    if args.command == "tui":
        run_tui(server=args.server, token=args.token)
        return 0

    raise SystemExit(f"`agent-pbx {args.command}` is not implemented yet")


def _daemon_config(args: argparse.Namespace) -> MCPDaemonConfig:
    host = getattr(args, "host", None)
    port = getattr(args, "port", None)
    if (
        getattr(args, "command", None) == "mcp"
        and getattr(args, "mcp_command", None) == "restart"
        and (host is None or port is None)
    ):
        metadata = _daemon_metadata_defaults(args)
        if host is None:
            host = metadata.get("host")
        if port is None:
            port = metadata.get("port")
    joplin_config = env_joplin_config()
    pull_request_config = env_pull_request_config()
    issue_config = env_issue_config()
    return config_from_args(
        state_root=getattr(args, "state_root", None),
        host=str(host or default_host()),
        port=int(port or default_port()),
        db_path=getattr(args, "db", None),
        token=getattr(args, "token", None) or os.getenv("AGENT_PBX_TOKEN"),
        allow_insecure_lan=bool(getattr(args, "allow_insecure_lan", False)),
        tls_certfile=getattr(args, "tls_certfile", None),
        tls_keyfile=getattr(args, "tls_keyfile", None),
        remote_audience=str(
            getattr(args, "remote_audience", None)
            or env_text("AGENT_PBX_REMOTE_AUDIENCE", "agent-pbx")
        ),
        remote_allowed_origins=tuple(
            getattr(args, "remote_allowed_origin", None)
            or [
                item.strip()
                for item in os.getenv("AGENT_PBX_REMOTE_ALLOWED_ORIGINS", "").split(",")
                if item.strip()
            ]
        ),
        remote_max_clients=int(getattr(args, "remote_max_clients", 16)),
        remote_message_rate_per_minute=int(
            getattr(args, "remote_message_rate", 120)
        ),
        remote_terminal_snapshots_enabled=bool(
            getattr(args, "remote_terminal_snapshots", False)
        ),
        legacy_polling_enabled=(
            False
            if getattr(args, "disable_legacy_polling", None)
            else compatibility_flag(POLLING_ENV)
        ),
        debug=bool(getattr(args, "debug", False)) or env_flag("AGENT_PBX_DEBUG"),
        debug_smoke=bool(getattr(args, "debug_smoke", False))
        or env_flag("AGENT_PBX_DEBUG_SMOKE"),
        log_level=getattr(args, "log_level", None),
        codex_event_bridge_enabled=env_bridge_enabled(),
        codex_event_bridge_poll_seconds=env_bridge_poll_seconds(),
        codex_event_bridge_transport=env_text(
            CODEX_EVENT_BRIDGE_TRANSPORT_ENV,
            "auto",
        ),
        codex_bin=env_text(
            CODEX_EVENT_BRIDGE_BIN_ENV,
            env_text("AGENT_PBX_TUI_CODEX_BIN", "codex"),
        ),
        evidence_exports_enabled=env_flag("AGENT_PBX_EVIDENCE_EXPORTS_ENABLED"),
        evidence_export_root=env_optional_path("AGENT_PBX_EVIDENCE_EXPORT_ROOT"),
        operator_kb_bundle_v2_enabled=env_flag(
            "AGENT_PBX_OPERATOR_KB_BUNDLE_V2_ENABLED"
        ),
        durable_helpers_enabled=env_flag("AGENT_PBX_DURABLE_HELPERS_ENABLED"),
        durable_helper_root=env_optional_path("AGENT_PBX_DURABLE_HELPER_ROOT"),
        durable_helper_proposal_roots=env_path_list(
            "AGENT_PBX_DURABLE_HELPER_PROPOSAL_ROOTS"
        ),
        durable_helper_measurements_enabled=env_flag(
            "AGENT_PBX_DURABLE_HELPER_MEASUREMENTS_ENABLED"
        ),
        dynamic_resources_enabled=env_flag(
            "AGENT_PBX_DYNAMIC_RESOURCES_ENABLED"
        ),
        workerbee_development_resources_enabled=env_flag(
            "AGENT_PBX_WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED"
        ),
        workerbee_managed_edge_config=getattr(args, "workerbee_managed_edge_config", None),
        workerbee_bin=env_workerbee_bin(),
        workerbee_timeout_seconds=getattr(
            args,
            "workerbee_timeout",
            env_workerbee_timeout_seconds(),
        ),
        workerbee_cache_seconds=getattr(
            args,
            "workerbee_cache",
            env_workerbee_cache_seconds(),
        ),
        workerbee_trusted_direct_helper_bin=env_optional_path(
            WORKERBEE_TRUSTED_DIRECT_HELPER_ENV
        ),
        workerbee_trusted_direct_receipt_root=env_optional_path(
            WORKERBEE_TRUSTED_DIRECT_RECEIPT_ROOT_ENV
        ),
        workerbee_trusted_direct_runtime_prefix=(
            env_workerbee_trusted_direct_runtime_prefix()
        ),
        workerbee_trusted_direct_approved_roots=(
            env_workerbee_trusted_direct_roots()
        ),
        workerbee_trusted_direct_administrator_ceiling=(
            env_workerbee_trusted_direct_admin_ceiling()
        ),
        pull_requests_enabled=pull_request_config.enabled,
        pull_request_merge_enabled=pull_request_config.merge_enabled,
        issues_enabled=issue_config.enabled,
        issue_close_enabled=issue_config.close_enabled,
        github_bin=pull_request_config.gh_bin,
        pull_request_timeout_seconds=pull_request_config.timeout_seconds,
        pull_request_allowed_repos=pull_request_config.allowed_repos,
        github_remote=pull_request_config.github_remote,
        github_ssh_command=pull_request_config.github_ssh_command,
        github_ssh_command_overrides=(
            pull_request_config.github_ssh_command_overrides or {}
        ),
        joplin_api_url=joplin_config.api_url,
        joplin_token=joplin_config.token,
        joplin_notebook=joplin_config.notebook,
        joplin_bin=joplin_config.joplin_bin,
        joplin_profile=joplin_config.profile,
        joplin_timeout_seconds=joplin_config.timeout_seconds,
        joplin_sync_on_write=joplin_config.sync_on_write,
        joplin_profile_owner_mode=joplin_config.profile_owner_mode,
        joplin_webdav_url=joplin_config.webdav_url,
        joplin_webdav_username=joplin_config.webdav_username,
        joplin_webdav_password=(
            os.getenv("AGENT_PBX_JOPLIN_WEBDAV_PASSWORD", "").strip() or None
        ),
    )


def _write_cli_output(path: Path, content: str) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.rstrip() + "\n", encoding="utf-8")


def _render_cli_output(path: Path, result: dict[str, object], fallback: str) -> str:
    if path.suffix.lower() == ".json":
        return json.dumps(result, indent=2, sort_keys=True)
    return fallback


def _daemon_metadata_defaults(args: argparse.Namespace) -> dict[str, object]:
    base = config_from_args(
        state_root=getattr(args, "state_root", None),
        db_path=getattr(args, "db", None),
    )
    try:
        data = json.loads(base.metadata_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    defaults: dict[str, object] = {}
    host = data.get("host")
    if isinstance(host, str) and host.strip():
        defaults["host"] = host.strip()
    try:
        port = int(data.get("port"))
    except (TypeError, ValueError):
        port = 0
    if port > 0:
        defaults["port"] = port
    return defaults


def _stock_plugin_scratch(database: Path) -> Path:
    legacy = database.parent / f".{database.name}.plugin-scopes"
    if os.path.lexists(legacy):
        return legacy
    state = database.parent / f"{database.name}.agent-plugins"
    state.mkdir(mode=0o700, exist_ok=True)
    return state / "scopes"


def _serve_foreground(args: argparse.Namespace) -> int:
    daemon_config = _daemon_config(args)
    from .agent_plugins.stock_runner import QUALIFICATION_ENV, StockLinuxRunner

    plugins_enabled = env_flag("AGENT_PBX_AGENT_PLUGINS_ENABLED")
    adopt_socket = None
    if env_flag("AGENT_PBX_MANAGED_TMUX_ADOPT"):
        socket_path = os.getenv("AGENT_PBX_TMUX_RUNTIME_SOCKET", "").strip()
        if not socket_path or not Path(socket_path).is_absolute():
            print("error: managed tmux adoption requires an absolute AGENT_PBX_TMUX_RUNTIME_SOCKET", file=sys.stderr)
            return 1
        adopt_socket = Path(socket_path)
    plugin_runner = None
    runner_receipt = os.environ.get(QUALIFICATION_ENV)
    if plugins_enabled and runner_receipt:
        database = daemon_config.resolved_db_path
        try:
            plugin_runner = StockLinuxRunner(
                _stock_plugin_scratch(database), Path(runner_receipt),
            )
            if plugin_runner.qualification() is None:
                raise ValueError("qualification unavailable")
        except (OSError, ValueError):
            print("error: stock plugin runner qualification unavailable", file=sys.stderr)
            return 1
    try:
        workerbee = load_daemon_managed_edge(daemon_config)
    except ValueError:
        print(f"error: {EDGE_CONFIG_ERROR}", file=sys.stderr)
        return 1
    auth_guard = lan_auth_guard(daemon_config)
    if auth_guard is not None:
        _print_mcp_status(
            {
                "ok": False,
                "running": False,
                "error": auth_guard,
                "mcp_url": daemon_config.mcp_url,
                "health_url": daemon_config.health_url,
                "db_path": str(daemon_config.resolved_db_path),
                "log_file": str(daemon_config.log_file),
                "metadata_file": str(daemon_config.metadata_file),
                "codex_command": daemon_config.codex_command,
            }
        )
        return 1
    start_mcp_daemon_log_monitor_from_env()
    config = ServerConfig(
        agent_plugins_enabled=plugins_enabled,
        managed_tmux_adopt_socket=adopt_socket,
        host=daemon_config.host,
        port=daemon_config.port,
        db_path=daemon_config.resolved_db_path,
        token=daemon_config.token,
        allow_insecure_lan=daemon_config.allow_insecure_lan,
        tls_certfile=daemon_config.tls_certfile,
        tls_keyfile=daemon_config.tls_keyfile,
        remote_audience=daemon_config.remote_audience,
        remote_allowed_origins=daemon_config.remote_allowed_origins,
        remote_max_clients=daemon_config.remote_max_clients,
        remote_message_rate_per_minute=(
            daemon_config.remote_message_rate_per_minute
        ),
        remote_terminal_snapshots_enabled=(
            daemon_config.remote_terminal_snapshots_enabled
        ),
        legacy_polling_enabled=daemon_config.legacy_polling_enabled,
        debug=daemon_config.debug,
        debug_smoke=daemon_config.debug_smoke,
        codex_event_bridge_enabled=daemon_config.codex_event_bridge_enabled,
        codex_event_bridge_poll_seconds=(
            daemon_config.codex_event_bridge_poll_seconds
        ),
        codex_event_bridge_transport=daemon_config.codex_event_bridge_transport,
        codex_bin=daemon_config.codex_bin,
        evidence_exports_enabled=daemon_config.evidence_exports_enabled,
        evidence_export_root=daemon_config.evidence_export_root,
        operator_kb_bundle_v2_enabled=(
            daemon_config.operator_kb_bundle_v2_enabled
        ),
        durable_helpers_enabled=daemon_config.durable_helpers_enabled,
        durable_helper_root=daemon_config.durable_helper_root,
        durable_helper_proposal_roots=(
            daemon_config.durable_helper_proposal_roots
        ),
        durable_helper_measurements_enabled=(
            daemon_config.durable_helper_measurements_enabled
        ),
        dynamic_resources_enabled=daemon_config.dynamic_resources_enabled,
        workerbee_development_resources_enabled=(
            daemon_config.workerbee_development_resources_enabled
        ),
        workerbee_managed_edge=workerbee.edge,
        workerbee_project_scopes=workerbee.project_scopes,
        workerbee_bin=daemon_config.workerbee_bin,
        workerbee_timeout_seconds=daemon_config.workerbee_timeout_seconds,
        workerbee_cache_seconds=daemon_config.workerbee_cache_seconds,
        workerbee_trusted_direct_helper_bin=(
            daemon_config.workerbee_trusted_direct_helper_bin
        ),
        workerbee_trusted_direct_receipt_root=(
            daemon_config.workerbee_trusted_direct_receipt_root
        ),
        workerbee_trusted_direct_runtime_prefix=(
            daemon_config.workerbee_trusted_direct_runtime_prefix
        ),
        workerbee_trusted_direct_approved_roots=(
            daemon_config.workerbee_trusted_direct_approved_roots
        ),
        workerbee_trusted_direct_administrator_ceiling=(
            daemon_config.workerbee_trusted_direct_administrator_ceiling
        ),
        pull_requests_enabled=daemon_config.pull_requests_enabled,
        pull_request_merge_enabled=daemon_config.pull_request_merge_enabled,
        issues_enabled=daemon_config.issues_enabled,
        issue_close_enabled=daemon_config.issue_close_enabled,
        github_bin=daemon_config.github_bin,
        pull_request_timeout_seconds=(
            daemon_config.pull_request_timeout_seconds
        ),
        pull_request_allowed_repos=daemon_config.pull_request_allowed_repos,
        joplin_api_url=daemon_config.joplin_api_url,
        joplin_token=daemon_config.joplin_token,
        joplin_notebook=daemon_config.joplin_notebook,
        joplin_bin=daemon_config.joplin_bin,
        joplin_profile=daemon_config.joplin_profile,
        joplin_timeout_seconds=daemon_config.joplin_timeout_seconds,
        joplin_sync_on_write=daemon_config.joplin_sync_on_write,
        joplin_profile_owner_mode=daemon_config.joplin_profile_owner_mode,
        joplin_webdav_url=daemon_config.joplin_webdav_url,
        joplin_webdav_username=daemon_config.joplin_webdav_username,
        joplin_webdav_password_configured=bool(
            daemon_config.joplin_webdav_password
        ),
    )
    log_level = daemon_config.log_level or ("debug" if daemon_config.debug else "info")
    if daemon_config.debug:
        logging.getLogger("agent_pbx").setLevel(logging.DEBUG)
    app = create_app(config, plugin_daemon_owner=True, plugin_runner=plugin_runner)
    uvicorn.run(
        app,
        host=daemon_config.host,
        port=daemon_config.port,
        log_level=log_level,
        access_log=env_flag("AGENT_PBX_DAEMON_ACCESS_LOG"),
        ssl_certfile=(
            str(daemon_config.tls_certfile) if daemon_config.tls_certfile else None
        ),
        ssl_keyfile=(
            str(daemon_config.tls_keyfile) if daemon_config.tls_keyfile else None
        ),
    )
    return 0


def _print_mcp_status(result: dict[str, object]) -> None:
    error = result.get("error")
    if isinstance(error, dict):
        print(f"error: {error.get('code', 'ERROR')}")
        print(f"message: {error.get('message', '')}")
        remediation = error.get("remediation")
        if remediation:
            print(f"remediation: {remediation}")
    elif error:
        print(f"error: {error}")
    for key in (
        "mcp_url",
        "health_url",
        "db_path",
        "log_file",
        "metadata_file",
        "codex_command",
        "codex_event_bridge_enabled",
        "codex_event_bridge_poll_seconds",
        "codex_event_bridge_transport",
        "codex_bin",
        "workerbee_bin",
        "workerbee_timeout_seconds",
        "workerbee_cache_seconds",
        "pull_requests_enabled",
        "pull_request_merge_enabled",
        "issues_enabled",
        "issue_close_enabled",
        "github_bin",
        "pull_request_timeout_seconds",
        "pull_request_allowed_repos",
        "joplin_configured",
        "joplin_api_url",
        "joplin_notebook",
        "joplin_bin",
        "joplin_profile",
        "joplin_timeout_seconds",
        "joplin_sync_on_write",
        "joplin_profile_owner_mode",
        "joplin_webdav_url",
        "joplin_webdav_username",
        "joplin_webdav_password_configured",
        "pid",
        "running",
        "stale",
        "start_blocked",
        "started",
        "stopped",
    ):
        if key in result and result[key] is not None:
            print(f"{key}: {result[key]}")
    schema = result.get("schema_preflight")
    if isinstance(schema, dict):
        print(f"schema_state: {schema.get('state', 'unknown')}")
        print(f"schema_current: {schema.get('current_schema')}")
        print(f"schema_required: {schema.get('required_schema')}")
        schema_error = schema.get("error")
        if isinstance(schema_error, dict) and not isinstance(error, dict):
            print(f"schema_error: {schema_error.get('code', 'ERROR')}")
            remediation = schema_error.get("remediation")
            if remediation:
                print(f"schema_remediation: {remediation}")
