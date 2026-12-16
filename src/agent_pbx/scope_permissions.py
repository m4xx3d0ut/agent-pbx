"""Owner-approved access to configured host operations."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any, Callable, Mapping
from uuid import UUID, uuid4

from .agent_messaging import MessagingIdentity, session_id
from .scope_loopback import OPERATION_NAME
from .scope_host import HostOperation
from .store import Store

SCOPE_TOOLS = (
    "pbx_scope_operations",
    "pbx_scope_request",
    "pbx_scope_status",
    "pbx_scope_read",
    "pbx_scope_wait",
    "pbx_scope_execute",
)
TARGET = "local-microk8s/openstack-db-recovery/horizon"
READS = {
    "horizon_metadata": ("release", "workloads"),
    "horizon_release": ("release",),
    "horizon_workloads": ("workloads",),
}
REQUEST_SECONDS = 3600
USE_SECONDS = 300


def configured_scope_requesters() -> frozenset[str]:
    if os.getenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return frozenset()
    values = os.getenv(
        "AGENT_PBX_SCOPE_REQUESTERS",
        os.getenv("AGENT_PBX_MICROK8S_SCOPE_REQUESTERS", ""),
    )
    return frozenset(agent.strip() for agent in values.split(",") if agent.strip())


def configured_scope_review_digest() -> str:
    value = os.getenv("AGENT_PBX_SCOPE_REVIEW_SHA256", "")
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


def canonical(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


class ScopePermissions:
    def __init__(
        self,
        store: Store,
        path: Path,
        requesters: frozenset[str],
        reader: Callable[[str], dict[str, Any]],
        *,
        cluster_identity: str,
        operations: Mapping[str, dict[str, Any]] | None = None,
        host_commands: Mapping[str, HostOperation] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.path = path
        self.requesters = requesters
        self.reader = reader
        self.operations = (
            {
                name: {"target": TARGET, "cluster_identity": cluster_identity}
                for name in READS
            }
            if operations is None
            else dict(operations)
        )
        self.clock = clock
        self.host_commands = dict(host_commands or {})
        self.seat_artifact: Callable[[str, str], str | None] | None = None
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            file_status = os.fstat(descriptor)
            if (
                not stat.S_ISREG(file_status.st_mode)
                or file_status.st_uid != os.geteuid()
                or file_status.st_nlink != 1
                or stat.S_IMODE(file_status.st_mode) != 0o600
            ):
                raise ValueError(
                    "scope policy storage requires an owner-only regular file"
                )
        finally:
            os.close(descriptor)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scope_rules (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, campaign TEXT,
                    active INTEGER NOT NULL DEFAULT 1, replaces TEXT, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scope_requests (
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL, scope TEXT NOT NULL,
                    session TEXT NOT NULL, campaign TEXT, replaces TEXT, reason TEXT NOT NULL,
                    state TEXT NOT NULL, expires REAL NOT NULL, rule TEXT, result TEXT,
                    invocation TEXT
                );
                CREATE TABLE IF NOT EXISTS scope_events (
                    sequence INTEGER PRIMARY KEY, type TEXT NOT NULL, subject TEXT NOT NULL,
                    actor TEXT NOT NULL, details TEXT NOT NULL, occurred REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS scope_rules_active_exact
                    ON scope_rules(scope, coalesce(campaign, '')) WHERE active=1;
            """)
            if "invocation" not in {row["name"] for row in db.execute("PRAGMA table_info(scope_requests)")}:
                db.execute("ALTER TABLE scope_requests ADD COLUMN invocation TEXT")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def _event(self, db, event: str, subject: str, actor: str, **details: Any) -> None:
        db.execute(
            "INSERT INTO scope_events(type,subject,actor,details,occurred) VALUES (?,?,?,?,?)",
            (event, subject, actor, canonical(details), self.clock()),
        )

    def eligible(self, identity: MessagingIdentity | None) -> bool:
        return identity is not None and identity.agent_id in self.requesters

    def _scope(
        self,
        identity: MessagingIdentity,
        operation: str,
        execution_target: dict[str, str] | None = None,
    ) -> str:
        if not self.eligible(identity) or not OPERATION_NAME.fullmatch(operation):
            raise ValueError("scope operation is unavailable to this session")
        agent = self.store.get_agent(identity.agent_id)
        if (
            not agent
            or not agent["pbx_active"]
            or agent["agent_type"] != identity.agent_type
            or session_id(agent) != identity.session_id
        ):
            raise ValueError("requester session changed")
        cwd = agent["metadata"].get("work_root") or agent["metadata"].get("cwd")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise ValueError("requester requires a registered absolute workspace")
        seat_artifact = None
        if operation in self.host_commands:
            if not self.host_commands[operation].allows(identity.agent_id):
                raise ValueError("Host operation is unavailable to this requester")
            if (
                agent["metadata"].get("fork_purpose") == "review"
                or agent["metadata"].get("access_mode") in {"review", "review_readonly"}
            ):
                raise ValueError("Host execution is unavailable to a read-only review fork")
            if identity.agent_id.startswith("codex-plugin-"):
                seat_artifact = self.seat_artifact(identity.agent_id, identity.session_id) if self.seat_artifact else None
                if not seat_artifact:
                    raise ValueError("Host execution requires the current active plugin seat")
        return canonical(
            {
                "version": 1,
                "agent": identity.agent_id,
                "type": identity.agent_type,
                "project": agent["project"],
                "cwd": cwd,
                "operation": operation,
                **self.operations.get(
                    operation, {"provider": "unconfigured", "target": None}
                ),
                **({"execution_target": execution_target} if execution_target else {}),
                **({"seat_artifact": seat_artifact} if seat_artifact else {}),
            }
        )

    def operation_catalog(self, identity: MessagingIdentity) -> dict[str, Any]:
        if not self.eligible(identity):
            raise ValueError("scope operations are unavailable to this session")
        return {"operations": {
            name: operation for name, operation in self.operations.items()
            if name not in self.host_commands or self.host_commands[name].allows(identity.agent_id)
        }}

    def _campaign(self, campaign: str | None, actor: str) -> bool:
        if campaign is None:
            return False
        row = self.store.get_operator_campaign(campaign)
        if not row or row["status"] != "running":
            return False
        if row["operator_agent_id"] == actor:
            return True
        assignments = self.store.list_operator_campaign_assignments(
            campaign_id=campaign,
            target_agent_id=actor,
            limit=25,
        )
        return any(
            item["state"] in {"sent", "running", "working", "waiting"}
            for item in assignments
        )

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            **dict(row),
            "scope": json.loads(row["scope"]),
            **(
                {"result": json.loads(row["result"])}
                if "result" in row.keys() and row["result"]
                else {}
            ),
            **(
                {"invocation": json.loads(row["invocation"])}
                if "invocation" in row.keys() and row["invocation"]
                else {}
            ),
        }

    def _get(self, db, request_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM scope_requests WHERE id=?", (request_id,)
        ).fetchone()
        if row is None:
            raise ValueError("unknown scope request")
        return row

    def _new(
        self,
        db,
        *,
        request_id: str,
        scope: str,
        session: str,
        campaign: str | None,
        reason: str,
        replaces: str | None = None,
        invocation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        actor = json.loads(scope)["agent"]
        identity = [scope, session, campaign, reason, replaces]
        if invocation is not None:
            identity.append(invocation)
        digest = sha256(canonical(identity).encode()).hexdigest()
        existing = db.execute(
            "SELECT * FROM scope_requests WHERE id=?", (request_id,)
        ).fetchone()
        if existing is not None:
            if existing["digest"] != digest:
                raise ValueError("request id belongs to a different scope")
            return self._public(existing)
        rule = None
        if replaces is None:
            rule = db.execute(
                """
                SELECT * FROM scope_rules WHERE scope=? AND active=1
                AND (campaign IS NULL OR campaign=?) ORDER BY campaign IS NOT NULL,created LIMIT 1
            """,
                (scope, campaign),
            ).fetchone()
        state = "approved" if rule is not None else "pending"
        db.execute(
            """
            INSERT INTO scope_requests(id,digest,scope,session,campaign,replaces,reason,state,expires,rule,invocation)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
            (
                request_id,
                digest,
                scope,
                session,
                campaign,
                replaces,
                reason,
                state,
                self.clock() + (USE_SECONDS if rule is not None else REQUEST_SECONDS),
                rule["id"] if rule is not None else None,
                canonical(invocation) if invocation is not None else None,
            ),
        )
        self._event(
            db, "requested", request_id, actor, scope=json.loads(scope), reason=reason
        )
        if rule is not None:
            self._event(db, "rule_matched", request_id, actor, rule=rule["id"])
        return self._public(self._get(db, request_id))

    def request(
        self,
        identity: MessagingIdentity,
        operation: str,
        reason: str,
        request_id: str,
        campaign: str | None = None,
        argv: list[str] | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        request_id = str(UUID(request_id))
        reason = reason.strip()
        if not 1 <= len(reason) <= 500 or any(ord(c) < 32 for c in reason):
            raise ValueError("provide a short, plain-text reason")
        if campaign is not None and not self._campaign(campaign, identity.agent_id):
            raise ValueError("campaign is unavailable to this requester")
        invocation = None
        execution_target = None
        if operation in self.host_commands:
            if not self.eligible(identity) or not self.host_commands[operation].allows(identity.agent_id):
                raise ValueError("Host operation is unavailable to this requester")
            if argv is None or cwd is None:
                raise ValueError("A host operation requires exact argv and cwd")
            invocation = self.host_commands[operation].invocation(argv, cwd)
            execution_target = {"executable": invocation["argv"][0], "cwd": invocation["cwd"]}
        elif argv is not None or cwd is not None:
            raise ValueError("Command arguments require a configured host operation")
        scope = self._scope(identity, operation, execution_target)
        with self.transaction() as db:
            request = self._new(
                db,
                request_id=request_id,
                scope=scope,
                session=identity.session_id,
                campaign=campaign,
                reason=reason,
                invocation=invocation,
            )
        if request["state"] == "pending":
            self.store.append_event_if_changed(
                "scope_permission_requested", {"request_id": request_id}, identity.agent_id,
            )
        return request

    def _review(self, row: sqlite3.Row, identity: MessagingIdentity) -> None:
        saved = json.loads(row["scope"])
        scope = self._scope(identity, saved["operation"], saved.get("execution_target"))
        if row["scope"] != scope or row["session"] != identity.session_id:
            raise ValueError(
                "scope request belongs to a different session or workspace"
            )

    def status(self, identity: MessagingIdentity, request_id: str) -> dict[str, Any]:
        with self.transaction() as db:
            row = self._get(db, request_id)
            self._review(row, identity)
            result = self._public(row)
            if result["state"] in {"pending", "approved"} and result["expires"] <= self.clock():
                result["state"] = "expired"
            return result

    def decide(
        self, request_id: str, digest: str, mode: str, reviewer: str
    ) -> dict[str, Any]:
        if mode not in {"once", "campaign", "durable", "deny"}:
            raise ValueError("unknown scope decision")
        with self.transaction() as db:
            row = self._get(db, request_id)
            if (
                row["digest"] != digest
                or row["state"] != "pending"
                or row["expires"] <= self.clock()
            ):
                raise ValueError("scope request changed or expired")
            scope = json.loads(row["scope"])
            if mode != "deny":
                if (
                    scope["operation"] not in self.operations
                    or scope.get("provider") == "unconfigured"
                ):
                    raise ValueError(
                        "Configure and re-request this operation before approving it"
                    )
                self._review(
                    row,
                    MessagingIdentity(scope["agent"], row["session"], scope["type"]),
                )
            if mode == "campaign" and not self._campaign(
                row["campaign"], scope["agent"]
            ):
                raise ValueError("campaign is no longer active")
            if row["replaces"] and mode not in {"durable", "deny"}:
                raise ValueError("a policy revision requires durable approval")
            rule = None
            if mode in {"campaign", "durable"}:
                rule_campaign = row["campaign"] if mode == "campaign" else None
                if db.execute(
                    "SELECT 1 FROM scope_rules WHERE scope=? AND campaign IS ? AND active=1",
                    (row["scope"], rule_campaign),
                ).fetchone():
                    raise ValueError(
                        "a matching active rule already exists; request a new use"
                    )
                rule = str(uuid4())
                if row["replaces"]:
                    self._revoke(db, row["replaces"], reviewer, replacement=rule)
                db.execute(
                    "INSERT INTO scope_rules(id,scope,campaign,replaces,created) VALUES (?,?,?,?,?)",
                    (rule, row["scope"], rule_campaign, row["replaces"], self.clock()),
                )
            db.execute(
                "UPDATE scope_requests SET state=?, expires=?, rule=? WHERE id=?",
                (
                    "denied" if mode == "deny" else "approved",
                    self.clock() + USE_SECONDS,
                    rule,
                    request_id,
                ),
            )
            self._event(db, mode, request_id, reviewer, digest=digest, rule=rule)
            return self._public(self._get(db, request_id))

    def read(self, identity: MessagingIdentity, request_id: str) -> dict[str, Any]:
        return self._use(identity, request_id, execute=False)

    def execute(self, identity: MessagingIdentity, request_id: str) -> dict[str, Any]:
        return self._use(identity, request_id, execute=True)

    def _use(self, identity: MessagingIdentity, request_id: str, *, execute: bool) -> dict[str, Any]:
        with self.transaction() as db:
            row = self._get(db, request_id)
            self._review(row, identity)
            operation = json.loads(row["scope"])["operation"]
            command = self.host_commands.get(operation)
            if execute != (command is not None):
                raise ValueError("Use the matching host execution or read tool")
            invocation = json.loads(row["invocation"]) if row["invocation"] else None
            if execute and invocation is None:
                raise ValueError("An exact approved host invocation is required")
            if row["state"] in {"complete", "failed"}:
                return self._public(row)
            if row["state"] != "approved" or row["expires"] <= self.clock():
                raise ValueError("a current unused approval is required")
            if row["rule"]:
                rule = db.execute(
                    "SELECT * FROM scope_rules WHERE id=?", (row["rule"],)
                ).fetchone()
                if not rule or not rule["active"] or rule["scope"] != row["scope"]:
                    raise ValueError("standing rule was revoked")
                if rule["campaign"] and (
                    rule["campaign"] != row["campaign"]
                    or not self._campaign(rule["campaign"], identity.agent_id)
                ):
                    raise ValueError("campaign approval ended")
            if operation not in self.operations:
                raise ValueError("The approved operation is no longer configured")
            db.execute(
                "UPDATE scope_requests SET state='running' WHERE id=?", (request_id,)
            )
            self._event(
                db, "exec_started" if execute else "read_started",
                request_id, identity.agent_id, rule=row["rule"],
            )
        try:
            result = command.execute(invocation) if command else self.reader(operation)
            state = "complete"
        except (OSError, ValueError, RuntimeError) as exc:
            result = (
                {"error": "host_execution_failed", "detail": type(exc).__name__}
                if execute else {"error": "host_read_failed", "detail": str(exc)[:240]}
            )
            state = "failed"
        with self.transaction() as db:
            db.execute(
                "UPDATE scope_requests SET state=?,result=? WHERE id=?",
                (state, canonical(result), request_id),
            )
            self._event(db, state, request_id, identity.agent_id)
            return self._public(self._get(db, request_id))

    def _revoke(
        self, db, rule: str, reviewer: str, *, replacement: str | None = None
    ) -> None:
        if (
            db.execute(
                "UPDATE scope_rules SET active=0 WHERE id=? AND active=1", (rule,)
            ).rowcount
            != 1
        ):
            raise ValueError("scope rule is already inactive")
        self._event(db, "revoked", rule, reviewer, replacement=replacement)

    def revoke(self, rule: str, reviewer: str) -> None:
        with self.transaction() as db:
            self._revoke(db, rule, reviewer)

    def propose_revision(
        self, rule: str, operation: str, reviewer: str
    ) -> dict[str, Any]:
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM scope_rules WHERE id=? AND active=1 AND campaign IS NULL",
                (rule,),
            ).fetchone()
            if row is None:
                raise ValueError("an active durable rule is required")
            before = json.loads(row["scope"])
            agent = self.store.get_agent(before["agent"])
            if not agent:
                raise ValueError("requester registration is unavailable")
            identity = MessagingIdentity(
                before["agent"], session_id(agent), before["type"]
            )
            if self._scope(identity, before["operation"], before.get("execution_target")) != row["scope"]:
                raise ValueError(
                    "the current workspace differs from the original grant"
                )
            if operation not in self.operations or operation == before["operation"]:
                raise ValueError("choose a different reviewed operation")
            if operation in self.host_commands:
                raise ValueError("Host commands need a fresh request with exact arguments")
            request = self._new(
                db,
                request_id=str(uuid4()),
                scope=self._scope(identity, operation),
                session=identity.session_id,
                campaign=None,
                replaces=rule,
                reason="Owner-proposed revision",
            )
            self._event(db, "revision_proposed", request["id"], reviewer, replaces=rule)
            return request

    def _rule_status(self, row: sqlite3.Row) -> str:
        if not row["active"]:
            return "revoked"
        scope = json.loads(row["scope"])
        agent = self.store.get_agent(scope["agent"])
        if not agent:
            return "requester unavailable"
        identity = MessagingIdentity(scope["agent"], session_id(agent), scope["type"])
        try:
            current = self._scope(identity, scope["operation"], scope.get("execution_target"))
        except ValueError:
            return "requester unavailable"
        if row["scope"] != current:
            return "scope changed"
        if row["campaign"] and not self._campaign(row["campaign"], identity.agent_id):
            return "campaign ended"
        return "active"

    def pending_count(self) -> int:
        with self.transaction() as db:
            return db.execute(
                "SELECT count(*) FROM scope_requests WHERE state='pending' AND expires>?",
                (self.clock(),),
            ).fetchone()[0]

    def review(self) -> dict[str, Any]:
        with self.transaction() as db:
            return {
                "requests": [
                    self._public(r)
                    for r in db.execute(
                        "SELECT * FROM scope_requests WHERE state='pending' AND expires>? ORDER BY expires LIMIT 100",
                        (self.clock(),),
                    )
                ],
                "rules": [
                    {**self._public(r), "state": self._rule_status(r)}
                    for r in db.execute(
                        "SELECT * FROM scope_rules ORDER BY active DESC,created DESC LIMIT 100",
                    )
                ],
                "events": [
                    {**dict(r), "details": json.loads(r["details"])}
                    for r in db.execute(
                        "SELECT * FROM scope_events ORDER BY sequence DESC LIMIT 100",
                    )
                ],
                "operations": sorted(self.operations),
            }
