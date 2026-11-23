from __future__ import annotations

import json
import os
import shutil
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from . import __version__
from .compat import POLLING_ENV
from .workerbee_edge_config import EDGE_CONFIG_ERROR, load_managed_edge_manifest, ManagedEdgeManifest
from .workerbee_project_service import require_configured_project_scopes
from .config import (
    WORKERBEE_TRUSTED_DIRECT_ADMIN_CEILING_ENV,
    WORKERBEE_TRUSTED_DIRECT_APPROVED_ROOTS_ENV,
    WORKERBEE_TRUSTED_DIRECT_HELPER_ENV,
    WORKERBEE_TRUSTED_DIRECT_RECEIPT_ROOT_ENV,
    WORKERBEE_TRUSTED_DIRECT_RUNTIME_PREFIX_ENV,
)
from .codex.event_bridge import (
    CODEX_EVENT_BRIDGE_BIN_ENV,
    CODEX_EVENT_BRIDGE_ENV,
    CODEX_EVENT_BRIDGE_POLL_SECONDS_ENV,
    CODEX_EVENT_BRIDGE_TRANSPORT_ENV,
)
from .paths import default_state_root
from .store import SCHEMA_VERSION, Store
from .tmux_binary import ensure_managed_tmux_shim, managed_tmux_shim_status
from .joplin import (
    JOPLIN_API_URL_ENV,
    JOPLIN_BIN_ENV,
    JOPLIN_NOTEBOOK_ENV,
    JOPLIN_PROFILE_ENV,
    JOPLIN_PROFILE_OWNER_MODE_ENV,
    JOPLIN_SYNC_ON_WRITE_ENV,
    JOPLIN_TIMEOUT_ENV,
    JOPLIN_TOKEN_ENV,
    JOPLIN_WEBDAV_PASSWORD_ENV,
    JOPLIN_WEBDAV_URL_ENV,
    JOPLIN_WEBDAV_USERNAME_ENV,
)
from .workerbee import WORKERBEE_BIN_ENV, WORKERBEE_CACHE_ENV, WORKERBEE_TIMEOUT_ENV
from .issues import ISSUES_CLOSE_ENABLED_ENV, ISSUES_ENABLED_ENV
from .pull_requests import (
    GITHUB_BIN_ENV,
    GITHUB_REMOTE_ENV,
    GITHUB_SSH_COMMAND_ENV,
    GITHUB_SSH_COMMAND_OVERRIDES_ENV,
    PULL_REQUESTS_ALLOWED_REPOS_ENV,
    PULL_REQUESTS_ENABLED_ENV,
    PULL_REQUESTS_MERGE_ENABLED_ENV,
    PULL_REQUESTS_TIMEOUT_ENV,
)


MCP_DAEMON_FILE = "mcp-daemon.json"
MCP_DAEMON_LOG = "mcp-daemon.log"
MCP_DAEMON_LOG_MAX_BYTES_ENV = "AGENT_PBX_DAEMON_LOG_MAX_BYTES"
MCP_DAEMON_LOG_BACKUPS_ENV = "AGENT_PBX_DAEMON_LOG_BACKUPS"
MCP_DAEMON_LOG_FILE_ENV = "AGENT_PBX_DAEMON_LOG_FILE"
MCP_DAEMON_LOG_CHECK_SECONDS_ENV = "AGENT_PBX_DAEMON_LOG_CHECK_SECONDS"
DEFAULT_MCP_DAEMON_LOG_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MCP_DAEMON_LOG_BACKUPS = 3
DEFAULT_MCP_DAEMON_LOG_CHECK_SECONDS = 30
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TOKEN_ENV = "AGENT_PBX_TOKEN"
EVIDENCE_EXPORTS_ENABLED_ENV = "AGENT_PBX_EVIDENCE_EXPORTS_ENABLED"
EVIDENCE_EXPORT_ROOT_ENV = "AGENT_PBX_EVIDENCE_EXPORT_ROOT"
OPERATOR_KB_BUNDLE_V2_ENABLED_ENV = "AGENT_PBX_OPERATOR_KB_BUNDLE_V2_ENABLED"
DURABLE_HELPERS_ENABLED_ENV = "AGENT_PBX_DURABLE_HELPERS_ENABLED"
DURABLE_HELPER_ROOT_ENV = "AGENT_PBX_DURABLE_HELPER_ROOT"
DURABLE_HELPER_PROPOSAL_ROOTS_ENV = "AGENT_PBX_DURABLE_HELPER_PROPOSAL_ROOTS"
DURABLE_HELPER_MEASUREMENTS_ENV = "AGENT_PBX_DURABLE_HELPER_MEASUREMENTS_ENABLED"
DYNAMIC_RESOURCES_ENABLED_ENV = "AGENT_PBX_DYNAMIC_RESOURCES_ENABLED"
WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED_ENV = (
    "AGENT_PBX_WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED"
)
MANAGED_CHILD_ENV_VARS = {
    TOKEN_ENV,
    EVIDENCE_EXPORTS_ENABLED_ENV,
    EVIDENCE_EXPORT_ROOT_ENV,
    OPERATOR_KB_BUNDLE_V2_ENABLED_ENV,
    DURABLE_HELPERS_ENABLED_ENV,
    DURABLE_HELPER_ROOT_ENV,
    DURABLE_HELPER_PROPOSAL_ROOTS_ENV,
    DURABLE_HELPER_MEASUREMENTS_ENV,
    DYNAMIC_RESOURCES_ENABLED_ENV,
    WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED_ENV,
    WORKERBEE_BIN_ENV,
    WORKERBEE_TIMEOUT_ENV,
    WORKERBEE_CACHE_ENV,
    WORKERBEE_TRUSTED_DIRECT_HELPER_ENV,
    WORKERBEE_TRUSTED_DIRECT_RECEIPT_ROOT_ENV,
    WORKERBEE_TRUSTED_DIRECT_RUNTIME_PREFIX_ENV,
    WORKERBEE_TRUSTED_DIRECT_APPROVED_ROOTS_ENV,
    WORKERBEE_TRUSTED_DIRECT_ADMIN_CEILING_ENV,
    PULL_REQUESTS_ENABLED_ENV,
    PULL_REQUESTS_MERGE_ENABLED_ENV,
    ISSUES_ENABLED_ENV,
    ISSUES_CLOSE_ENABLED_ENV,
    GITHUB_BIN_ENV,
    PULL_REQUESTS_TIMEOUT_ENV,
    PULL_REQUESTS_ALLOWED_REPOS_ENV,
    GITHUB_REMOTE_ENV,
    GITHUB_SSH_COMMAND_ENV,
    GITHUB_SSH_COMMAND_OVERRIDES_ENV,
    JOPLIN_API_URL_ENV,
    JOPLIN_TOKEN_ENV,
    JOPLIN_NOTEBOOK_ENV,
    JOPLIN_BIN_ENV,
    JOPLIN_PROFILE_ENV,
    JOPLIN_PROFILE_OWNER_MODE_ENV,
    JOPLIN_TIMEOUT_ENV,
    JOPLIN_SYNC_ON_WRITE_ENV,
    JOPLIN_WEBDAV_URL_ENV,
    JOPLIN_WEBDAV_USERNAME_ENV,
    JOPLIN_WEBDAV_PASSWORD_ENV,
    POLLING_ENV,
    CODEX_EVENT_BRIDGE_ENV,
    CODEX_EVENT_BRIDGE_POLL_SECONDS_ENV,
    CODEX_EVENT_BRIDGE_TRANSPORT_ENV,
    CODEX_EVENT_BRIDGE_BIN_ENV,
    MCP_DAEMON_LOG_FILE_ENV,
    MCP_DAEMON_LOG_MAX_BYTES_ENV,
    MCP_DAEMON_LOG_BACKUPS_ENV,
    MCP_DAEMON_LOG_CHECK_SECONDS_ENV,
}


