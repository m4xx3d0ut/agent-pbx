from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    status,
)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from . import __version__
from .auth import (
    require_token,
)
from .config import OPERATOR_WORKERBEE_DEFAULT_PROFILE_ENV, ServerConfig
from .compat import compatibility_posture
from .codex_cli import update_codex_cli_package
from .codex_config import load_codex_config_view, patch_codex_config
from .codex.capabilities import CodexCapabilityProbe
from .codex.event_bridge import CodexAppServerEventBridge
from .codex.skills import ManagedSkillPackService
from .debug_smoke import DebugSmokeConfig, run_debug_smoke_reports
from .files import AgentFileService
from .terminal_editor import ManagedTerminalEditorService
from .workerbee import WorkerBeeStatusService
from .workerbee_application import (
    WorkerBeeApplicationService,
    WorkerBeeBindingProjectionService,
)
from .workerbee_gateway import (
    WorkerBeeGatewayService,
    create_workerbee_gateway_app,
)
from .workerbee_access import WorkerBeeAccessPolicyService
from .workerbee_edge_composition import ManagedEdgeAdapter, ManagedEdgeConfig, ManagedEdgeWorkspaceService
from .workerbee_project_service import WorkerBeeProjectServices, require_configured_project_scopes
from .workerbee_projection import reconcile_workerbee_gateway_startup
from .workerbee_runtime import WorkerBeeRuntimeRegistry
from .workerbee_workspace import WorkerBeeWorkspaceService
from .workerbee_policy import (
    WorkerBeeWorkspacePolicyService,
)
from .workerbee_snapshot_policy import (
    WorkerBeeSnapshotPolicyService,
)
from .workerbee_mcp import call_workerbee_mcp_tool
from .workerbee_controlled_run import (
    WorkerBeeControlledRunService,
)
from .workerbee_controlled_run_executor import WorkerBeeControlledRunExecutor
from .workerbee_switcher import WorkerBeeSwitchService
from .events import EventClientRegistry, EventStreamService
from .agent_plugins.campaigns import PluginCampaigns
from .agent_plugins.routes import register_plugin_routes
from .agent_plugins.catalog_routes import register_catalog_routes
from .agent_plugins.seats import PluginSeats
from .agent_plugins.workspaces import PluginWorkspaces
from .agent_plugins.note_reader import NOTE_SCOPES_ENV, PluginNoteReader
from .agent_plugins.runner import IsolatedRunner
from .agent_plugins.service import InputProvider, PluginService
from .agent_plugins.sources import QualifiedSourceSupervisor
from .scheduler_adapter import configured_scheduler
from .demo.capture_broker import CaptureBroker, CaptureProfile, PLUGIN_ID as CAPTURE_PLUGIN_ID
from .demo.capture_routes import register_capture_routes
from .api_routes import (
    ApiServices,
    EvidenceExportService,
    register_agent_lifecycle_routes,
    register_command_routes,
    register_durable_helper_routes,
    register_dynamic_resource_routes,
    register_evidence_routes,
    register_file_editor_routes,
    register_github_routes,
    register_joplin_routes,
    register_operator_kb_v2_routes,
    register_operator_routes,
    register_operator_authority_routes,
    register_protected_provider_routes,
    register_runtime_routes,
    register_remote_event_routes,
    register_workerbee_routes,
    run_operator_call,
)
from .durable_helpers import DurableHelperRegistry
from .dynamic_resources import DynamicResourceBroker
from .workerbee_development_resources import (
    WorkerBeeDevelopmentAdapter,
    workerbee_development_resource_providers,
)
from .codex.runtime import CodexRuntimeService
from .joplin import (
    JoplinConfig,
    JoplinGateway,
    JoplinService,
)
from .lifecycle import LifecycleService
from .issues import (
    IssueConfig,
    IssueService,
)
from .mcp_tools import create_mcp_asgi_app
from .agent_messaging import configured_messaging
from .api_routes.agent_messaging import register_messaging_issuer
from .api_routes.scope_permissions import register_scope_permissions
from .scope_host import configured_host_operations
from .scope_loopback import configured_loopback_reads
from .scope_microk8s import read_horizon
from .scope_permissions import (
    READS as HORIZON_SCOPE_READS,
    TARGET as HORIZON_SCOPE_TARGET,
    ScopePermissions,
    configured_scope_requesters,
    configured_scope_review_digest,
)
from .managed_runtime import ManagedRuntimeService
from .agent_adoption import AgentPaneAdoptionService
from .operator import (
    OperatorService,
)
from .operator_broker import OperatorBrokerService
from .operator_authority import OperatorAuthorityService
from .protected_provider import ProtectedProviderDiagnosticService
from .pairing import PairRequest, PairResponse, issue_pairing_token
from .pull_requests import (
    PullRequestConfig,
    PullRequestService,
)
from .runtime_tmux import (
    list_runtime_panes,
    RuntimeServerMode,
    TmuxServerIdentity,
    adopt_managed_runtime_server,
    assess_runtime_mapping,
    normalize_runtime_server_mode,
    process_start_ticks,
    probe_runtime_panes,
    runtime_mapping_tmux_binary,
    runtime_server_id,
    validate_tmux_socket,
)
from .remote import (
    capture_terminal_snapshot,
)
from .security import generate_pairing_code
from .store import Store


