"""Owner-configured project membership and independently admitted WorkerBee scopes."""

from pathlib import Path
from uuid import UUID

from .workerbee import agent_cwd
from .workerbee_cutover import DB_NAME
from .workerbee_edge_composition import ManagedEdgeAdapter, ManagedEdgeConfig, ManagedEdgeWorkspaceService
from .workerbee_gateway import (
    WorkerBeeGatewayError,
    WorkerBeeGatewayService,
    create_workerbee_gateway_app,
)
from .workerbee_project_cutover import WorkerBeeProjectCutover, WorkerBeeProjectSwitch
from .workerbee_project_route import WorkerBeeProjectScope, project_namespace
from .workerbee_runtime import WorkerBeeRuntimeRegistry
from .workerbee_workspace import WorkerBeeWorkspaceError


def _denied(reason: str):
    return WorkerBeeGatewayError("WORKERBEE_PROJECT_SCOPE_MISMATCH", reason)


def _binding(workspaces, binding_id):
    try:
        return workspaces.load(binding_id)
    except WorkerBeeWorkspaceError as exc:
        raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from None


def require_configured_project_scopes(
    root: Path, declarations: tuple[WorkerBeeProjectScope, ...]
) -> None:
    """Admit exact nonoverlapping declarations and retain each durable checkout."""
    by_id: dict[UUID, WorkerBeeProjectScope] = {}
    agent_ids: set[str] = set()
    roots: list[Path] = []
    for scope in declarations:
        if (
            type(scope) is not WorkerBeeProjectScope
            or not isinstance(scope.project_id, UUID)
            or scope.project_id in by_id
            or type(scope.agent_ids) is not tuple
            or not scope.agent_ids
            or any(
                type(agent) is not str or not agent or agent in agent_ids
                for agent in scope.agent_ids
            )
            or len(set(scope.agent_ids)) != len(scope.agent_ids)
            or not isinstance(scope.source_root, Path)
            or not scope.source_root.is_absolute()
            or not scope.source_root.is_dir()
            or scope.source_root.resolve(strict=True) != scope.source_root
            or any(
                scope.source_root.is_relative_to(other)
                or other.is_relative_to(scope.source_root)
                for other in roots
            )
            or scope.initial_backend not in {"oss", "platform_debug"}
        ):
            raise ValueError("Invalid or overlapping managed WorkerBee project declaration")
        if scope.edge is not None:
            if type(scope.edge) is not ManagedEdgeConfig or scope.edge.manage_default:
                raise ValueError("A project owner must be independent of the daemon default")
            scope.edge.validated()
        by_id[scope.project_id] = scope
        agent_ids.update(scope.agent_ids)
        roots.append(scope.source_root)

    configured = {str(project_id) for project_id in by_id}
    if root.exists() and any(
        child.name not in configured and (child / DB_NAME).exists()
        for child in root.iterdir()
    ):
        raise ValueError("Persisted WorkerBee projects require their explicit owner scopes")
    for scope in declarations:
        WorkerBeeProjectCutover(root, scope.project_id, scope.source_root).require_persisted_scope()