@dataclass(frozen=True, slots=True)
class MCPDaemonConfig:
    state_root: Path
    host: str = "127.0.0.1"
    port: int = 8765
    db_path: Path | None = None
    token: str | None = None
    allow_insecure_lan: bool = False
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = None
    remote_audience: str = "agent-pbx"
    remote_allowed_origins: tuple[str, ...] = ()
    remote_max_clients: int = 16
    remote_message_rate_per_minute: int = 120
    remote_terminal_snapshots_enabled: bool = False
    legacy_polling_enabled: bool = True
    debug: bool = False
    debug_smoke: bool = False
    log_level: str | None = None
    codex_event_bridge_enabled: bool = True
    codex_event_bridge_poll_seconds: float = 5.0
    codex_event_bridge_transport: str = "auto"
    codex_bin: str = "codex"
    evidence_exports_enabled: bool = False
    evidence_export_root: Path | None = None
    operator_kb_bundle_v2_enabled: bool = False
    durable_helpers_enabled: bool = False
    durable_helper_root: Path | None = None
    durable_helper_proposal_roots: tuple[Path, ...] = field(default_factory=tuple)
    durable_helper_measurements_enabled: bool = False
    dynamic_resources_enabled: bool = False
    workerbee_development_resources_enabled: bool = False
    workerbee_managed_edge_config: Path | None = None
    workerbee_bin: Path | None = None
    workerbee_timeout_seconds: float = 20.0
    workerbee_cache_seconds: float = 10.0
    workerbee_trusted_direct_helper_bin: Path | None = None
    workerbee_trusted_direct_receipt_root: Path | None = None
    workerbee_trusted_direct_runtime_prefix: str = "/workspace/direct-bind"
    workerbee_trusted_direct_approved_roots: tuple[Path, ...] = ()
    workerbee_trusted_direct_administrator_ceiling: bool = False
    pull_requests_enabled: bool = False
    pull_request_merge_enabled: bool = False
    issues_enabled: bool = False
    issue_close_enabled: bool = False
    github_bin: str = "gh"
    pull_request_timeout_seconds: float = 20.0
    pull_request_allowed_repos: tuple[str, ...] = ()
    github_remote: str | None = None
    github_ssh_command: str | None = None
    github_ssh_command_overrides: dict[str, str] | None = None
    joplin_api_url: str | None = None
    joplin_token: str | None = None
    joplin_notebook: str = "Agent PBX"
    joplin_bin: Path | None = None
    joplin_profile: Path | None = None
    joplin_timeout_seconds: float = 15.0
    joplin_sync_on_write: bool = False
    joplin_profile_owner_mode: str = "external"
    joplin_webdav_url: str | None = None
    joplin_webdav_username: str | None = None
    joplin_webdav_password: str | None = None

    @property
    def resolved_state_root(self) -> Path:
        return self.state_root.expanduser().resolve()

    @property
    def global_dir(self) -> Path:
        return self.resolved_state_root / "global"

    @property
    def metadata_file(self) -> Path:
        return self.global_dir / MCP_DAEMON_FILE

    @property
    def log_file(self) -> Path:
        return self.global_dir / MCP_DAEMON_LOG

    @property
    def resolved_db_path(self) -> Path:
        if self.db_path is not None:
            return self.db_path.expanduser().resolve()
        return self.resolved_state_root / "agent-pbx.sqlite"

    @property
    def mcp_url(self) -> str:
        return f"{self.url_scheme}://{self.host}:{self.port}/mcp"

    @property
    def health_url(self) -> str:
        return f"{self.url_scheme}://{self.host}:{self.port}/healthz"

    @property
    def url_scheme(self) -> str:
        return "https" if self.tls_certfile and self.tls_keyfile else "http"

    @property
    def codex_command(self) -> str:
        command = f"codex mcp add agent-pbx --url {self.mcp_url}"
        if self.token:
            command += f" --bearer-token-env-var {TOKEN_ENV}"
        return command

    @property
    def lan_bound(self) -> bool:
        return self.host not in LOOPBACK_HOSTS