logger = logging.getLogger("agent_pbx.api")


async def inspect_tmux_runtime_mapping_live(
    mapping: Mapping[str, Any],
) -> dict[str, object]:
    """Assess one runtime against its live socket, pane, and process evidence."""

    socket_path = Path(str(mapping.get("socket_path") or ""))
    ready, message = await asyncio.to_thread(validate_tmux_socket, socket_path)
    if not ready:
        return {
            "state": "server_lost",
            "safe": False,
            "message": message,
            "repair_pane_id": None,
        }
    mode = normalize_runtime_server_mode(mapping.get("server_mode"))
    identity = TmuxServerIdentity(
        mode,
        mode,
        str(mapping.get("server_id") or runtime_server_id(socket_path)),
        str(socket_path),
        True,
        mode is not RuntimeServerMode.DEDICATED,
        tmux_bin=runtime_mapping_tmux_binary(mapping),
    )
    responsive, response_message, panes = await asyncio.to_thread(
        probe_runtime_panes,
        identity,
    )
    if not responsive:
        return {
            "state": "server_lost",
            "safe": False,
            "message": response_message,
            "repair_pane_id": None,
        }
    selected = next(
        (pane for pane in panes if pane.pane_id == mapping.get("pane_id")),
        None,
    )
    ticks = await asyncio.to_thread(
        process_start_ticks,
        selected.pane_pid if selected is not None else None,
    )
    return assess_runtime_mapping(
        mapping,
        panes,
        observed_start_ticks=ticks,
    ).public_dict()



