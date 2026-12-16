"""Contained managed-edge proof and typed effects for the qualified switcher."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPSConnection
from ipaddress import ip_address
import json
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Callable, ContextManager, Literal, Protocol
import os
import re
import secrets
import socket
import sqlite3
import ssl
import stat
from threading import Timer
import time
from urllib.parse import urlsplit

from mcp.types import CallToolResult, Tool
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator


SCHEMA = "agent-pbx.workerbee-managed-edge/v1"
VERIFY = "workerbee_edge_v1_verify"
STAGE = "workerbee_edge_v1_workspace_stage"
RESTORE = "workerbee_edge_v1_restore"
READ = "workerbee_edge_v1_read"
OSS_EFFECT = "workerbee_edge_v1_oss_effect"
PROJECT_TOOLS = "workerbee_edge_v1_project_tools"
SESSION_START = "workerbee_v1_session_start"
EXEC = "workerbee_v1_exec"
OSS_SESSION_COMPLETION_BUDGET_MS = 2_500
OSS_SESSION_COMPLETION_OVERRIDE_MS = 60_000
# The released helper lookup and Exec command allow 10s and 45s respectively.
# Admission, result evidence and run retirement must also fit an owned window.
OSS_EXEC_COMPLETION_BUDGET_MS = 60_000
CAPABILITIES = "workerbee_v1_capabilities"
PROJECT_STATUS = "workerbee_v1_project_status"
PROOF_TTL_MS = 15_000
PROJECT_STATUS_COMPLETION_MS = 10_000
RECEIPT_LIMIT = 4096
MCP_VERSION = "2025-03-26"
MAX_RESPONSE_BYTES = 32_768
MAX_PROJECT_TOOL_BYTES = 2 * 1024 * 1024
PROJECT_TOOL_COMPLETION_MS = 300_000
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Generation = Annotated[int, Field(ge=1, lt=2**53)]


class EdgeRefusal(RuntimeError):
    """Bounded edge refusal with no credential or upstream error content."""


class EdgeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class EdgeIdentity(EdgeRecord):
    backend: Literal["oss", "platform_debug"]
    handle_sha256: Digest
    generation: Generation
    artifact_sha256: Digest
    effective_config_sha256: Digest
    route_sha256: Digest
    runtime_sha256: Digest
    posture: Literal["native", "loopback", "native_lan"]


class EdgeObservation(EdgeRecord):
    identity: EdgeIdentity
    inventory_sha256: Digest


class VerifyRequest(EdgeRecord):
    schema_version: Literal[SCHEMA]
    nonce: Digest


class EdgeProof(EdgeRecord):
    schema_version: Literal[SCHEMA]
    nonce: Digest
    channel_sha256: Digest
    peer_sha256: Digest
    issued_ms: Annotated[int, Field(ge=1)]
    expires_ms: Annotated[int, Field(ge=1)]
    observation: EdgeObservation


StagePath = Annotated[str, Field(pattern=r"^/workspace/imports/[0-9a-f]{64}$")]


class StageRequest(EdgeRecord):
    proof: EdgeProof
    binding_sha256: Digest
    source_sha256: Digest
    runtime_workspace_path: StagePath | None = None


class RestoreReview(EdgeRecord):
    former: EdgeIdentity
    source_identity: EdgeIdentity
    inventory_sha256: Digest


class RestoreRequest(EdgeRecord):
    proof: EdgeProof
    review: RestoreReview


class StageReceipt(EdgeRecord):
    binding_sha256: Digest
    source_sha256: Digest
    stage_sha256: Digest
    identity: EdgeIdentity
    runtime_workspace_path: StagePath | None = None


class EffectResult(EdgeRecord):
    observation: EdgeObservation
    stage: StageReceipt | None = None


ReadTool = Literal[CAPABILITIES, PROJECT_STATUS]
ReadOperation = Literal["catalog", CAPABILITIES, PROJECT_STATUS]
ProjectName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]


OssTool = Literal[SESSION_START, EXEC]
BoundPath = Annotated[str, Field(min_length=2, max_length=4096)]
AppName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
ProjectId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]


class OssEffectScope(EdgeRecord):
    project_id: ProjectId
    route_revision: Annotated[int, Field(ge=1, lt=2**63 - 1)]
    project: ProjectName
    binding_id: Annotated[str, Field(pattern=r"^wb-[0-9a-f]{32}$")]
    path_domain_sha256: Digest
    checkout: BoundPath
    cwd: BoundPath

    @model_validator(mode="after")
    def check_coordinates(self):
        checkout, cwd = PurePosixPath(self.checkout), PurePosixPath(self.cwd)
        if (
            self.project != "pbx-" + self.project_id.replace("-", "")
            or not checkout.is_absolute() or checkout.anchor != "/"
            or checkout.as_posix() != self.checkout or cwd.as_posix() != self.cwd
            or ".." in cwd.parts or not cwd.is_relative_to(checkout)
            or any(ord(char) < 32 or ord(char) == 127 for char in self.checkout + self.cwd)
        ):
            raise ValueError("invalid native project and checkout scope")
        return self


class OssSessionStart(EdgeRecord):
    tool: Literal[SESSION_START] = SESSION_START
    goal: Annotated[str, Field(min_length=1, max_length=512)]


class OssExec(EdgeRecord):
    tool: Literal[EXEC] = EXEC
    app: AppName
    command: Annotated[list[Annotated[str, Field(max_length=512)]], Field(min_length=1, max_length=16)]

    @model_validator(mode="after")
    def check_command(self):
        if (not self.command[0] or self.command[0].startswith("-")
                or any("\x00" in arg for arg in self.command)
                or sum(len(arg.encode("utf-8")) for arg in self.command) > 4096):
            raise ValueError("invalid in-workload command")
        return self


OssCall = Annotated[OssSessionStart | OssExec, Field(discriminator="tool")]


def validate_oss_session_start_completion_ms(value: int) -> int:
    if type(value) is not int or value not in (
        OSS_SESSION_COMPLETION_BUDGET_MS, OSS_SESSION_COMPLETION_OVERRIDE_MS,
    ):
        raise ValueError("invalid managed OSS Session Start completion budget")
    return value


def oss_completion_budget_ms(
    call: OssCall, *, oss_session_start_completion_ms: int = OSS_SESSION_COMPLETION_BUDGET_MS,
) -> int:
    if isinstance(call, OssExec):
        return OSS_EXEC_COMPLETION_BUDGET_MS
    return oss_session_start_completion_ms


@dataclass(frozen=True, slots=True)
class OssEffectWindow:
    nonce: str
    dispatch_deadline_ms: int
    completion_deadline_ms: int


class OssEffectRequest(EdgeRecord):
    proof: EdgeProof
    scope: OssEffectScope
    call: OssCall
    completion_deadline_ms: Annotated[int, Field(ge=1)]
    session_start_completion_ms: Annotated[int, Field(
        ge=OSS_SESSION_COMPLETION_OVERRIDE_MS, le=OSS_SESSION_COMPLETION_OVERRIDE_MS,
    )] | None = None

    @model_validator(mode="after")
    def check_session_start_completion(self):
        if self.session_start_completion_ms is not None and not isinstance(self.call, OssSessionStart):
            raise ValueError("completion override is only available for Session Start")
        return self

    def completion_budget_ms(self, configured_ms: int) -> int:
        if isinstance(self.call, OssSessionStart):
            declared_ms = self.session_start_completion_ms or OSS_SESSION_COMPLETION_BUDGET_MS
            if declared_ms != configured_ms:
                raise EdgeRefusal("managed OSS Session Start completion budget mismatch")
        return oss_completion_budget_ms(self.call, oss_session_start_completion_ms=configured_ms)

    def window(self) -> OssEffectWindow:
        return OssEffectWindow(
            self.proof.nonce,
            min(self.proof.expires_ms, self.completion_deadline_ms),
            self.completion_deadline_ms,
        )


class OssSessionResult(EdgeRecord):
    tool: Literal[SESSION_START] = SESSION_START
    running: bool
    retirement_sha256: Digest


class OssExecResult(EdgeRecord):
    tool: Literal[EXEC] = EXEC
    workload_sha256: Digest
    retirement_sha256: Digest
    returncode: Annotated[int, Field(ge=-255, le=255)]
    stdout: Annotated[str, Field(max_length=2048)]
    stderr: Annotated[str, Field(max_length=2048)]
    output_truncated: bool


OssToolResult = Annotated[OssSessionResult | OssExecResult, Field(discriminator="tool")]


class OssEffectResult(EdgeRecord):
    nonce: Digest
    identity: EdgeIdentity
    scope: OssEffectScope
    outcome: Literal["completed", "refused"]
    result: OssToolResult | None = None

    def check_scope(self, request: OssEffectRequest) -> None:
        if (
            (self.nonce, self.identity, self.scope)
            != (request.proof.nonce, request.proof.observation.identity, request.scope)
            or (self.outcome == "completed") != (self.result is not None)
            or (self.result is not None and self.result.tool != request.call.tool)
        ):
            raise EdgeRefusal("managed OSS effect receipt mismatch")


class OssEffectHandlers(Protocol):
    """The peer supplies handlers under the same exclusive upstream writer fence."""

    def catalog(self, scope: OssEffectScope) -> tuple[OssTool, ...]: ...

    def prepare(
        self, scope: OssEffectScope, call: OssCall, window: OssEffectWindow,
    ) -> Callable[[], OssToolResult | None]:
        """Prepare under the fence. Action returns None only for confirmed non-dispatch."""
        ...


class NativeProjectScope(OssEffectScope):
    runtime_workspace: BoundPath

    @model_validator(mode="after")
    def check_runtime_workspace(self):
        path = PurePosixPath(self.runtime_workspace)
        if path.anchor != "/" or path.as_posix() != self.runtime_workspace or ".." in path.parts:
            raise ValueError("invalid native tool runtime workspace")
        if any(ord(char) < 32 or ord(char) == 127 for char in self.runtime_workspace):
            raise ValueError("invalid native tool runtime workspace")
        return self


NATIVE_TOOL_PATTERN = r"^workerbee_v1_[a-z0-9_]{1,100}$"
NativeToolName = Annotated[str, Field(pattern=NATIVE_TOOL_PATTERN)]


class NativeProjectRequest(EdgeRecord):
    proof: EdgeProof
    scope: NativeProjectScope
    tool: NativeToolName | None = None
    arguments: dict[str, JsonValue] = Field(default_factory=dict, max_length=128)
    completion_deadline_ms: Annotated[int, Field(ge=1)] | None = None

    @model_validator(mode="after")
    def check_call(self):
        if (self.tool is not None) != (self.completion_deadline_ms is not None):
            raise ValueError("native project tool dispatch requires a deadline")
        if self.tool is None and self.arguments:
            raise ValueError("native project catalog does not take arguments")
        return self

    def window(self) -> OssEffectWindow:
        assert self.completion_deadline_ms is not None
        return OssEffectWindow(
            self.proof.nonce, min(self.proof.expires_ms, self.completion_deadline_ms), self.completion_deadline_ms,
        )

    def require_payload_size(self) -> None:
        # Leave room for JSON-RPC framing in the client's bounded wire request.
        if len(json.dumps(self.model_dump(), allow_nan=False)) > MAX_PROJECT_TOOL_BYTES - 256:
            raise EdgeRefusal("managed native tool request exceeds its size limit")


class NativeProjectCompletion(EdgeRecord):
    value: CallToolResult
    nonce: Digest
    observed_ms: Annotated[int, Field(ge=0)]
    retirement_sha256: Digest


class NativeProjectResult(EdgeRecord):
    nonce: Digest
    identity: EdgeIdentity
    scope: NativeProjectScope
    tool: NativeToolName | None
    catalog: list[Tool] | None = Field(default=None, max_length=256)
    completion: NativeProjectCompletion | None = None

    def check_scope(self, request: NativeProjectRequest) -> None:
        if (self.nonce, self.identity, self.scope, self.tool) != (
            request.proof.nonce, request.proof.observation.identity, request.scope, request.tool,
        ) or (request.tool is None and self.catalog is None) or (
            request.tool not in (None, CAPABILITIES) and self.catalog is not None
        ) or (
            request.tool is None and self.completion is not None
        ) or (
            self.completion is not None and (
                self.completion.nonce != request.proof.nonce
                or not request.proof.issued_ms <= self.completion.observed_ms < request.window().completion_deadline_ms
            )
        ):
            raise EdgeRefusal("managed native tool receipt scope mismatch")
        if self.catalog is not None:
            names = {item.name for item in self.catalog}
            if len(names) != len(self.catalog) or any(
                not re.fullmatch(NATIVE_TOOL_PATTERN, item.name) for item in self.catalog
            ):
                raise EdgeRefusal("managed native tool catalog is invalid")
        if self.completion is not None:
            payload = self.completion.value.structuredContent
            if not isinstance(payload, dict) or payload.get("api_version") != "workerbee.mcp/v1" or (
                payload.get("project") not in (None, self.scope.project)
                or type(payload.get("ok")) is not bool
            ):
                raise EdgeRefusal("managed native tool response differs from the scoped WorkerBee contract")
            data = payload.get("data")
            if isinstance(data, dict) and isinstance(data.get("project"), str) and data["project"] != self.scope.project:
                raise EdgeRefusal("managed native tool returned another project")
            if request.tool == CAPABILITIES and self.catalog is None:
                raise EdgeRefusal("managed native capabilities lack verified catalog evidence")


class NativeProjectHandlers(Protocol):
    """Backend-owner contract. Called only while the exact upstream fence is held.

    The owner resolves scope independently and catalogs tools it can safely
    serve for that scope. Prepare validates arguments, including any path or
    namespace selectors, without causing effects. A completed call carries
    positive retirement of its owned work. None means verified non-dispatch.
    """

    def catalog(self, scope: NativeProjectScope) -> list[Tool]: ...

    def prepare(
        self, scope: NativeProjectScope, tool: str, arguments: dict[str, JsonValue], window: OssEffectWindow,
    ) -> Callable[[], NativeProjectCompletion | None]: ...


class EdgeReadRequest(EdgeRecord):
    proof: EdgeProof
    operation: ReadOperation
    project: ProjectName | None = None
    oss_scope: OssEffectScope | None = None

    def status_deadline_ms(self) -> int:
        return min(self.proof.expires_ms, self.proof.issued_ms + PROJECT_STATUS_COMPLETION_MS)


class EdgeProjectStatus(EdgeRecord):
    project: ProjectName
    state: Literal["ready", "idle", "running", "stopped", "unavailable"]


class EdgeReadResult(EdgeRecord):
    tools: Annotated[list[ReadTool], Field(max_length=2)]
    status: EdgeProjectStatus | None = None
    oss_effects: Annotated[list[OssTool], Field(max_length=2)] = Field(default_factory=list)

    def check_scope(self, request: EdgeReadRequest) -> None:
        if len(self.tools) != len(set(self.tools)) or len(self.oss_effects) != len(set(self.oss_effects)):
            raise EdgeRefusal("managed edge read catalog has duplicate entries")
        if self.oss_effects and (request.oss_scope is None or request.operation != "catalog"):
            raise EdgeRefusal("managed edge received unsolicited effect capabilities")
        expects_status = request.operation == PROJECT_STATUS and PROJECT_STATUS in self.tools
        if expects_status:
            if self.status is None or self.status.project != request.project:
                raise EdgeRefusal("managed edge project readback differs from the requested scope")
        elif self.status is not None:
            raise EdgeRefusal("managed edge returned an unexpected project status")


class FencedUpstream(Protocol):
    """A held reference to one upstream. Replacement must share its fence.

    Stage operates through this exact reference. Restore may select only the
    retained immutable handle in the request. Observe measures actual state.
    """

    def observe(self) -> EdgeObservation: ...

    def read_tools(self) -> EdgeReadResult: ...

    def project_status(self, project: str) -> EdgeProjectStatus: ...

    def stage(self, request: StageRequest) -> None: ...

    def read_stage(self, request: StageRequest) -> StageReceipt: ...

    def approved_restore(self) -> RestoreReview | None: ...

    def restore(self, request: RestoreRequest) -> EdgeObservation:
        """Apply to the retained former handle and measure that exact resource."""
        ...


def now_ms() -> int:
    # Both ends are loopback-only and share the host monotonic clock. A new
    # TLS channel after process or host restart cannot use an old proof.
    return time.monotonic_ns() // 1_000_000


def tls_peer(sock: ssl.SSLSocket, *, server_side: bool) -> tuple[str, str]:
    """Use fresh TLS 1.2 tls-unique binding on the mutually authenticated socket."""
    if (
        sock.server_side != server_side or sock.context.verify_mode != ssl.CERT_REQUIRED
        or sock.version() != "TLSv1.2" or sock.session_reused
    ):
        raise EdgeRefusal("managed edge requires a fresh mutually authenticated TLS channel")
    certificate = sock.getpeercert(binary_form=True)
    channel = sock.get_channel_binding("tls-unique")
    if not certificate or not channel:
        raise EdgeRefusal("managed edge TLS identity unavailable")
    return sha256(certificate).hexdigest(), sha256(channel).hexdigest()


class ManagedEdge:
    """Issue single-use proofs and journal exact effects for a fixed peer pair.

    The upstream owner supplies the fence, including for instance replacement.
    The journal refuses further proofs and effects after an ambiguous operation.
    """

    def __init__(
        self, root: Path, *, client_sha256: str, server_sha256: str,
        upstream: Callable[[], ContextManager[FencedUpstream]],
        clock: Callable[[], int] = now_ms,
        oss_session_start_completion_ms: int = OSS_SESSION_COMPLETION_BUDGET_MS,
    ) -> None:
        self.oss_session_start_completion_ms = validate_oss_session_start_completion_ms(
            oss_session_start_completion_ms,
        )
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("managed-edge journal requires an owner-private directory")
        self.path = root / "managed-edge.sqlite3"
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                raise ValueError("invalid managed-edge journal identity")
        finally:
            os.close(fd)
        self.client_sha256 = client_sha256
        self.server_sha256 = server_sha256
        self.upstream = upstream
        self.clock = clock
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS proofs (nonce TEXT PRIMARY KEY, proof TEXT NOT NULL, "
                "expires INTEGER NOT NULL, state TEXT NOT NULL CHECK (state IN ('issued','intent','done')))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS oss_effect_intents ("
                "project_id TEXT PRIMARY KEY, nonce TEXT NOT NULL, request_sha256 TEXT NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=2)

    @staticmethod
    def _require_open(db: sqlite3.Connection) -> None:
        if db.execute("SELECT 1 FROM proofs WHERE state='intent' LIMIT 1").fetchone():
            raise EdgeRefusal("managed edge requires effect recovery")

    @staticmethod
    def _require_posture(identity: EdgeIdentity) -> None:
        if (identity.backend == "oss") != (identity.posture == "native"):
            raise EdgeRefusal("managed edge backend posture mismatch")

    def handle_tool(self, name: str, arguments: dict[str, Any], sock: ssl.SSLSocket) -> dict[str, Any]:
        peer, channel = tls_peer(sock, server_side=True)
        if peer != self.client_sha256:
            raise EdgeRefusal("managed edge client peer mismatch")
        try:
            if name == VERIFY:
                request = VerifyRequest.model_validate(arguments)
                return self._issue(request, channel).model_dump()
            if name == READ:
                request = EdgeReadRequest.model_validate(arguments)
                try:
                    result = self._read(request, channel)
                    return result.model_dump(exclude=None if result.oss_effects else {"oss_effects"})
                except EdgeRefusal:
                    raise
                except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                    raise EdgeRefusal("managed edge read failed verification") from None
            if name == OSS_EFFECT:
                request = OssEffectRequest.model_validate(arguments)
                try:
                    return self._oss_effect(request, channel).model_dump()
                except EdgeRefusal:
                    raise
                except (AttributeError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError):
                    raise EdgeRefusal("managed OSS effect failed verification") from None
            if name == PROJECT_TOOLS:
                request = NativeProjectRequest.model_validate(arguments)
                try:
                    request.require_payload_size()
                    result = self._project_tools(request, channel)
                    return result.model_dump(mode="json", by_alias=True)
                except EdgeRefusal:
                    raise
                except (AttributeError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError):
                    raise EdgeRefusal("managed native project tools failed verification") from None
            if name == STAGE:
                effect = StageRequest.model_validate(arguments)
            elif name == RESTORE:
                effect = RestoreRequest.model_validate(arguments)
            else:
                raise EdgeRefusal("unsupported managed edge tool")
            return self._effect(effect, channel).model_dump()
        except ValidationError:
            raise EdgeRefusal("invalid managed edge record") from None

    def _issue(self, request: VerifyRequest, channel: str) -> EdgeProof:
        with self.upstream() as upstream:
            observation = upstream.observe()
            self._require_posture(observation.identity)
            now = self.clock()
            proof = EdgeProof(
                schema_version=SCHEMA, nonce=request.nonce, channel_sha256=channel,
                peer_sha256=self.server_sha256, issued_ms=now, expires_ms=now + PROOF_TTL_MS,
                observation=observation,
            )
            try:
                with closing(self._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    self._require_open(db)
                    db.execute("DELETE FROM proofs WHERE expires<=?", (now,))
                    if db.execute("SELECT count(*) FROM proofs").fetchone()[0] >= RECEIPT_LIMIT:
                        raise EdgeRefusal("managed edge proof capacity exceeded")
                    db.execute(
                        "INSERT INTO proofs VALUES (?, ?, ?, 'issued')",
                        (proof.nonce, proof.model_dump_json(), proof.expires_ms),
                    )
            except sqlite3.IntegrityError as exc:
                raise EdgeRefusal("managed edge verifier nonce already used") from exc
        return proof

    def _consume(self, proof: EdgeProof, *, effect: bool) -> None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_open(db)
            if not proof.issued_ms <= self.clock() < proof.expires_ms:
                raise EdgeRefusal("managed edge proof expired")
            changed = db.execute(
                "UPDATE proofs SET state=? WHERE nonce=? AND proof=? AND state='issued'",
                ("intent" if effect else "done", proof.nonce, proof.model_dump_json()),
            ).rowcount
            if changed != 1:
                raise EdgeRefusal("managed edge proof already used or unknown")

    def _read(self, request: EdgeReadRequest, channel: str) -> EdgeReadResult:
        proof = request.proof
        if proof.channel_sha256 != channel or proof.peer_sha256 != self.server_sha256:
            raise EdgeRefusal("managed edge proof channel mismatch")
        if (request.project is not None) != (request.operation == PROJECT_STATUS) or (
            request.oss_scope is not None and (request.operation != "catalog"
                                               or proof.observation.identity.backend != "oss")
        ):
            raise EdgeRefusal("managed edge read scope mismatch")
        with self.upstream() as upstream:
            if upstream.observe() != proof.observation:
                raise EdgeRefusal("managed edge observed upstream or inventory changed")
            if request.operation == PROJECT_STATUS and self.clock() >= request.status_deadline_ms():
                raise EdgeRefusal("managed project status cutoff expired")
            self._consume(proof, effect=False)
            read_tools = getattr(upstream, "read_tools", None)
            if not callable(read_tools):
                raise EdgeRefusal("managed edge read surface unavailable")
            catalog = read_tools()
            if catalog.status is not None or len(catalog.tools) != len(set(catalog.tools)):
                raise EdgeRefusal("managed edge advertised read surface is invalid")
            status = None
            if request.project is not None and PROJECT_STATUS in catalog.tools:
                status = upstream.project_status(request.project)
            effects = []
            if request.oss_scope is not None:
                handlers = getattr(upstream, "oss_effects", None)
                if handlers is not None and not self._oss_scope_held(request.oss_scope):
                    effects = list(handlers.catalog(request.oss_scope))
            result = EdgeReadResult(tools=catalog.tools, status=status, oss_effects=effects)
            result.check_scope(request)
            if upstream.observe() != proof.observation:
                raise EdgeRefusal("managed edge observation changed during the read")
            if request.operation == PROJECT_STATUS and self.clock() >= request.status_deadline_ms():
                raise EdgeRefusal("managed project status result is late")
            return result

    def _oss_scope_held(self, scope: OssEffectScope) -> bool:
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT 1 FROM oss_effect_intents WHERE project_id=?", (scope.project_id,),
            ).fetchone() is not None

    def _claim_project_effect(
        self, proof: EdgeProof, scope: OssEffectScope, window: OssEffectWindow, request_sha: str,
    ) -> None:
        # The existing project journal also fences native calls. A new transport
        # cannot run work around an unresolved operation on the same project.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_open(db)
            if not proof.issued_ms <= self.clock() < window.dispatch_deadline_ms:
                raise EdgeRefusal("managed project effect dispatch expired")
            changed = db.execute(
                "UPDATE proofs SET state='done' WHERE nonce=? AND proof=? AND state='issued'",
                (proof.nonce, proof.model_dump_json()),
            ).rowcount
            if changed != 1:
                raise EdgeRefusal("managed edge proof already used or unknown")
            try:
                db.execute(
                    "INSERT INTO oss_effect_intents VALUES (?, ?, ?)",
                    (scope.project_id, proof.nonce, request_sha),
                )
            except sqlite3.IntegrityError:
                raise EdgeRefusal("managed project requires effect recovery") from None

    def _settle_project_effect(self, proof: EdgeProof, scope: OssEffectScope) -> None:
        with closing(self._connect()) as db, db:
            changed = db.execute(
                "DELETE FROM oss_effect_intents WHERE project_id=? AND nonce=?",
                (scope.project_id, proof.nonce),
            ).rowcount
            if changed != 1:
                raise EdgeRefusal("managed project effect intent changed")

    def _project_tools(self, request: NativeProjectRequest, channel: str) -> NativeProjectResult:
        proof, scope = request.proof, request.scope
        identity = proof.observation.identity
        if proof.channel_sha256 != channel or proof.peer_sha256 != self.server_sha256:
            raise EdgeRefusal("managed native tool proof channel mismatch")
        receipt = {"nonce": proof.nonce, "identity": identity, "scope": scope, "tool": request.tool}
        with self.upstream() as upstream:
            if upstream.observe() != proof.observation or self._oss_scope_held(scope):
                raise EdgeRefusal("managed native project scope drifted or requires recovery")
            if not proof.issued_ms <= self.clock() < proof.expires_ms:
                raise EdgeRefusal("managed native project proof expired")
            handlers: NativeProjectHandlers | None = getattr(upstream, "native_project_tools", None)
            if handlers is None:
                raise EdgeRefusal("managed native project tools are unavailable")
            catalog = handlers.catalog(scope)
            if request.tool is None:
                self._consume(proof, effect=False)
                result = NativeProjectResult(**receipt, catalog=catalog)
                result.check_scope(request)
                if upstream.observe() != proof.observation:
                    raise EdgeRefusal("managed native project observation changed during discovery")
                return result
            window = request.window()
            if window.completion_deadline_ms > self.clock() + PROJECT_TOOL_COMPLETION_MS:
                raise EdgeRefusal("managed native tool cutoff exceeds its admitted budget")
            try:
                matches = [item for item in catalog if item.name == request.tool]
                if len(matches) != 1:
                    raise EdgeRefusal("managed native tool is unavailable for this scope")
                properties = matches[0].inputSchema.get("properties", {})
                arguments = dict(request.arguments)
                for key in ("project", "namespace"):
                    if key in arguments and arguments[key] is not None and arguments[key] != scope.project:
                        raise EdgeRefusal("managed native tool targets another project")
                    if key in properties:
                        arguments[key] = scope.project
                action = handlers.prepare(scope, request.tool, arguments, window)
            except EdgeRefusal:
                self._consume(proof, effect=False)
                return NativeProjectResult(**receipt)
            self._claim_project_effect(proof, scope, window, sha256(request.model_dump_json().encode()).hexdigest())
            started_ms = self.clock()
            completion = action() if started_ms < window.dispatch_deadline_ms else None
            if completion is not None and (
                upstream.observe().identity != identity
                or not started_ms <= completion.observed_ms <= self.clock() < window.completion_deadline_ms
            ):
                raise EdgeRefusal("managed native tool result is late or the owner changed")
            result = NativeProjectResult(
                **receipt, completion=completion,
                catalog=catalog if request.tool == CAPABILITIES and completion is not None else None,
            )
            result.check_scope(request)
            self._settle_project_effect(proof, scope)
            return result

    def _oss_effect(self, request: OssEffectRequest, channel: str) -> OssEffectResult:
        proof = request.proof
        identity = proof.observation.identity
        if (identity.backend != "oss" or identity.posture != "native"
                or proof.channel_sha256 != channel or proof.peer_sha256 != self.server_sha256):
            raise EdgeRefusal("managed OSS effect requires the native proof channel")
        window = request.window()
        budget_ms = request.completion_budget_ms(self.oss_session_start_completion_ms)
        if window.completion_deadline_ms > self.clock() + budget_ms:
            raise EdgeRefusal("managed OSS effect cutoff differs from the admitted budget")
        scope = request.scope
        receipt = {"nonce": proof.nonce, "identity": identity, "scope": scope}
        with self.upstream() as upstream:
            if not proof.issued_ms <= self.clock() < window.dispatch_deadline_ms:
                raise EdgeRefusal("managed OSS effect dispatch expired")
            if upstream.observe() != proof.observation:
                raise EdgeRefusal("managed edge observed upstream or inventory changed")
            if self._oss_scope_held(scope):
                raise EdgeRefusal("managed OSS project requires effect recovery")
            handlers = getattr(upstream, "oss_effects", None)
            try:
                if handlers is None or request.call.tool not in handlers.catalog(scope):
                    raise EdgeRefusal("managed OSS effect is unavailable for this scope")
                action = handlers.prepare(scope, request.call, window)
            except EdgeRefusal:
                self._consume(proof, effect=False)
                return OssEffectResult(**receipt, outcome="refused")
            exclude = {"session_start_completion_ms"} if request.session_start_completion_ms is None else None
            request_sha = sha256(request.model_dump_json(exclude=exclude).encode()).hexdigest()
            self._claim_project_effect(proof, scope, window, request_sha)

            # If the proof expires during the commit, the journal can settle
            # a known refusal. After calling the owner, require its terminal evidence.
            outcome = action() if self.clock() < window.dispatch_deadline_ms else None
            if outcome is None:
                result = OssEffectResult(**receipt, outcome="refused")
            else:
                if upstream.observe().identity != identity or self.clock() >= window.completion_deadline_ms:
                    raise EdgeRefusal("managed OSS effect result is late or the owner changed")
                result = OssEffectResult(**receipt, outcome="completed", result=outcome)
            result.check_scope(request)
            self._settle_project_effect(proof, scope)
            return result

    def _effect(self, request: StageRequest | RestoreRequest, channel: str) -> EffectResult:
        proof = request.proof
        if proof.channel_sha256 != channel or proof.peer_sha256 != self.server_sha256:
            raise EdgeRefusal("managed edge proof channel mismatch")
        with self.upstream() as upstream:
            current = upstream.observe()
            if proof.observation != current:
                raise EdgeRefusal("managed edge observed upstream or inventory changed")
            if isinstance(request, StageRequest) and request.runtime_workspace_path not in (
                None, f"/workspace/imports/{request.binding_sha256}"
            ):
                raise EdgeRefusal("managed edge stage path differs from the exact binding")
            if isinstance(request, RestoreRequest):
                review = request.review
                self._require_posture(review.former)
                if (
                    review.former.backend == current.identity.backend
                    or review.former.generation >= current.identity.generation
                    or current.identity.generation + 1 >= 2**53
                    or review.source_identity != current.identity
                    or review.inventory_sha256 != current.inventory_sha256
                    or upstream.approved_restore() != review
                ):
                    raise EdgeRefusal("managed edge restore evidence is stale")
            self._consume(proof, effect=True)

            # Durable intent precedes the effect. Any exception leaves recovery held.
            if isinstance(request, StageRequest):
                upstream.stage(request)
                stage = upstream.read_stage(request)
                observed = upstream.observe()
                if (
                    stage.identity != current.identity or observed.identity != current.identity
                    or stage.binding_sha256 != request.binding_sha256
                    or stage.source_sha256 != request.source_sha256
                    or (request.runtime_workspace_path is not None
                        and stage.runtime_workspace_path != request.runtime_workspace_path)
                ):
                    raise EdgeRefusal("managed edge workspace receipt or readback mismatch")
            else:
                observed = upstream.restore(request)
                expected = request.review.former.model_copy(
                    update={"generation": current.identity.generation + 1}
                )
                if observed.identity != expected:
                    raise EdgeRefusal("managed edge exact restore readback mismatch")
                stage = None
            effect = EffectResult(observation=observed, stage=stage)
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if isinstance(request, RestoreRequest):
                    db.execute("DELETE FROM proofs WHERE state='issued'")
                db.execute("UPDATE proofs SET state='done' WHERE nonce=?", (proof.nonce,))
            return effect


class EdgeClient:
    """Single-connection MCP client for one explicitly pinned local edge pair."""

    def __init__(
        self, endpoint: str, *, server_sha256: str, ca: Path, cert: Path, key: Path,
        clock: Callable[[], int] = now_ms,
        oss_session_start_completion_ms: int = OSS_SESSION_COMPLETION_BUDGET_MS,
    ) -> None:
        self.oss_session_start_completion_ms = validate_oss_session_start_completion_ms(
            oss_session_start_completion_ms,
        )
        url = urlsplit(endpoint)
        if (
            url.scheme != "https" or url.username or url.password or url.query or url.fragment
            or url.path != "/mcp" or not url.port or not url.hostname
            or not ip_address(url.hostname).is_loopback
        ):
            raise ValueError("managed edge requires an explicit loopback HTTPS /mcp endpoint")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
        context.options |= ssl.OP_NO_TICKET | ssl.OP_NO_RENEGOTIATION
        context.load_verify_locations(cafile=str(ca))
        context.load_cert_chain(str(cert), str(key))
        self.connection = HTTPSConnection(url.hostname, url.port, timeout=3, context=context)
        self.connection.auto_open = 0  # Losing the bound socket cannot reconnect and replay an effect.
        self.server_sha256 = server_sha256
        self.clock = clock
        self.channel = ""
        self.request_id = 0

    def __enter__(self) -> EdgeClient:
        try:
            self.connection.connect()
            sock = self.connection.sock
            if not isinstance(sock, ssl.SSLSocket):
                raise EdgeRefusal("managed edge socket is unavailable")
            peer, self.channel = tls_peer(sock, server_side=False)
            if peer != self.server_sha256:
                raise EdgeRefusal("managed edge server peer mismatch")
            initialized = self._rpc("initialize", {
                "protocolVersion": MCP_VERSION, "capabilities": {},
                "clientInfo": {"name": "agent-pbx-managed-edge", "version": "1"},
            })
            if initialized.get("protocolVersion") != MCP_VERSION:
                raise EdgeRefusal("managed edge MCP protocol mismatch")
            self._rpc("notifications/initialized", {}, notification=True)
        except BaseException:
            self.connection.close()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self.connection.close()

    def _rpc(
        self, method: str, params: dict[str, Any], *,
        notification: bool = False, limit: int = MAX_RESPONSE_BYTES,
    ) -> dict[str, Any]:
        sock = self.connection.sock
        if not isinstance(sock, ssl.SSLSocket) or tls_peer(sock, server_side=False) != (
            self.server_sha256, self.channel,
        ):
            raise EdgeRefusal("managed edge channel lost")
        self.request_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            message["id"] = self.request_id
        encoded = json.dumps(message, allow_nan=False).encode()
        if limit == MAX_PROJECT_TOOL_BYTES and len(encoded) > limit:
            raise EdgeRefusal("managed native tool request exceeds its size limit")
        self.connection.request("POST", "/mcp", encoded, {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_VERSION,
        })
        with self.connection.getresponse() as response:
            body = response.read(limit + 1)
            if notification and response.status == 202 and not body:
                return {}
            if response.status != 200 or len(body) > limit:
                raise EdgeRefusal("managed edge invalid MCP response")
        try:
            result = json.loads(body)
        except ValueError as exc:
            raise EdgeRefusal("managed edge invalid MCP payload") from exc
        if (
            not isinstance(result, dict) or result.get("jsonrpc") != "2.0"
            or result.get("id") != self.request_id or not isinstance(result.get("result"), dict)
            or result.get("error") is not None or result["result"].get("isError")
        ):
            raise EdgeRefusal("managed edge MCP operation refused")
        return result["result"]

    def _tool(self, name: str, payload: EdgeRecord) -> dict[str, Any]:
        # Preserve the wire shape of peers using the default admission rules.
        exclude = set()
        if isinstance(payload, EdgeReadRequest) and payload.oss_scope is None:
            exclude.add("oss_scope")
        if isinstance(payload, OssEffectRequest) and payload.session_start_completion_ms is None:
            exclude.add("session_start_completion_ms")
        result = self._rpc(
            "tools/call", {"name": name, "arguments": payload.model_dump(exclude=exclude)},
            limit=MAX_PROJECT_TOOL_BYTES if name == PROJECT_TOOLS else MAX_RESPONSE_BYTES,
        )
        content = result.get("structuredContent")
        if not isinstance(content, dict):
            raise EdgeRefusal("managed edge structured receipt unavailable")
        return content

    def verify(self, expected: EdgeIdentity) -> EdgeProof:
        request = VerifyRequest(schema_version=SCHEMA, nonce=secrets.token_hex(32))
        proof = EdgeProof.model_validate(self._tool(VERIFY, request))
        if (
            proof.nonce != request.nonce or proof.observation.identity != expected
            or proof.issued_ms > self.clock() or self.clock() >= proof.expires_ms
            or proof.expires_ms - proof.issued_ms != PROOF_TTL_MS
        ):
            raise EdgeRefusal("managed edge live upstream evidence mismatch")
        self._require_proof_channel(proof)
        return proof

    def _require_proof_channel(self, proof: EdgeProof) -> None:
        if proof.channel_sha256 != self.channel or proof.peer_sha256 != self.server_sha256:
            raise EdgeRefusal("managed edge proof belongs to a different TLS channel")

    def read(self, request: EdgeReadRequest) -> EdgeReadResult:
        self._require_proof_channel(request.proof)
        if request.operation != PROJECT_STATUS:
            return self._read_result(request)

        sock = self.connection.sock
        now = self.clock()
        cutoff_ms = request.status_deadline_ms()
        if sock is None or not request.proof.issued_ms <= now < cutoff_ms:
            raise EdgeRefusal("managed project status cutoff expired")

        previous_timeout = sock.gettimeout()
        sock.settimeout((cutoff_ms - now) / 1000)

        def expire():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        deadline = Timer(max(0, (cutoff_ms - self.clock()) / 1000), expire)
        deadline.start()
        try:
            result = self._read_result(request)
            if self.clock() >= cutoff_ms:
                raise EdgeRefusal("managed project status result is late")
            return result
        finally:
            deadline.cancel()
            deadline.join()
            if self.connection.sock is sock:
                sock.settimeout(previous_timeout)

    def _read_result(self, request: EdgeReadRequest) -> EdgeReadResult:
        result = EdgeReadResult.model_validate(self._tool(READ, request))
        result.check_scope(request)
        return result

    def project_tools(self, request: NativeProjectRequest) -> NativeProjectResult:
        self._require_proof_channel(request.proof)
        if request.tool is None:
            result = NativeProjectResult.model_validate(self._tool(PROJECT_TOOLS, request))
            result.check_scope(request)
            return result
        window = request.window()
        sock = self.connection.sock
        now = self.clock()
        remaining = window.completion_deadline_ms - now
        if (
            sock is None or not request.proof.issued_ms <= now < window.dispatch_deadline_ms
            or not 0 < remaining <= PROJECT_TOOL_COMPLETION_MS
        ):
            raise EdgeRefusal("managed native tool cutoff expired")
        previous_timeout = sock.gettimeout()
        sock.settimeout(remaining / 1000)

        def expire():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        deadline = Timer(max(0, (window.completion_deadline_ms - self.clock()) / 1000), expire)
        deadline.start()
        try:
            result = NativeProjectResult.model_validate(self._tool(PROJECT_TOOLS, request))
            result.check_scope(request)
            if self.clock() >= window.completion_deadline_ms:
                raise EdgeRefusal("managed native tool result is late")
            return result
        finally:
            deadline.cancel()
            deadline.join()
            # A valid terminal response may close the proof-bound connection.
            if self.connection.sock is sock:
                sock.settimeout(previous_timeout)

    def oss_effect(self, request: OssEffectRequest) -> OssEffectResult:
        self._require_proof_channel(request.proof)
        sock = self.connection.sock
        now = self.clock()
        window = request.window()
        remaining_ms = window.completion_deadline_ms - now
        budget_ms = request.completion_budget_ms(self.oss_session_start_completion_ms)
        if (
            sock is None or not request.proof.issued_ms <= now < window.dispatch_deadline_ms
            or not 0 < remaining_ms <= budget_ms
        ):
            raise EdgeRefusal("managed OSS effect cutoff expired")
        previous_timeout = sock.gettimeout()
        # Only this same-channel effect may wait for the stock completion.
        # The owner still has to prove retirement while holding its fence.
        sock.settimeout(remaining_ms / 1000)

        def expire():
            # The stock HTTP call can make several reads. Revoke only this bound
            # connection at the absolute cutoff, even if a partial reply arrives.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        deadline = Timer(max(0, (window.completion_deadline_ms - self.clock()) / 1000), expire)
        deadline.start()
        try:
            result = OssEffectResult.model_validate(self._tool(OSS_EFFECT, request))
            result.check_scope(request)
            if self.clock() >= window.completion_deadline_ms:
                raise EdgeRefusal("managed OSS effect result is late")
            return result
        finally:
            deadline.cancel()
            deadline.join()
            if self.connection.sock is sock:
                sock.settimeout(previous_timeout)

    def stage(self, request: StageRequest) -> EffectResult:
        self._require_proof_channel(request.proof)
        result = EffectResult.model_validate(self._tool(STAGE, request))
        stage = result.stage
        if (
            stage is None or stage.identity != request.proof.observation.identity
            or stage.binding_sha256 != request.binding_sha256
            or stage.source_sha256 != request.source_sha256
            or result.observation.identity != stage.identity
            or (request.runtime_workspace_path is not None
                and stage.runtime_workspace_path != request.runtime_workspace_path)
        ):
            raise EdgeRefusal("managed edge stage receipt mismatch")
        return result

    def restore(self, request: RestoreRequest, *, former_peer: EdgeClient) -> EffectResult:
        self._require_proof_channel(request.proof)
        if former_peer.server_sha256 == self.server_sha256:
            raise EdgeRefusal("managed edge restore requires the independently pinned former peer")
        expected = request.review.former.model_copy(
            update={"generation": request.proof.observation.identity.generation + 1},
        )
        result = EffectResult.model_validate(self._tool(RESTORE, request))
        if result.stage is not None or result.observation.identity != expected:
            raise EdgeRefusal("managed edge restore receipt mismatch")
        with former_peer:
            readback = former_peer.verify(expected)
        if readback.observation != result.observation:
            raise EdgeRefusal("managed edge former peer readback mismatch")
        return result