def _bounded_env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(name) or "").strip())
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def rotate_mcp_daemon_log(
    path: Path,
    *,
    max_bytes: int | None = None,
    backups: int | None = None,
) -> list[Path]:
    """Rotate a bounded daemon log before opening it for a new process."""

    limit = (
        max(1, int(max_bytes))
        if max_bytes is not None
        else _bounded_env_int(
            MCP_DAEMON_LOG_MAX_BYTES_ENV,
            DEFAULT_MCP_DAEMON_LOG_MAX_BYTES,
            minimum=1024 * 1024,
            maximum=16 * 1024 * 1024 * 1024,
        )
    )
    keep = (
        max(0, min(20, int(backups)))
        if backups is not None
        else _bounded_env_int(
            MCP_DAEMON_LOG_BACKUPS_ENV,
            DEFAULT_MCP_DAEMON_LOG_BACKUPS,
            minimum=0,
            maximum=20,
        )
    )
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return []
    if size < limit:
        return []
    if keep == 0:
        path.unlink()
        return []
    oldest = path.with_name(f"{path.name}.{keep}")
    with suppress(FileNotFoundError):
        oldest.unlink()
    for index in range(keep - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        destination = path.with_name(f"{path.name}.{index + 1}")
        if source.exists():
            source.replace(destination)
    first = path.with_name(f"{path.name}.1")
    path.replace(first)
    return [first]


def rotate_mcp_daemon_log_live(
    path: Path,
    *,
    max_bytes: int | None = None,
    backups: int | None = None,
) -> list[Path]:
    """Copy and truncate a daemon log whose process keeps the file open."""

    limit = (
        max(1, int(max_bytes))
        if max_bytes is not None
        else _bounded_env_int(
            MCP_DAEMON_LOG_MAX_BYTES_ENV,
            DEFAULT_MCP_DAEMON_LOG_MAX_BYTES,
            minimum=1024 * 1024,
            maximum=16 * 1024 * 1024 * 1024,
        )
    )
    keep = (
        max(0, min(20, int(backups)))
        if backups is not None
        else _bounded_env_int(
            MCP_DAEMON_LOG_BACKUPS_ENV,
            DEFAULT_MCP_DAEMON_LOG_BACKUPS,
            minimum=0,
            maximum=20,
        )
    )
    try:
        stat = path.stat()
    except FileNotFoundError:
        return []
    if stat.st_size < limit:
        return []
    if keep == 0:
        with path.open("r+b") as current:
            current.truncate(0)
        return []

    oldest = path.with_name(f"{path.name}.{keep}")
    with suppress(FileNotFoundError):
        oldest.unlink()
    for index in range(keep - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        destination = path.with_name(f"{path.name}.{index + 1}")
        if source.exists():
            source.replace(destination)

    first = path.with_name(f"{path.name}.1")
    temporary = path.with_name(
        f".{path.name}.rotate-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        with path.open("rb") as source, temporary.open("wb") as destination:
            shutil.copyfileobj(source, destination, length=1024 * 1024)
        os.chmod(temporary, stat.st_mode & 0o777)
        temporary.replace(first)
        # stdout/stderr keep their original descriptor and continue writing to
        # this inode after truncation, unlike rename-only startup rotation.
        with path.open("r+b") as current:
            current.truncate(0)
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()
    return [first]


def start_mcp_daemon_log_monitor_from_env() -> threading.Thread | None:
    """Start live log rotation inside a managed foreground daemon process."""

    raw_path = str(os.environ.pop(MCP_DAEMON_LOG_FILE_ENV, "") or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    max_bytes = _bounded_env_int(
        MCP_DAEMON_LOG_MAX_BYTES_ENV,
        DEFAULT_MCP_DAEMON_LOG_MAX_BYTES,
        minimum=1024 * 1024,
        maximum=16 * 1024 * 1024 * 1024,
    )
    backups = _bounded_env_int(
        MCP_DAEMON_LOG_BACKUPS_ENV,
        DEFAULT_MCP_DAEMON_LOG_BACKUPS,
        minimum=0,
        maximum=20,
    )
    interval = _bounded_env_int(
        MCP_DAEMON_LOG_CHECK_SECONDS_ENV,
        DEFAULT_MCP_DAEMON_LOG_CHECK_SECONDS,
        minimum=1,
        maximum=3600,
    )
    # These launch-only values must not leak into Codex, hooks, terminal
    # editors, or any subprocess later created by the daemon.
    os.environ.pop(MCP_DAEMON_LOG_MAX_BYTES_ENV, None)
    os.environ.pop(MCP_DAEMON_LOG_BACKUPS_ENV, None)
    os.environ.pop(MCP_DAEMON_LOG_CHECK_SECONDS_ENV, None)

    def monitor() -> None:
        while True:
            time.sleep(interval)
            with suppress(OSError):
                rotate_mcp_daemon_log_live(
                    path,
                    max_bytes=max_bytes,
                    backups=backups,
                )

    thread = threading.Thread(
        target=monitor,
        name="agent-pbx-log-rotation",
        daemon=True,
    )
    thread.start()
    return thread


def config_from_args(
    *,
    state_root: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: Path | None = None,
    token: str | None = None,
    allow_insecure_lan: bool = False,
    tls_certfile: Path | None = None,
    tls_keyfile: Path | None = None,
    remote_audience: str = "agent-pbx",
    remote_allowed_origins: tuple[str, ...] = (),
    remote_max_clients: int = 16,
    remote_message_rate_per_minute: int = 120,
    remote_terminal_snapshots_enabled: bool = False,
    legacy_polling_enabled: bool = True,
    debug: bool = False,
    debug_smoke: bool = False,
    log_level: str | None = None,
    codex_event_bridge_enabled: bool = True,
    codex_event_bridge_poll_seconds: float = 5.0,
    codex_event_bridge_transport: str = "auto",
    codex_bin: str = "codex",
    evidence_exports_enabled: bool = False,
    evidence_export_root: Path | None = None,
    operator_kb_bundle_v2_enabled: bool = False,
    durable_helpers_enabled: bool = False,
    durable_helper_root: Path | None = None,
    durable_helper_proposal_roots: tuple[Path, ...] = (),
    durable_helper_measurements_enabled: bool = False,
    dynamic_resources_enabled: bool = False,
    workerbee_development_resources_enabled: bool = False,
    workerbee_managed_edge_config: Path | None = None,
    workerbee_bin: Path | None = None,
    workerbee_timeout_seconds: float = 20.0,
    workerbee_cache_seconds: float = 10.0,
    workerbee_trusted_direct_helper_bin: Path | None = None,
    workerbee_trusted_direct_receipt_root: Path | None = None,
    workerbee_trusted_direct_runtime_prefix: str = "/workspace/direct-bind",
    workerbee_trusted_direct_approved_roots: tuple[Path, ...] = (),
    workerbee_trusted_direct_administrator_ceiling: bool = False,
    pull_requests_enabled: bool = False,
    pull_request_merge_enabled: bool = False,
    issues_enabled: bool = False,
    issue_close_enabled: bool = False,
    github_bin: str = "gh",
    pull_request_timeout_seconds: float = 20.0,
    pull_request_allowed_repos: tuple[str, ...] = (),
    github_remote: str | None = None,
    github_ssh_command: str | None = None,
    github_ssh_command_overrides: dict[str, str] | None = None,
    joplin_api_url: str | None = None,
    joplin_token: str | None = None,
    joplin_notebook: str = "Agent PBX",
    joplin_bin: Path | None = None,
    joplin_profile: Path | None = None,
    joplin_timeout_seconds: float = 15.0,
    joplin_sync_on_write: bool = False,
    joplin_profile_owner_mode: str = "external",
    joplin_webdav_url: str | None = None,
    joplin_webdav_username: str | None = None,
    joplin_webdav_password: str | None = None,
) -> MCPDaemonConfig:
    return MCPDaemonConfig(
        state_root=(state_root or default_state_root()).expanduser().resolve(),
        host=host,
        port=port,
        db_path=db_path,
        token=token,
        allow_insecure_lan=allow_insecure_lan,
        tls_certfile=Path(tls_certfile).expanduser() if tls_certfile else None,
        tls_keyfile=Path(tls_keyfile).expanduser() if tls_keyfile else None,
        remote_audience=remote_audience,
        remote_allowed_origins=remote_allowed_origins,
        remote_max_clients=max(1, int(remote_max_clients)),
        remote_message_rate_per_minute=max(1, int(remote_message_rate_per_minute)),
        remote_terminal_snapshots_enabled=remote_terminal_snapshots_enabled,
        legacy_polling_enabled=legacy_polling_enabled,
        debug=debug,
        debug_smoke=debug_smoke,
        log_level=log_level,
        codex_event_bridge_enabled=codex_event_bridge_enabled,
        codex_event_bridge_poll_seconds=max(0.25, codex_event_bridge_poll_seconds),
        codex_event_bridge_transport=codex_event_bridge_transport,
        codex_bin=codex_bin,
        evidence_exports_enabled=bool(evidence_exports_enabled),
        evidence_export_root=(
            evidence_export_root.expanduser() if evidence_export_root else None
        ),
        operator_kb_bundle_v2_enabled=bool(operator_kb_bundle_v2_enabled),
        durable_helpers_enabled=bool(durable_helpers_enabled),
        durable_helper_root=(
            durable_helper_root.expanduser() if durable_helper_root else None
        ),
        durable_helper_proposal_roots=tuple(
            Path(item).expanduser() for item in durable_helper_proposal_roots
        ),
        durable_helper_measurements_enabled=bool(
            durable_helper_measurements_enabled
        ),
        dynamic_resources_enabled=bool(dynamic_resources_enabled),
        workerbee_development_resources_enabled=bool(
            workerbee_development_resources_enabled
        ),
        workerbee_managed_edge_config=workerbee_managed_edge_config,
        workerbee_bin=workerbee_bin.expanduser() if workerbee_bin else None,
        workerbee_timeout_seconds=workerbee_timeout_seconds,
        workerbee_cache_seconds=workerbee_cache_seconds,
        workerbee_trusted_direct_helper_bin=(
            workerbee_trusted_direct_helper_bin.expanduser()
            if workerbee_trusted_direct_helper_bin
            else None
        ),
        workerbee_trusted_direct_receipt_root=(
            workerbee_trusted_direct_receipt_root.expanduser()
            if workerbee_trusted_direct_receipt_root
            else None
        ),
        workerbee_trusted_direct_runtime_prefix=str(
            workerbee_trusted_direct_runtime_prefix or "/workspace/direct-bind"
        ),
        workerbee_trusted_direct_approved_roots=tuple(
            Path(item).expanduser() for item in workerbee_trusted_direct_approved_roots
        ),
        workerbee_trusted_direct_administrator_ceiling=bool(
            workerbee_trusted_direct_administrator_ceiling
        ),
        pull_requests_enabled=pull_requests_enabled,
        pull_request_merge_enabled=pull_request_merge_enabled,
        issues_enabled=issues_enabled,
        issue_close_enabled=issue_close_enabled,
        github_bin=github_bin,
        pull_request_timeout_seconds=pull_request_timeout_seconds,
        pull_request_allowed_repos=pull_request_allowed_repos,
        github_remote=github_remote,
        github_ssh_command=github_ssh_command,
        github_ssh_command_overrides=github_ssh_command_overrides or {},
        joplin_api_url=joplin_api_url,
        joplin_token=joplin_token,
        joplin_notebook=joplin_notebook,
        joplin_bin=joplin_bin.expanduser() if joplin_bin else None,
        joplin_profile=joplin_profile.expanduser() if joplin_profile else None,
        joplin_timeout_seconds=joplin_timeout_seconds,
        joplin_sync_on_write=joplin_sync_on_write,
        joplin_profile_owner_mode=joplin_profile_owner_mode,
        joplin_webdav_url=joplin_webdav_url,
        joplin_webdav_username=joplin_webdav_username,
        joplin_webdav_password=joplin_webdav_password,
    )


def start_mcp_daemon(config: MCPDaemonConfig, *, timeout: float = 30.0) -> dict[str, Any]:
    edge_error = _managed_edge_preflight(config)
    if edge_error is not None:
        return {**_base_status(config), "ok": False, "started": False, "error": edge_error}
    auth_guard = lan_auth_guard(config)
    if auth_guard is not None:
        return {**_base_status(config), "ok": False, "started": False, "error": auth_guard}

    status = mcp_daemon_status(config)
    if status["running"]:
        return {**status, "ok": True, "started": False}
    if status.get("stale"):
        _cleanup_stale_metadata(config)

    schema_preflight = daemon_database_preflight(config)
    if not schema_preflight["ok"]:
        return {
            **_base_status(config),
            "ok": False,
            "started": False,
            "running": False,
            "error": schema_preflight["error"],
            "schema_preflight": schema_preflight,
        }

    port_check = _mcp_port_available(config)
    if not port_check["ok"]:
        return {
            **_base_status(config),
            "ok": False,
            "started": False,
            "running": False,
            "error": port_check["error"],
        }

    config.global_dir.mkdir(parents=True, exist_ok=True)
    config.resolved_db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        ensure_managed_tmux_shim(state_root=config.resolved_state_root)
        tmux_shim = managed_tmux_shim_status(state_root=config.resolved_state_root)
    except Exception as exc:  # noqa: BLE001 - tmux is optional for API-only installs
        tmux_shim = {
            "ready": False,
            "state": "install_failed",
            "path": str(config.resolved_state_root / "runtime-bin" / "tmux"),
            "error": f"{type(exc).__name__}: {exc}",
        }
    child_env = _child_env(config)

    argv = _serve_argv(config)
    rotated_logs = rotate_mcp_daemon_log(config.log_file)
    log = open(config.log_file, "ab")  # noqa: SIM115 - passed to detached child
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            env=child_env,
        )
    except Exception as exc:  # noqa: BLE001
        return _start_error(config, exc, code="MCP_SPAWN_FAILED")
    finally:
        log.close()

    metadata = {
        "daemon_agent_pbx_version": __version__,
        "pid": int(proc.pid),
        "argv": argv,
        "state_root": str(config.resolved_state_root),
        "host": config.host,
        "port": config.port,
        "db_path": str(config.resolved_db_path),
        "token_configured": bool(config.token),
        "allow_insecure_lan": config.allow_insecure_lan,
        "tls_configured": bool(config.tls_certfile and config.tls_keyfile),
        "remote_audience": config.remote_audience,
        "remote_allowed_origins": list(config.remote_allowed_origins),
        "remote_max_clients": config.remote_max_clients,
        "remote_message_rate_per_minute": config.remote_message_rate_per_minute,
        "remote_terminal_snapshots_enabled": config.remote_terminal_snapshots_enabled,
        "legacy_polling_enabled": config.legacy_polling_enabled,
        "debug": config.debug,
        "rotated_logs": [str(path) for path in rotated_logs],
        "debug_smoke": config.debug_smoke,
        "codex_event_bridge_enabled": config.codex_event_bridge_enabled,
        "codex_event_bridge_poll_seconds": config.codex_event_bridge_poll_seconds,
        "codex_event_bridge_transport": config.codex_event_bridge_transport,
        "codex_bin": config.codex_bin,
        "evidence_exports_enabled": config.evidence_exports_enabled,
        "evidence_export_root": (
            str(config.evidence_export_root.expanduser())
            if config.evidence_export_root
            else None
        ),
        "operator_kb_bundle_v2_enabled": config.operator_kb_bundle_v2_enabled,
        "durable_helpers_enabled": config.durable_helpers_enabled,
        "durable_helper_root": (
            str(config.durable_helper_root) if config.durable_helper_root else None
        ),
        "durable_helper_proposal_roots": [
            str(item) for item in config.durable_helper_proposal_roots
        ],
        "durable_helper_measurements_enabled": (
            config.durable_helper_measurements_enabled
        ),
        "dynamic_resources_enabled": config.dynamic_resources_enabled,
        "workerbee_development_resources_enabled": (
            config.workerbee_development_resources_enabled
        ),
        "workerbee_bin": str(config.workerbee_bin) if config.workerbee_bin else None,
        "workerbee_timeout_seconds": config.workerbee_timeout_seconds,
        "workerbee_cache_seconds": config.workerbee_cache_seconds,
        "pull_requests_enabled": config.pull_requests_enabled,
        "pull_request_merge_enabled": config.pull_request_merge_enabled,
        "issues_enabled": config.issues_enabled,
        "issue_close_enabled": config.issue_close_enabled,
        "github_bin": config.github_bin,
        "pull_request_timeout_seconds": config.pull_request_timeout_seconds,
        "pull_request_allowed_repos": list(config.pull_request_allowed_repos),
        "github_remote": config.github_remote,
        "github_ssh_command_configured": bool(config.github_ssh_command),
        "github_ssh_command_override_count": len(
            config.github_ssh_command_overrides or {}
        ),
        "joplin_api_url": config.joplin_api_url,
        "joplin_notebook": config.joplin_notebook,
        "joplin_configured": bool(config.joplin_api_url and config.joplin_token),
        "joplin_bin": str(config.joplin_bin) if config.joplin_bin else None,
        "joplin_profile": str(config.joplin_profile) if config.joplin_profile else None,
        "joplin_timeout_seconds": config.joplin_timeout_seconds,
        "joplin_sync_on_write": config.joplin_sync_on_write,
        "joplin_profile_owner_mode": config.joplin_profile_owner_mode,
        "joplin_webdav_url": config.joplin_webdav_url,
        "joplin_webdav_username": config.joplin_webdav_username,
        "joplin_webdav_password_configured": bool(config.joplin_webdav_password),
        "mcp_url": config.mcp_url,
        "health_url": config.health_url,
        "log_file": str(config.log_file),
        "metadata_file": str(config.metadata_file),
        "codex_command": config.codex_command,
        "managed_tmux_shim": tmux_shim,
        "started_at": time.time(),
    }
    _write_metadata(config.metadata_file, metadata)
    try:
        ready = _wait_ready(config, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        _cleanup_failed_start(config)
        return _start_error(config, exc, code="MCP_NOT_READY")
    metadata.update(ready)
    _write_metadata(config.metadata_file, metadata)
    return {**mcp_daemon_status(config), "ok": True, "started": True}


def _child_env(config: MCPDaemonConfig) -> dict[str, str]:
    child_env = os.environ.copy()
    log_max_bytes = _bounded_env_int(
        MCP_DAEMON_LOG_MAX_BYTES_ENV,
        DEFAULT_MCP_DAEMON_LOG_MAX_BYTES,
        minimum=1024 * 1024,
        maximum=16 * 1024 * 1024 * 1024,
    )
    log_backups = _bounded_env_int(
        MCP_DAEMON_LOG_BACKUPS_ENV,
        DEFAULT_MCP_DAEMON_LOG_BACKUPS,
        minimum=0,
        maximum=20,
    )
    log_check_seconds = _bounded_env_int(
        MCP_DAEMON_LOG_CHECK_SECONDS_ENV,
        DEFAULT_MCP_DAEMON_LOG_CHECK_SECONDS,
        minimum=1,
        maximum=3600,
    )
    for name in MANAGED_CHILD_ENV_VARS:
        child_env.pop(name, None)

    if config.token:
        child_env[TOKEN_ENV] = config.token
    child_env[MCP_DAEMON_LOG_FILE_ENV] = str(config.log_file)
    child_env[MCP_DAEMON_LOG_MAX_BYTES_ENV] = str(log_max_bytes)
    child_env[MCP_DAEMON_LOG_BACKUPS_ENV] = str(log_backups)
    child_env[MCP_DAEMON_LOG_CHECK_SECONDS_ENV] = str(log_check_seconds)
    child_env[CODEX_EVENT_BRIDGE_ENV] = (
        "1" if config.codex_event_bridge_enabled else "0"
    )
    child_env[CODEX_EVENT_BRIDGE_POLL_SECONDS_ENV] = str(
        config.codex_event_bridge_poll_seconds
    )
    child_env[CODEX_EVENT_BRIDGE_TRANSPORT_ENV] = config.codex_event_bridge_transport
    child_env[CODEX_EVENT_BRIDGE_BIN_ENV] = config.codex_bin
    child_env[EVIDENCE_EXPORTS_ENABLED_ENV] = (
        "1" if config.evidence_exports_enabled else "0"
    )
    if config.evidence_export_root:
        child_env[EVIDENCE_EXPORT_ROOT_ENV] = str(
            config.evidence_export_root.expanduser()
        )
    child_env[OPERATOR_KB_BUNDLE_V2_ENABLED_ENV] = (
        "1" if config.operator_kb_bundle_v2_enabled else "0"
    )
    child_env[DURABLE_HELPERS_ENABLED_ENV] = (
        "1" if config.durable_helpers_enabled else "0"
    )
    child_env[DURABLE_HELPER_MEASUREMENTS_ENV] = (
        "1" if config.durable_helper_measurements_enabled else "0"
    )
    child_env[DYNAMIC_RESOURCES_ENABLED_ENV] = (
        "1" if config.dynamic_resources_enabled else "0"
    )
    child_env[WORKERBEE_DEVELOPMENT_RESOURCES_ENABLED_ENV] = (
        "1" if config.workerbee_development_resources_enabled else "0"
    )
    if config.durable_helper_root:
        child_env[DURABLE_HELPER_ROOT_ENV] = str(config.durable_helper_root.expanduser())
    child_env[DURABLE_HELPER_PROPOSAL_ROOTS_ENV] = json.dumps(
        [str(item.expanduser()) for item in config.durable_helper_proposal_roots]
    )
    if config.workerbee_bin:
        child_env[WORKERBEE_BIN_ENV] = str(config.workerbee_bin.expanduser())
    child_env[WORKERBEE_TIMEOUT_ENV] = str(config.workerbee_timeout_seconds)
    child_env[WORKERBEE_CACHE_ENV] = str(config.workerbee_cache_seconds)
    if config.workerbee_trusted_direct_helper_bin:
        child_env[WORKERBEE_TRUSTED_DIRECT_HELPER_ENV] = str(
            config.workerbee_trusted_direct_helper_bin.expanduser()
        )
    if config.workerbee_trusted_direct_receipt_root:
        child_env[WORKERBEE_TRUSTED_DIRECT_RECEIPT_ROOT_ENV] = str(
            config.workerbee_trusted_direct_receipt_root.expanduser()
        )
    child_env[WORKERBEE_TRUSTED_DIRECT_RUNTIME_PREFIX_ENV] = str(
        config.workerbee_trusted_direct_runtime_prefix
    )
    child_env[WORKERBEE_TRUSTED_DIRECT_APPROVED_ROOTS_ENV] = json.dumps(
        [str(item.expanduser()) for item in config.workerbee_trusted_direct_approved_roots]
    )
    child_env[WORKERBEE_TRUSTED_DIRECT_ADMIN_CEILING_ENV] = (
        "1" if config.workerbee_trusted_direct_administrator_ceiling else "0"
    )
    child_env[PULL_REQUESTS_ENABLED_ENV] = (
        "1" if config.pull_requests_enabled else "0"
    )
    child_env[PULL_REQUESTS_MERGE_ENABLED_ENV] = (
        "1" if config.pull_request_merge_enabled else "0"
    )
    child_env[ISSUES_ENABLED_ENV] = "1" if config.issues_enabled else "0"
    child_env[ISSUES_CLOSE_ENABLED_ENV] = (
        "1" if config.issue_close_enabled else "0"
    )
    child_env[GITHUB_BIN_ENV] = config.github_bin
    child_env[PULL_REQUESTS_TIMEOUT_ENV] = str(
        config.pull_request_timeout_seconds
    )
    child_env[PULL_REQUESTS_ALLOWED_REPOS_ENV] = ",".join(
        config.pull_request_allowed_repos
    )
    if config.github_remote:
        child_env[GITHUB_REMOTE_ENV] = config.github_remote
    if config.github_ssh_command:
        child_env[GITHUB_SSH_COMMAND_ENV] = config.github_ssh_command
    if config.github_ssh_command_overrides:
        child_env[GITHUB_SSH_COMMAND_OVERRIDES_ENV] = json.dumps(
            config.github_ssh_command_overrides,
            sort_keys=True,
        )
    if config.joplin_api_url:
        child_env[JOPLIN_API_URL_ENV] = config.joplin_api_url
    if config.joplin_token:
        child_env[JOPLIN_TOKEN_ENV] = config.joplin_token
    if config.joplin_notebook:
        child_env[JOPLIN_NOTEBOOK_ENV] = config.joplin_notebook
    if config.joplin_bin:
        child_env[JOPLIN_BIN_ENV] = str(config.joplin_bin.expanduser())
    if config.joplin_profile:
        child_env[JOPLIN_PROFILE_ENV] = str(config.joplin_profile.expanduser())
    child_env[JOPLIN_TIMEOUT_ENV] = str(config.joplin_timeout_seconds)
    child_env[JOPLIN_SYNC_ON_WRITE_ENV] = "1" if config.joplin_sync_on_write else "0"
    child_env[JOPLIN_PROFILE_OWNER_MODE_ENV] = config.joplin_profile_owner_mode
    if config.joplin_webdav_url:
        child_env[JOPLIN_WEBDAV_URL_ENV] = config.joplin_webdav_url
    if config.joplin_webdav_username:
        child_env[JOPLIN_WEBDAV_USERNAME_ENV] = config.joplin_webdav_username
    if config.joplin_webdav_password:
        child_env[JOPLIN_WEBDAV_PASSWORD_ENV] = config.joplin_webdav_password
    return child_env


def stop_mcp_daemon(config: MCPDaemonConfig, *, timeout: float = 10.0) -> dict[str, Any]:
    metadata = _read_metadata(config.metadata_file)
    if not metadata:
        return {**_base_status(config), "running": False, "stopped": False, "stale": False}
    pid = _metadata_pid(metadata)
    if pid is None or not _pid_alive(pid):
        _cleanup_stale_metadata(config)
        return {
            **_base_status(config),
            "running": False,
            "stopped": False,
            "stale": True,
            "pid": pid,
        }
    if not _pid_matches_metadata(pid, config, metadata):
        return {
            **_base_status(config),
            "running": False,
            "stopped": False,
            "pid": pid,
            "error": "PID does not look like the Agent PBX MCP daemon for this state root",
        }

    _terminate_process_group(pid, timeout=timeout)
    stopped = not _pid_alive(pid)
    if stopped:
        with suppress(OSError):
            config.metadata_file.unlink()
    return {
        **_base_status(config),
        "running": not stopped,
        "stopped": stopped,
        "pid": pid,
    }


def load_daemon_managed_edge(config: MCPDaemonConfig) -> ManagedEdgeManifest:
    """Apply the same local admission to standalone startup and the managed parent."""
    try:
        manifest = load_managed_edge_manifest(config.workerbee_managed_edge_config)
        if manifest.edge is not None and config.workerbee_development_resources_enabled:
            raise ValueError
        require_configured_project_scopes(
            config.resolved_db_path.parent / "workerbee-runtime" / "projects",
            manifest.project_scopes,
        )
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        raise ValueError(EDGE_CONFIG_ERROR) from None
    return manifest


def _managed_edge_preflight(config: MCPDaemonConfig) -> dict[str, str] | None:
    try:
        load_daemon_managed_edge(config)
    except ValueError:
        return {"code": "WORKERBEE_EDGE_CONFIG_INVALID", "message": EDGE_CONFIG_ERROR}
    return None


def restart_mcp_daemon(config: MCPDaemonConfig, *, timeout: float = 30.0) -> dict[str, Any]:
    edge_error = _managed_edge_preflight(config)
    if edge_error is not None:
        start = {**_base_status(config), "ok": False, "started": False, "error": edge_error}
        return {"ok": False, "stop": None, "start": start, "port_release": None}
    auth_guard = lan_auth_guard(config)
    if auth_guard is not None:
        start = {**_base_status(config), "ok": False, "started": False, "error": auth_guard}
        return {"ok": False, "stop": None, "start": start, "port_release": None}
    schema_preflight = daemon_database_preflight(config)
    if not schema_preflight["ok"]:
        start = {
            **_base_status(config),
            "ok": False,
            "started": False,
            "running": False,
            "error": schema_preflight["error"],
            "schema_preflight": schema_preflight,
        }
        return {"ok": False, "stop": None, "start": start, "port_release": None}
    stop = stop_mcp_daemon(config, timeout=min(max(timeout, 1.0), 10.0))
    port_release = _wait_for_port_release(config, timeout=min(max(timeout, 1.0), 10.0))
    if not port_release["ok"]:
        start = {
            **_base_status(config),
            "ok": False,
            "started": False,
            "running": False,
            "error": port_release["error"],
        }
        return {"ok": False, "stop": stop, "start": start, "port_release": port_release}
    start = start_mcp_daemon(config, timeout=timeout)
    return {"ok": bool(start.get("ok")), "stop": stop, "start": start, "port_release": port_release}


def mcp_daemon_status(config: MCPDaemonConfig) -> dict[str, Any]:
    metadata = _read_metadata(config.metadata_file)
    status = _base_status(config)
    schema_preflight = daemon_database_preflight(config)
    if not metadata:
        return {
            **status,
            "running": False,
            "stale": False,
            "start_blocked": not bool(schema_preflight["ok"]),
            "schema_preflight": schema_preflight,
        }
    pid = _metadata_pid(metadata)
    running = bool(pid and _pid_alive(pid) and _pid_matches_metadata(pid, config, metadata))
    return {
        **status,
        **metadata,
        "pid": pid,
        "running": running,
        "stale": bool(pid and not running),
        "start_blocked": not bool(schema_preflight["ok"]),
        "schema_preflight": schema_preflight,
    }


def daemon_database_preflight(config: MCPDaemonConfig) -> dict[str, Any]:
    """Inspect daemon schema compatibility without mutating SQLite state."""

    path = config.resolved_db_path
    if not path.exists():
        return {
            "ok": True,
            "state": "new",
            "database_path": str(path),
            "current_schema": None,
            "required_schema": SCHEMA_VERSION,
            "integrity": None,
        }
    try:
        uri = f"file:{path}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            # Startup needs a bounded corruption signal, while the explicit
            # migration verify command owns the full integrity/foreign-key
            # audit.  ``quick_check(1)`` avoids making every status/start call
            # perform the more expensive exhaustive index validation.
            integrity_row = conn.execute("PRAGMA quick_check(1)").fetchone()
            integrity = str(integrity_row[0]) if integrity_row else "unknown"
            metadata_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metadata'"
            ).fetchone()
            schema_row = (
                conn.execute(
                    "SELECT value FROM metadata WHERE key = 'schema_version'"
                ).fetchone()
                if metadata_exists
                else None
            )
            schema = int(schema_row[0]) if schema_row else 0
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        return _schema_preflight_failure(
            config,
            code="MCP_DATABASE_INSPECTION_FAILED",
            message="Agent PBX database could not be inspected safely",
            current_schema=None,
            integrity=None,
            detail=f"{type(exc).__name__}: {exc}",
        )
    if integrity != "ok":
        return _schema_preflight_failure(
            config,
            code="MCP_DATABASE_INTEGRITY_FAILED",
            message="Agent PBX database failed integrity verification",
            current_schema=schema,
            integrity=integrity,
            detail="restore a verified backup before attempting migration",
        )
    if schema < SCHEMA_VERSION:
        return _schema_preflight_failure(
            config,
            code="MCP_SCHEMA_MIGRATION_REQUIRED",
            message=(
                f"Agent PBX database schema {schema} must be migrated to "
                f"{SCHEMA_VERSION} before daemon start"
            ),
            current_schema=schema,
            integrity=integrity,
            detail="the daemon was not spawned and existing metadata was not replaced",
        )
    if schema > SCHEMA_VERSION:
        return _schema_preflight_failure(
            config,
            code="MCP_SCHEMA_NEWER_THAN_RUNTIME",
            message=(
                f"Agent PBX database schema {schema} is newer than this runtime "
                f"supports ({SCHEMA_VERSION})"
            ),
            current_schema=schema,
            integrity=integrity,
            detail="install the matching Agent PBX version or restore a compatible backup",
        )
    return {
        "ok": True,
        "state": "current",
        "database_path": str(path),
        "current_schema": schema,
        "required_schema": SCHEMA_VERSION,
        "integrity": integrity,
    }


def _schema_preflight_failure(
    config: MCPDaemonConfig,
    *,
    code: str,
    message: str,
    current_schema: int | None,
    integrity: str | None,
    detail: str,
) -> dict[str, Any]:
    commands = _migration_commands(config)
    remediation_lines = [detail]
    if code == "MCP_SCHEMA_MIGRATION_REQUIRED":
        remediation_lines.extend(
            [
                f"1. {commands['dry_run']}",
                f"2. {commands['apply']}",
                f"3. {commands['verify']}",
                "4. Restart the daemon after verification passes.",
            ]
        )
    elif code == "MCP_SCHEMA_NEWER_THAN_RUNTIME":
        remediation_lines.append(f"Verify without mutation: {commands['verify']}")
    return {
        "ok": False,
        "state": "blocked",
        "database_path": str(config.resolved_db_path),
        "current_schema": current_schema,
        "required_schema": SCHEMA_VERSION,
        "integrity": integrity,
        "commands": commands,
        "error": {
            "code": code,
            "message": message,
            "details": {
                "database_path": str(config.resolved_db_path),
                "current_schema": current_schema,
                "required_schema": SCHEMA_VERSION,
                "integrity": integrity,
                "commands": commands,
            },
            "retryable": code == "MCP_SCHEMA_MIGRATION_REQUIRED",
            "remediation": "\n".join(remediation_lines),
        },
    }


def _migration_commands(config: MCPDaemonConfig) -> dict[str, str]:
    state = shlex.quote(str(config.resolved_state_root))
    database = shlex.quote(str(config.resolved_db_path))
    base = f"--state-root {state} --db {database}"
    return {
        "dry_run": f"agent-pbx migrate dry-run {base} --json",
        "apply": f"agent-pbx migrate apply {base} --retention-days 7 --json",
        "verify": f"agent-pbx migrate verify {base} --json",
    }


def _base_status(config: MCPDaemonConfig) -> dict[str, Any]:
    return {
        "agent_pbx_version": __version__,
        "host": config.host,
        "port": config.port,
        "mcp_url": config.mcp_url,
        "health_url": config.health_url,
        "db_path": str(config.resolved_db_path),
        "state_root": str(config.resolved_state_root),
        "log_file": str(config.log_file),
        "metadata_file": str(config.metadata_file),
        "codex_command": config.codex_command,
        "codex_event_bridge_enabled": config.codex_event_bridge_enabled,
        "codex_event_bridge_poll_seconds": config.codex_event_bridge_poll_seconds,
        "codex_event_bridge_transport": config.codex_event_bridge_transport,
        "codex_bin": config.codex_bin,
        "evidence_exports_enabled": config.evidence_exports_enabled,
        "evidence_export_root": (
            str(config.evidence_export_root.expanduser())
            if config.evidence_export_root
            else None
        ),
        "operator_kb_bundle_v2_enabled": config.operator_kb_bundle_v2_enabled,
        "durable_helpers_enabled": config.durable_helpers_enabled,
        "durable_helper_root": (
            str(config.durable_helper_root) if config.durable_helper_root else None
        ),
        "durable_helper_proposal_roots": [
            str(item) for item in config.durable_helper_proposal_roots
        ],
        "durable_helper_measurements_enabled": (
            config.durable_helper_measurements_enabled
        ),
        "dynamic_resources_enabled": config.dynamic_resources_enabled,
        "workerbee_development_resources_enabled": (
            config.workerbee_development_resources_enabled
        ),
        "workerbee_bin": str(config.workerbee_bin) if config.workerbee_bin else None,
        "workerbee_timeout_seconds": config.workerbee_timeout_seconds,
        "workerbee_cache_seconds": config.workerbee_cache_seconds,
        "pull_requests_enabled": config.pull_requests_enabled,
        "pull_request_merge_enabled": config.pull_request_merge_enabled,
        "issues_enabled": config.issues_enabled,
        "issue_close_enabled": config.issue_close_enabled,
        "github_bin": config.github_bin,
        "pull_request_timeout_seconds": config.pull_request_timeout_seconds,
        "pull_request_allowed_repos": list(config.pull_request_allowed_repos),
        "github_remote": config.github_remote,
        "github_ssh_command_configured": bool(config.github_ssh_command),
        "github_ssh_command_override_count": len(
            config.github_ssh_command_overrides or {}
        ),
        "tls_configured": bool(config.tls_certfile and config.tls_keyfile),
        "remote_audience": config.remote_audience,
        "remote_allowed_origins": list(config.remote_allowed_origins),
        "remote_max_clients": config.remote_max_clients,
        "remote_message_rate_per_minute": config.remote_message_rate_per_minute,
        "remote_terminal_snapshots_enabled": config.remote_terminal_snapshots_enabled,
        "legacy_polling_enabled": config.legacy_polling_enabled,
        "joplin_api_url": config.joplin_api_url,
        "joplin_notebook": config.joplin_notebook,
        "joplin_configured": bool(config.joplin_api_url and config.joplin_token),
        "joplin_bin": str(config.joplin_bin) if config.joplin_bin else None,
        "joplin_profile": str(config.joplin_profile) if config.joplin_profile else None,
        "joplin_timeout_seconds": config.joplin_timeout_seconds,
        "joplin_sync_on_write": config.joplin_sync_on_write,
        "joplin_profile_owner_mode": config.joplin_profile_owner_mode,
        "joplin_webdav_url": config.joplin_webdav_url,
        "joplin_webdav_username": config.joplin_webdav_username,
        "joplin_webdav_password_configured": bool(config.joplin_webdav_password),
    }


def _serve_argv(config: MCPDaemonConfig) -> list[str]:
    argv = [
        sys.executable,
        "-m",
        "agent_pbx",
        "mcp",
        "serve",
        "--host",
        config.host,
        "--port",
        str(config.port),
        "--db",
        str(config.resolved_db_path),
    ]
    if config.allow_insecure_lan:
        argv.append("--allow-insecure-lan")
    if config.tls_certfile:
        argv.extend(("--tls-certfile", str(config.tls_certfile)))
    if config.tls_keyfile:
        argv.extend(("--tls-keyfile", str(config.tls_keyfile)))
    if config.workerbee_managed_edge_config is not None:
        argv.extend(("--workerbee-managed-edge-config", str(config.workerbee_managed_edge_config)))
    argv.extend(("--remote-audience", config.remote_audience))
    for origin in config.remote_allowed_origins:
        argv.extend(("--remote-allowed-origin", origin))
    argv.extend(("--remote-max-clients", str(config.remote_max_clients)))
    argv.extend(
        ("--remote-message-rate", str(config.remote_message_rate_per_minute))
    )
    if config.remote_terminal_snapshots_enabled:
        argv.append("--remote-terminal-snapshots")
    if not config.legacy_polling_enabled:
        argv.append("--disable-legacy-polling")
    if config.debug:
        argv.append("--debug")
    if config.debug_smoke:
        argv.append("--debug-smoke")
    if config.log_level:
        argv.extend(["--log-level", config.log_level])
    return argv


def lan_auth_guard(config: MCPDaemonConfig) -> dict[str, Any] | None:
    if not config.lan_bound or config.allow_insecure_lan:
        return None
    token_available = bool(config.token)
    if not token_available and config.resolved_db_path.exists():
        store = Store(config.resolved_db_path)
        try:
            if store.has_tokens():
                token_available = True
        except OSError:
            pass
    if not token_available:
        return {
            "code": "LAN_BIND_REQUIRES_TOKEN",
            "message": "Agent PBX LAN daemon binds require a bearer token",
            "details": {"host": config.host, "port": config.port},
            "retryable": True,
            "remediation": (
                "Set AGENT_PBX_TOKEN, pass --token, or explicitly pass "
                "--allow-insecure-lan for a controlled lab-only run."
            ),
        }
    if not config.tls_certfile or not config.tls_keyfile:
        return {
            "code": "LAN_BIND_REQUIRES_TLS",
            "message": "Agent PBX LAN daemon binds require a TLS certificate and key",
            "details": {"host": config.host, "port": config.port},
            "retryable": True,
            "remediation": (
                "Pass --tls-certfile and --tls-keyfile, use an SSH tunnel to the "
                "loopback listener, or explicitly pass --allow-insecure-lan for a "
                "controlled lab-only run."
            ),
        }
    return None


def _mcp_port_available(config: MCPDaemonConfig) -> dict[str, Any]:
    family = socket.AF_INET6 if ":" in config.host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((config.host, int(config.port)))
    except OSError as exc:
        return {
            "ok": False,
            "error": {
                "code": "MCP_PORT_IN_USE",
                "message": f"Agent PBX MCP port {config.host}:{config.port} is already in use",
                "details": {
                    "host": config.host,
                    "port": config.port,
                    "mcp_url": config.mcp_url,
                    "error": str(exc),
                },
                "retryable": True,
                "remediation": (
                    "Stop the process using this port or run "
                    "`agent-pbx mcp start --port <port>`."
                ),
            },
        }
    return {"ok": True}


def _wait_for_port_release(config: MCPDaemonConfig, *, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + max(timeout, 0.0)
    last = _mcp_port_available(config)
    while not last["ok"] and time.monotonic() < deadline:
        time.sleep(0.2)
        last = _mcp_port_available(config)
    if last["ok"]:
        return {"ok": True, "host": config.host, "port": config.port}
    error = dict(last.get("error") or {})
    error["message"] = (
        "Agent PBX MCP port did not become available after stopping the previous daemon"
    )
    return {"ok": False, "host": config.host, "port": config.port, "error": error}


def _wait_ready(config: MCPDaemonConfig, *, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + max(timeout, 0.0)
    while time.monotonic() < deadline:
        _raise_if_dead(config)
        if _tcp_ready(config.host, config.port) and _health_ready(config.health_url):
            _raise_if_dead(config)
            return {"ready_at": time.time()}
        time.sleep(0.25)
    raise TimeoutError(f"Agent PBX MCP did not become ready at {config.mcp_url}")


def _raise_if_dead(config: MCPDaemonConfig) -> None:
    metadata = _read_metadata(config.metadata_file)
    pid = _metadata_pid(metadata)
    if pid is not None and not _pid_alive(pid):
        raise RuntimeError(f"Agent PBX MCP daemon exited early; inspect {config.log_file}")


def _tcp_ready(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def _health_ready(url: str) -> bool:
    try:
        with urlopen(url, timeout=1.0) as response:  # noqa: S310 - local dev URL
            return int(response.status) == 200
    except (OSError, URLError):
        return False


def _cleanup_failed_start(config: MCPDaemonConfig) -> None:
    metadata = _read_metadata(config.metadata_file)
    pid = _metadata_pid(metadata)
    if pid is not None and _pid_alive(pid):
        _terminate_process_group(pid, timeout=5.0)
    _cleanup_stale_metadata(config)


def _cleanup_stale_metadata(config: MCPDaemonConfig) -> None:
    with suppress(OSError):
        config.metadata_file.unlink()


def _start_error(
    config: MCPDaemonConfig,
    exc: Exception,
    *,
    code: str,
) -> dict[str, Any]:
    return {
        **_base_status(config),
        "ok": False,
        "started": False,
        "running": False,
        "error": {
            "code": code,
            "message": str(exc),
            "retryable": True,
        },
    }


def _read_metadata(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_metadata(path: Path, metadata: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")


def _metadata_pid(metadata: dict[str, Any]) -> int | None:
    try:
        pid = int(metadata.get("pid"))
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_matches_metadata(
    pid: int, config: MCPDaemonConfig, metadata: dict[str, Any]
) -> bool:
    if str(metadata.get("state_root") or "") != str(config.resolved_state_root):
        return False
    cmdline_path = Path("/proc") / str(pid) / "cmdline"
    try:
        raw = cmdline_path.read_bytes()
    except OSError:
        return not Path("/proc").exists()
    cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
    return "agent_pbx" in cmdline and "mcp" in cmdline and "serve" in cmdline


def _terminate_process_group(pid: int, *, timeout: float) -> None:
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGTERM)
    deadline = time.monotonic() + max(timeout, 0.0)
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _pid_alive(pid):
        with suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