class WorkerBeeProjectService:
    def __init__(self, root, scope, edge_config, *, store, gateway_defaults):
        self.scope = scope
        self.store = store
        self.delegated_binding = None
        self.delegated_lease = None
        self.cutover = WorkerBeeProjectCutover(
            root, scope.project_id, scope.source_root
        )
        self.registry = WorkerBeeRuntimeRegistry(
            self.cutover.root, cutover=self.cutover
        )
        self.edge = ManagedEdgeAdapter(edge_config, self.registry.selected)
        self.switch = WorkerBeeProjectSwitch(self.cutover, self.edge)
        self.workspaces = ManagedEdgeWorkspaceService(
            self.cutover.root / "workspaces", edge=self.edge
        )
        defaults = dict(gateway_defaults)
        self._validate_binding_projection = defaults.pop("binding_validated", None)
        self.gateway = WorkerBeeGatewayService(
            self.cutover.root / "gateway",
            self.registry,
            self.workspaces,
            project_id=scope.project_id,
            project_route=self.cutover.project_route,
            binding_scope=self.require_binding,
            binding_validated=self._record_binding_validation,
            **defaults,
        )
        self.transport = create_workerbee_gateway_app(self.gateway)
        self.gateway_prefix = f"/workerbee-project-mcp/{scope.project_id}"

    def _record_binding_validation(self, lease, binding) -> None:
        if self.delegated_lease and self.delegated_lease(self.scope.project_id, lease, binding):
            return
        if self._validate_binding_projection is not None:
            self._validate_binding_projection(lease, binding)

    @property
    def namespace(self) -> str:
        return self.cutover.namespace

    def require_member(self, agent_id: str) -> None:
        agent = self.store.get_agent(agent_id)
        cwd = agent_cwd(agent) if agent else None
        if (
            agent_id not in self.scope.agent_ids
            or not cwd
            or not Path(cwd).is_absolute()
            or not Path(cwd).resolve().is_relative_to(self.scope.source_root)
        ):
            raise _denied("The Agent is outside the owner-approved project checkout.")

    def require_binding(self, agent_id: str, binding_id: str) -> None:
        if not (
            self.delegated_binding is not None
            and self.delegated_binding(self.scope.project_id, agent_id, binding_id)
        ):
            self.require_member(agent_id)
        binding = _binding(self.workspaces, binding_id)
        if (
            binding.project != self.namespace
            or Path(binding.source_root) != self.scope.source_root
        ):
            raise _denied(
                "The workspace is outside the owner-approved project binding."
            )


class WorkerBeeProjectServices:
    """Immutable startup authority. Routes can change under their own durable gates."""

    def __init__(
        self,
        root,
        declarations,
        edge_config,
        *,
        store,
        default_workspaces,
        gateway_defaults,
    ):
        self.by_agent = {}
        self.by_id = {}
        self.default_workspaces = default_workspaces
        for scope in declarations:
            scoped = WorkerBeeProjectService(
                root, scope, scope.edge or edge_config, store=store, gateway_defaults=gateway_defaults
            )
            self.by_id[scope.project_id] = scoped
            for agent_id in scope.agent_ids:
                self.by_agent[agent_id] = scoped
        self.roots = tuple(scope.source_root for scope in declarations)
        self.namespaces = frozenset(project_namespace(key) for key in self.by_id)

    def for_agent(self, agent_id: str):
        service = self.by_agent.get(agent_id)
        if service is not None:
            service.require_member(agent_id)
        return service

    def require_default_source(
        self, agent_id: str, project: str, source_root: str | Path
    ) -> tuple[str, str]:
        project = project.strip()
        try:
            path = Path(source_root).expanduser().resolve()
        except (OSError, RuntimeError):
            raise _denied(
                "The default workspace checkout could not be resolved."
            ) from None
        self.require_default_namespace(project)
        if (
            agent_id in self.by_agent
            or any(
                path.is_relative_to(root) or root.is_relative_to(path)
                for root in self.roots
            )
        ):
            raise _denied(
                "An explicitly routed project cannot bind through the daemon default."
            )
        return project, str(path)

    def require_default_namespace(self, project: str) -> None:
        # Match the native WorkerBee project slug for labels other than the
        # canonical UUID namespace as well.
        slug = "".join(char.lower() if char.isalnum() else "-" for char in project.strip())
        slug = "-".join(part for part in slug.split("-") if part)
        if slug in self.namespaces:
            raise _denied("An explicitly routed namespace cannot use the daemon default.")

    def require_default_arguments(self, arguments) -> None:
        for key in ("project", "namespace"):
            value = arguments.get(key)
            if isinstance(value, str):
                self.require_default_namespace(value)
        app = arguments.get("app")
        if isinstance(app, str):
            for separator in ("/", "--"):
                namespace, marker, _ = app.partition(separator)
                if marker:
                    self.require_default_namespace(namespace)

    def require_default_binding(self, agent_id: str, binding_id: str) -> None:
        if agent_id in self.by_agent:
            raise _denied(
                "An explicitly routed Agent cannot lease through the daemon default."
            )
        binding = _binding(self.default_workspaces, binding_id)
        self.require_default_source(agent_id, binding.project, binding.source_root)