def create_app(
    config: ServerConfig | None = None,
    *,
    workerbee_development_adapter: WorkerBeeDevelopmentAdapter | None = None,
    plugin_runner: IsolatedRunner | None = None,
    plugin_inputs: dict[str, InputProvider] | None = None,
    plugin_source_root: Path | None = None,
    plugin_source_supervisor: QualifiedSourceSupervisor | None = None,
    plugin_daemon_owner: bool = False,
) -> FastAPI:
    resolved_config = config or ServerConfig()
    edge_config = resolved_config.workerbee_managed_edge
    if resolved_config.workerbee_project_scopes and edge_config is None:
        raise ValueError("WorkerBee project routes require fixed managed peers")
    if edge_config is not None:
        if (
            type(edge_config) is not ManagedEdgeConfig
            or workerbee_development_adapter is not None
        ):
            raise ValueError("invalid managed WorkerBee edge configuration")
        edge_config.validated()
    workerbee_state_root = resolved_config.db_path.parent / "workerbee-runtime"
    require_configured_project_scopes(
        workerbee_state_root / "projects", resolved_config.workerbee_project_scopes,
    )
    store = Store(resolved_config.db_path)
    store.init()
    plugins = PluginService(
        resolved_config.db_path,
        enabled=resolved_config.agent_plugins_enabled,
        runner=plugin_runner,
        providers=plugin_inputs,
        source_root=plugin_source_root,
        source_supervisor=plugin_source_supervisor,
    )
    joplin_config = JoplinConfig(
        api_url=resolved_config.joplin_api_url,
        token=resolved_config.joplin_token,
        notebook=resolved_config.joplin_notebook,
        joplin_bin=resolved_config.joplin_bin,
        profile=resolved_config.joplin_profile,
        timeout_seconds=resolved_config.joplin_timeout_seconds,
        sync_on_write=resolved_config.joplin_sync_on_write,
        profile_owner_mode=resolved_config.joplin_profile_owner_mode,
        webdav_url=resolved_config.joplin_webdav_url,
        webdav_username=resolved_config.joplin_webdav_username,
        webdav_password_configured=(
            resolved_config.joplin_webdav_password_configured
        ),
    )
    joplin = JoplinGateway(
        store,
        JoplinService(replace(joplin_config, sync_on_write=False)),
        sync_on_write=joplin_config.sync_on_write,
    )
    pull_requests = PullRequestService(
        PullRequestConfig(
            enabled=resolved_config.pull_requests_enabled,
            merge_enabled=resolved_config.pull_request_merge_enabled,
            gh_bin=resolved_config.github_bin,
            timeout_seconds=resolved_config.pull_request_timeout_seconds,
            allowed_repos=resolved_config.pull_request_allowed_repos,
            github_remote=resolved_config.github_remote,
            github_ssh_command=resolved_config.github_ssh_command,
            github_ssh_command_overrides=(
                resolved_config.github_ssh_command_overrides or {}
            ),
        )
    )
    issues = IssueService(
        IssueConfig(
            enabled=resolved_config.issues_enabled,
            close_enabled=resolved_config.issue_close_enabled,
            gh_bin=resolved_config.github_bin,
            timeout_seconds=resolved_config.pull_request_timeout_seconds,
            allowed_repos=resolved_config.pull_request_allowed_repos,
            github_remote=resolved_config.github_remote,
            github_ssh_command=resolved_config.github_ssh_command,
            github_ssh_command_overrides=(
                resolved_config.github_ssh_command_overrides or {}
            ),
        )
    )
    messaging = configured_messaging(
        store, resolved_config.db_path.parent / "agent-messages.sqlite",
        resolved_config.remote_audience,
        allow_codex_queue=not resolved_config.lan_bound,
    )
    scope_requesters = configured_scope_requesters()
    scope_review_digest = configured_scope_review_digest()
    scope_permissions = None
    if (
        scope_requesters and scope_review_digest and messaging is not None
        and resolved_config.token and resolved_config.dynamic_resources_enabled
        and not resolved_config.lan_bound
    ):
        scope_cluster = os.getenv("AGENT_PBX_MICROK8S_SCOPE_CA_SHA256", "")
        loopback = configured_loopback_reads()
        commands = configured_host_operations()
        if (
            loopback.keys() & (HORIZON_SCOPE_READS.keys() | commands.keys())
            or commands.keys() & HORIZON_SCOPE_READS.keys()
        ):
            raise ValueError("Host scope providers must have distinct operation names")
        operations = {name: read.scope() for name, read in loopback.items()}
        operations.update({name: command.scope() for name, command in commands.items()})
        if re.fullmatch(r"[0-9a-f]{64}", scope_cluster):
            operations.update({
                name: {"target": HORIZON_SCOPE_TARGET, "cluster_identity": scope_cluster}
                for name in HORIZON_SCOPE_READS
            })

        def read_scoped_operation(operation):
            if operation in loopback:
                return loopback[operation].read()
            return read_horizon(operation, cluster_identity=scope_cluster)

        scope_permissions = ScopePermissions(
            store, resolved_config.db_path.parent / "scope-permissions.sqlite",
            scope_requesters, read_scoped_operation,
            cluster_identity=scope_cluster,
            operations=operations,
            host_commands=commands,
        )
    scheduler = (
        configured_scheduler(store, resolved_config.db_path.parent, plugins.continuations)
        if plugin_daemon_owner and messaging is not None and plugins.continuations is not None
        else None
    )
    plugin_campaigns = (
        PluginCampaigns(plugins.continuations, messaging)
        if plugin_daemon_owner and plugins.continuations is not None
        and messaging is not None and messaging.scopes is not None else None
    )
    workerbee = WorkerBeeStatusService(
        workerbee_bin=resolved_config.workerbee_bin,
        timeout_seconds=resolved_config.workerbee_timeout_seconds,
        cache_seconds=resolved_config.workerbee_cache_seconds,
    )
    workerbee_runtime = WorkerBeeRuntimeRegistry.for_daemon(workerbee_state_root)
    workerbee_edge = (
        ManagedEdgeAdapter(edge_config, workerbee_runtime.selected)
        if edge_config is not None and edge_config.manage_default else None
    )
    if workerbee_edge is not None:
        workerbee_workspaces = ManagedEdgeWorkspaceService(
            workerbee_state_root / "workspaces", edge=workerbee_edge,
        )
    else:
        workerbee_workspaces = WorkerBeeWorkspaceService(
            workerbee_state_root / "workspaces",
            helper_bin=resolved_config.workerbee_trusted_direct_helper_bin,
            trusted_direct_receipt_root=(
                resolved_config.workerbee_trusted_direct_receipt_root
            ),
            trusted_direct_runtime_prefix=(
                resolved_config.workerbee_trusted_direct_runtime_prefix
            ),
            trusted_direct_approved_roots=(
                resolved_config.workerbee_trusted_direct_approved_roots
            ),
            trusted_direct_administrator_ceiling=(
                resolved_config.workerbee_trusted_direct_administrator_ceiling
            ),
        )
    workerbee_workspace_policy = WorkerBeeWorkspacePolicyService(store)
    workerbee_snapshot_policy = WorkerBeeSnapshotPolicyService(store)
    workerbee_access_environ = dict(os.environ)
    if (
        resolved_config.operator_workerbee_default_profile != "local-deploy"
        or OPERATOR_WORKERBEE_DEFAULT_PROFILE_ENV in workerbee_access_environ
    ):
        workerbee_access_environ[OPERATOR_WORKERBEE_DEFAULT_PROFILE_ENV] = (
            resolved_config.operator_workerbee_default_profile
        )
    workerbee_access_policy = WorkerBeeAccessPolicyService(
        store,
        environ=workerbee_access_environ,
        allow_caller_admissions=not resolved_config.lan_bound and bool(resolved_config.token),
    )
    workerbee_controlled_runs = WorkerBeeControlledRunService(
        store,
        workerbee_runtime,
    )
    workerbee_controlled_run_executor = WorkerBeeControlledRunExecutor(
        store,
        workerbee_controlled_runs,
        workerbee_runtime,
        **({"tool_caller": workerbee_edge.unsupported_tool} if workerbee_edge else {}),
    )
    operator_authority = OperatorAuthorityService(
        store,
        workerbee_access=workerbee_access_policy,
        workerbee_workspace=workerbee_workspace_policy,
    )

    workerbee_binding_projection = WorkerBeeBindingProjectionService(store)

    gateway_defaults = dict(
        binding_refreshed=workerbee_binding_projection.record_workspace_refresh,
        binding_validated=workerbee_binding_projection.record_binding_validation,
        workspace_policy=workerbee_workspace_policy,
        snapshot_policy=workerbee_snapshot_policy,
    )
    workerbee_projects = (
        WorkerBeeProjectServices(
            workerbee_state_root / "projects", resolved_config.workerbee_project_scopes, edge_config,
            store=store, default_workspaces=workerbee_workspaces, gateway_defaults=gateway_defaults,
        )
        if resolved_config.workerbee_project_scopes else None
    )
    workerbee_gateway = WorkerBeeGatewayService(
        workerbee_state_root / "gateway",
        workerbee_runtime,
        workerbee_workspaces,
        binding_scope=workerbee_projects.require_default_binding if workerbee_projects else None,
        target_scope=workerbee_projects.require_default_source if workerbee_projects else None,
        argument_scope=workerbee_projects.require_default_arguments if workerbee_projects else None,
        **gateway_defaults,
    )
    seats = (
        PluginSeats(store, plugins.repository)
        if resolved_config.agent_plugins_enabled and plugin_daemon_owner and messaging is not None
        else None
    )
    if seats is not None and scope_permissions is not None:
        scope_permissions.seat_artifact = seats.scope_artifact
    capture_path = os.getenv("AGENT_PBX_CAPTURE_PROFILE", "")
    capture = None
    if capture_path and seats is not None and not resolved_config.lan_bound:
        def capture_artifact():
            return next((row["digest"] for row in plugins.repository.installed_packages()
                         if row["plugin_id"] == CAPTURE_PLUGIN_ID), None)
        capture = CaptureBroker(resolved_config.db_path.parent, store, CaptureProfile.load(capture_path),
                                capture_artifact, seat_admission=seats.capture_admission)
        seats.has_capture_jobs = capture.has_open_jobs
    plugin_workspaces = (
        PluginWorkspaces(seats, workerbee_projects)
        if seats is not None and workerbee_projects is not None and not resolved_config.lan_bound
        else None
    )
    note_policy = os.getenv(NOTE_SCOPES_ENV, "")
    plugin_notes = (
        PluginNoteReader(store, joplin, seats, note_policy)
        if note_policy and seats is not None and not resolved_config.lan_bound and joplin.config.configured
        else None
    )
    mcp_asgi_app, mcp_server = create_mcp_asgi_app(
        store,
        resolved_config,
        joplin,
        pull_requests=pull_requests,
        issues=issues,
        messaging=messaging,
        scope_permissions=scope_permissions,
        continuations=plugins.continuations if plugin_daemon_owner else None,
        plugin_campaigns=plugin_campaigns,
        plugin_workspaces=plugin_workspaces,
        scheduler=scheduler,
        capture=capture,
        plugin_notes=plugin_notes,
    )
    workerbee_gateway_app = create_workerbee_gateway_app(workerbee_gateway)

    workerbee_switcher = WorkerBeeSwitchService(
        state_root=resolved_config.db_path.parent / "workerbee-switch",
        cache_invalidator=workerbee.clear_cache,
        impact_provider=lambda: workerbee_gateway.switch_impact(workerbee_controlled_runs.impact()),
        cutover=workerbee_runtime.cutover,
        adapter=workerbee_edge,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            if resolved_config.managed_tmux_adopt_socket is not None:
                app.state.managed_tmux_startup = await asyncio.to_thread(
                    adopt_managed_runtime_server, resolved_config.managed_tmux_adopt_socket,
                )
            if capture is not None:
                async def close_capture():
                    await asyncio.to_thread(capture.close)
                stack.push_async_callback(close_capture)
            await stack.enter_async_context(plugins.lifespan(daemon_owner=plugin_daemon_owner))
            await stack.enter_async_context(workerbee_switcher.controller_lifespan())
            await stack.enter_async_context(mcp_server.session_manager.run())
            await stack.enter_async_context(workerbee_gateway_app.session_manager.run())
            if workerbee_switcher.admission_open:
                await asyncio.to_thread(app.state.workerbee_application.reconcile_gateway_startup)
            if workerbee_projects is not None:
                for scoped in workerbee_projects.by_id.values():
                    await asyncio.to_thread(scoped.switch.start, scoped.scope.initial_backend)
                    stack.callback(scoped.cutover.stop)
                    await stack.enter_async_context(scoped.transport.session_manager.run())
                    if scoped.cutover.posture()["admission"] == "open":
                        delegated = plugin_workspaces.lease_references(scoped.scope.project_id) if plugin_workspaces else None
                        await asyncio.to_thread(reconcile_workerbee_gateway_startup, store, scoped.gateway, delegated)
            smoke_task: asyncio.Task[None] | None = None
            joplin_sync_task: asyncio.Task[None] | None = None
            if resolved_config.debug_smoke:
                smoke_config = DebugSmokeConfig(
                    duration_seconds=resolved_config.debug_smoke_duration_seconds,
                    min_interval_seconds=(
                        resolved_config.debug_smoke_min_interval_seconds
                    ),
                    max_interval_seconds=(
                        resolved_config.debug_smoke_max_interval_seconds
                    ),
                )
                smoke_task = asyncio.create_task(
                    run_debug_smoke_reports(store, smoke_config),
                    name="agent-pbx-debug-smoke",
                )
            if joplin.config.configured:
                await bootstrap_joplin_server(store, joplin)
                joplin_sync_task = asyncio.create_task(
                    run_joplin_sync_worker(store, joplin),
                    name="agent-pbx-joplin-sync",
                )
            await app.state.codex_event_bridge.start()
            if workerbee_switcher.admission_open:
                await app.state.workerbee_controlled_run_executor.start()
            if scheduler is not None:
                await stack.enter_async_context(scheduler.lifecycle())
            def coordinator_wake_tick() -> None:
                if plugin_campaigns is not None and plugin_campaigns.tracks is not None and messaging is not None:
                    plugin_campaigns.tracks.retry_wakes(messaging.delivery)

            message_task = asyncio.create_task(messaging.run(coordinator_wake_tick)) if messaging is not None else None
            try:
                yield
            finally:
                if message_task is not None:
                    message_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await message_task
                await app.state.workerbee_controlled_run_executor.stop()
                await app.state.codex_event_bridge.stop()
                with suppress(Exception):
                    shutdown_editor = getattr(
                        app.state.terminal_editor,
                        "shutdown",
                        app.state.terminal_editor.stop_all,
                    )
                    await asyncio.to_thread(shutdown_editor)
                if joplin_sync_task is not None:
                    joplin_sync_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await joplin_sync_task
                if smoke_task is not None:
                    smoke_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await smoke_task

    app = FastAPI(
        title="Agent PBX",
        version=__version__,
        lifespan=lifespan,
        debug=resolved_config.debug,
    )
    app.state.config = resolved_config
    app.state.store = store
    app.state.agent_plugins = plugins

    if messaging is not None:
        register_messaging_issuer(app, messaging)
    if scope_permissions is not None:
        register_scope_permissions(app, scope_permissions, scope_review_digest)
    app.state.evidence_exports = EvidenceExportService(
        store,
        root=(
            resolved_config.evidence_export_root
            or resolved_config.db_path.parent / "evidence-exports"
        ),
        enabled=resolved_config.evidence_exports_enabled,
    )
    app.state.event_stream = EventStreamService(store)
    app.state.event_clients = EventClientRegistry(
        max_clients=max(1, resolved_config.remote_max_clients),
        message_rate_per_minute=max(
            1,
            resolved_config.remote_message_rate_per_minute,
        ),
    )
    app.state.codex_capabilities = CodexCapabilityProbe(
        cache_path=resolved_config.db_path.parent / "codex-capabilities-v2.json"
    )
    app.state.codex_runtime = CodexRuntimeService(store)
    app.state.codex_event_bridge = CodexAppServerEventBridge(
        store,
        app.state.codex_runtime,
        codex_bin=resolved_config.codex_bin,
        enabled=resolved_config.codex_event_bridge_enabled,
        poll_seconds=resolved_config.codex_event_bridge_poll_seconds,
        transport=resolved_config.codex_event_bridge_transport,
    )
    app.state.files = AgentFileService()
    app.state.terminal_editor = ManagedTerminalEditorService(
        app.state.files,
        runtime_root=resolved_config.db_path.parent / "editor-runtimes",
        store=store,
    )
    app.state.joplin = joplin
    app.state.workerbee = workerbee
    app.state.workerbee_runtime = workerbee_runtime
    app.state.workerbee_projects = workerbee_projects
    app.state.workerbee_workspaces = workerbee_workspaces
    app.state.workerbee_workspace_policy = workerbee_workspace_policy
    app.state.workerbee_snapshot_policy = workerbee_snapshot_policy
    app.state.workerbee_access_policy = workerbee_access_policy
    app.state.workerbee_controlled_runs = workerbee_controlled_runs
    app.state.workerbee_controlled_run_executor = workerbee_controlled_run_executor
    app.state.operator_authority = operator_authority
    app.state.workerbee_gateway = workerbee_gateway
    app.state.workerbee_switcher = workerbee_switcher
    app.state.workerbee_application = WorkerBeeApplicationService(
        store,
        status_service=lambda: app.state.workerbee,
        runtime_registry=lambda: app.state.workerbee_runtime,
        workspace_service=lambda: app.state.workerbee_workspaces,
        workspace_policy=lambda: app.state.workerbee_workspace_policy,
        snapshot_policy=lambda: app.state.workerbee_snapshot_policy,
        access_policy=lambda: app.state.workerbee_access_policy,
        gateway=lambda: app.state.workerbee_gateway,
        switcher=lambda: app.state.workerbee_switcher,
        call_mcp_tool=workerbee_edge.unsupported_tool if workerbee_edge else (
            lambda endpoint, tool, arguments: call_workerbee_mcp_tool(endpoint, tool, arguments)
        ),
    )
    app.state.pull_requests = pull_requests
    app.state.issues = issues
    app.state.durable_helpers = DurableHelperRegistry(
        store,
        root=(
            resolved_config.durable_helper_root
            or resolved_config.db_path.parent / "durable-helpers"
        ),
        approved_source_roots=resolved_config.durable_helper_proposal_roots,
        enabled=resolved_config.durable_helpers_enabled,
        measurements_enabled=(
            resolved_config.durable_helper_measurements_enabled
        ),
    )
    app.state.dynamic_resources = DynamicResourceBroker(
        store,
        enabled=resolved_config.dynamic_resources_enabled,
        providers=workerbee_development_resource_providers(
            enabled=resolved_config.workerbee_development_resources_enabled,
            adapter=workerbee_development_adapter,
        ),
    )
    app.state.workerbee_development_resources = {
        "enabled": resolved_config.workerbee_development_resources_enabled,
        "provider_configured": workerbee_development_adapter is not None,
    }
    app.state.operator_service = OperatorService(
        store,
        durable_helpers=app.state.durable_helpers,
        dynamic_resources=app.state.dynamic_resources,
        codex_runtime=app.state.codex_runtime,
    )
    if messaging is not None:
        messaging.delivery = app.state.operator_service.idle_target_delivery
    app.state.operator_broker_service = OperatorBrokerService(store)
    app.state.protected_provider_diagnostics = ProtectedProviderDiagnosticService(
        store
    )
    app.state.api_services = ApiServices(
        config=resolved_config,
        evidence_exports=app.state.evidence_exports,
        operator_service=app.state.operator_service,
        durable_helpers=app.state.durable_helpers,
        dynamic_resources=app.state.dynamic_resources,
        protected_provider_diagnostics=app.state.protected_provider_diagnostics,
    )
    app.state.managed_runtime = ManagedRuntimeService(
        store,
        codex_bin=resolved_config.codex_bin,
    )
    app.state.agent_pane_adoption = AgentPaneAdoptionService(store)
    app.state.lifecycle = LifecycleService(store)
    if resolved_config.debug:
        app.add_middleware(DebugRequestLogMiddleware)
    app.mount("/mcp", mcp_asgi_app)
    app.mount("/workerbee-mcp", workerbee_gateway_app.app)
    if workerbee_projects is not None:
        for scoped in workerbee_projects.by_id.values():
            app.mount(scoped.gateway_prefix, scoped.transport.app)

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        return {
            "ok": True,
            "service": "agent-pbx",
            "version": __version__,
            "compatibility": compatibility_posture(
                polling=resolved_config.legacy_polling_enabled
            ).public_dict(),
            "codex_event_bridge": app.state.codex_event_bridge.public_status(),
            **({"managed_tmux_startup": app.state.managed_tmux_startup}
               if resolved_config.managed_tmux_adopt_socket is not None else {}),
        }

    @app.get("/v1/auth/check", dependencies=[Depends(require_token)])
    async def auth_check() -> dict[str, object]:
        return {"ok": True}

    register_runtime_routes(
        app,
        inspect_tmux_runtime_mapping_live=inspect_tmux_runtime_mapping_live,
        list_runtime_panes=list_runtime_panes,
        load_codex_config_view=load_codex_config_view,
        patch_codex_config=patch_codex_config,
        process_start_ticks=process_start_ticks,
        update_codex_cli_package=update_codex_cli_package,
        _managed_skill_service=_managed_skill_service,
    )

    register_agent_lifecycle_routes(
        app,
        resolved_config=resolved_config,
    )

    register_operator_routes(app)
    if resolved_config.agent_plugins_enabled:
        if seats is not None:
            messaging.seat_credentials_admitted = seats.credentials_admitted
            app.state.plugin_seats = seats
        if plugin_campaigns is not None and seats is not None:
            def coordinator_allowed(agent: str, thread: str) -> bool:
                return (seats.scope_artifact(agent, thread) is not None
                        and seats.has_capability(agent, thread, "campaign_handoff"))

            plugin_campaigns.coordinator_allowed = coordinator_allowed
        register_plugin_routes(app, plugins, plugin_campaigns, seats, plugin_workspaces)
        register_catalog_routes(app, plugins, seats, plugin_campaigns, scheduler)
    if scheduler is not None:
        scheduler.delivery = app.state.operator_service.idle_target_delivery
        scheduler.register_routes(app)
    if capture is not None:
        register_capture_routes(app, capture)

    register_evidence_routes(app, app.state.api_services)

    register_workerbee_routes(
        app,
        workerbee_application=app.state.workerbee_application,
        call_workerbee_mcp_tool=workerbee_edge.unsupported_tool if workerbee_edge else (
            lambda *args, **kwargs: call_workerbee_mcp_tool(*args, **kwargs)
        ),
    )

    register_operator_authority_routes(app)

    register_github_routes(app)

    register_joplin_routes(app)

    register_file_editor_routes(app)

    register_operator_kb_v2_routes(
        app,
        app.state.api_services,
        run_operator_call,
    )

    register_durable_helper_routes(
        app,
        app.state.api_services,
        run_operator_call,
    )

    register_dynamic_resource_routes(
        app,
        app.state.api_services,
        run_operator_call,
    )

    register_protected_provider_routes(app, app.state.api_services)

    register_command_routes(
        app,
        resolved_config=resolved_config,
    )

    register_remote_event_routes(
        app,
        resolved_config=resolved_config,
        store=store,
        capture_terminal_snapshot=lambda *args, **kwargs: capture_terminal_snapshot(
            *args, **kwargs
        ),
    )

    return app


def _managed_skill_service(
    store: Store,
    agent_id: str,
    pack_names: list[str] | None = None,
) -> ManagedSkillPackService:
    agent = store.get_agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    metadata = agent.get("metadata")
    cwd = metadata.get("cwd") if isinstance(metadata, dict) else None
    if not isinstance(cwd, str) or not cwd.strip():
        raise HTTPException(status_code=409, detail="agent metadata.cwd is unavailable")
    path = Path(cwd).expanduser()
    if not path.is_absolute():
        raise HTTPException(status_code=409, detail="agent metadata.cwd must be absolute")
    try:
        root = path.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(status_code=409, detail="agent project root is unavailable") from exc
    if not root.is_dir():
        raise HTTPException(status_code=409, detail="agent project root is not a directory")
    try:
        if pack_names:
            return ManagedSkillPackService(root, pack_names=pack_names)
        defaults = ["agent-pbx-base", "roses-architect"]
        if str(agent.get("agent_type") or "caller") == "operator":
            defaults.append("operator-role")
            metadata = agent.get("metadata")
            if isinstance(metadata, dict) and (
                metadata.get("fork_purpose") == "review"
                or metadata.get("access_mode") == "review_readonly"
            ):
                defaults.append("review-role")
        else:
            defaults.append("agent-role")
        return ManagedSkillPackService(root, pack_names=defaults)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def run_joplin_sync_worker(
    store: Store,
    joplin: JoplinGateway,
    *,
    interval_seconds: float = 2.0,
) -> None:
    while True:
        job = store.claim_next_joplin_sync_job()
        if job is None:
            await asyncio.sleep(interval_seconds)
            continue
        try:
            await asyncio.to_thread(joplin.run_sync_job, job)
        except Exception as exc:  # noqa: BLE001 - sync status should retain cause
            completed = store.complete_joplin_sync_job(
                str(job["sync_id"]),
                success=False,
                error=str(exc),
                error_code=str(getattr(exc, "code", "JOPLIN_SYNC_ERROR")),
            )
            store.append_event(
                "joplin_sync_failed",
                {
                    "sync_id": job["sync_id"],
                    "reason": job["reason"],
                    "agent_id": job.get("agent_id"),
                    "note_id": job.get("note_id"),
                    "message": str(exc),
                    "error_code": str(
                        getattr(exc, "code", "JOPLIN_SYNC_ERROR")
                    ),
                },
                str(job["sync_id"]),
            )
            logger.warning("Joplin sync job failed: %s", completed or job)
            continue
        completed = store.complete_joplin_sync_job(
            str(job["sync_id"]),
            success=True,
        )
        store.append_event(
            "joplin_sync_succeeded",
            {
                "sync_id": job["sync_id"],
                "reason": job["reason"],
                "agent_id": job.get("agent_id"),
                "note_id": job.get("note_id"),
            },
            str(job["sync_id"]),
        )
        logger.debug("Joplin sync job succeeded: %s", completed or job)


async def bootstrap_joplin_server(
    store: Store,
    joplin: JoplinGateway,
) -> dict[str, Any] | None:
    """Restore a configured managed Joplin server without blocking PBX startup."""

    try:
        result = await asyncio.to_thread(joplin.bootstrap_server)
    except Exception as exc:  # noqa: BLE001 - PBX remains usable without Joplin
        payload = {
            "state": "failed",
            "started": False,
            "error_code": str(
                getattr(exc, "code", "JOPLIN_PROFILE_BOOTSTRAP_FAILED")
            ),
            "message": str(exc),
        }
        store.append_event("joplin_server_bootstrap_failed", payload, "joplin")
        logger.warning("Joplin managed server bootstrap failed: %s", exc)
        return None

    event_type = (
        "joplin_server_bootstrap_started"
        if result.get("started")
        else "joplin_server_bootstrap_checked"
    )
    store.append_event(event_type, result, "joplin")
    return result


class DebugRequestLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        start = time.perf_counter()
        logger.debug(
            "pbx.request.start method=%s path=%s client=%s",
            request.method,
            request.url.path,
            request.client.host if request.client else "-",
        )
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "pbx.request.error method=%s path=%s duration_ms=%.2f",
                request.method,
                request.url.path,
                (time.perf_counter() - start) * 1000,
            )
            raise
        logger.debug(
            "pbx.request.finish method=%s path=%s status=%s duration_ms=%.2f",
            request.method,
            request.url.path,
            response.status_code,
            (time.perf_counter() - start) * 1000,
        )
        return response


def create_token_helper_app(
    store: Store,
    *,
    pairing_code: str | None = None,
    ttl_seconds: int = 120,
    on_issued: Callable[[], None] | None = None,
) -> tuple[FastAPI, str]:
    store.init()
    code = pairing_code or generate_pairing_code()
    store.create_pairing_code(code, ttl_seconds=ttl_seconds)
    app = FastAPI(title="Agent PBX Token Helper", version=__version__)
    app.state.store = store

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        return {"ok": True, "service": "agent-pbx-token-helper"}

    @app.post("/pair", response_model=PairResponse)
    async def pair(
        request: PairRequest, background_tasks: BackgroundTasks
    ) -> PairResponse:
        response = issue_pairing_token(store, request)
        if response is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="invalid or expired pairing code",
            )
        if on_issued is not None:
            background_tasks.add_task(on_issued)
        return response

    return app, code
