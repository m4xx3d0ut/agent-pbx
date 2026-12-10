"""Scoped publication using the existing durable admission and journal owner."""

from contextlib import closing
from collections.abc import Callable
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from uuid import UUID

from .workerbee_cutover import (
    WorkerBeeCutover,
    WorkerBeeCutoverError,
    _json,
    _selection,
)
from .workerbee_edge_composition import ManagedEdgeAdapter
from .workerbee_project_route import WorkerBeeProjectRoute, project_namespace
from .workerbee_runtime_identity import (
    WorkerBeeRuntimeSelection,
    decode_runtime_selection,
    make_runtime_selection,
)

ROUTE_SCHEMA = "agent-pbx.workerbee-project-route/v1"
SWITCH_SCHEMA = "agent-pbx.workerbee-project-switch/v1"
RECOVERY_SCHEMA = "agent-pbx.workerbee-project-peer-recovery/v1"
DISPOSITION_SCHEMA = "agent-pbx.workerbee-project-operation-disposition/v1"
DISPOSITIONS = frozenset({"verified_non_dispatch", "verified_retired"})
_HEX = re.compile(r"[a-f0-9]{64}")


def _refuse(reason: str) -> WorkerBeeCutoverError:
    return WorkerBeeCutoverError("WORKERBEE_PROJECT_ROUTE_FENCED", reason)


class WorkerBeeProjectCutover(WorkerBeeCutover):
    def __init__(
        self, projects_root: Path, project_id: UUID, source_root: Path
    ) -> None:
        super().__init__(projects_root / str(project_id))
        self.project_id = project_id
        self.source_root = source_root
        self.namespace = project_namespace(project_id)

    def _initialize(self, db) -> None:
        if (self.root / "selected-runtime.json").exists():
            raise _refuse("A project cannot import a default selector implicitly.")
        super()._initialize(db)
        db.execute(
            "CREATE TABLE project_scope (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
            "project_id TEXT NOT NULL, namespace TEXT NOT NULL, source_root TEXT NOT NULL, revision INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT INTO project_scope VALUES(1, ?, ?, ?, 0)",
            (str(self.project_id), self.namespace, str(self.source_root)),
        )

    def _snapshot(self, db):
        row = db.execute(
            "SELECT control.*, project_scope.project_id, project_scope.namespace, project_scope.source_root, project_scope.revision, "
            "(SELECT COUNT(*) FROM admitted) AS admitted "
            "FROM control JOIN project_scope USING(singleton) WHERE singleton=1"
        ).fetchone()
        if row is None or (row["project_id"], row["namespace"], row["source_root"]) != (
            str(self.project_id),
            self.namespace,
            str(self.source_root),
        ):
            raise _refuse("Project route storage belongs to a different scope.")
        if (
            row["revision"] == 0
            and row["selected"] is None
            and row["publication"] is None
        ):
            return row, None
        runtime = _selection(row["selected"])
        publication = json.loads(row["publication"]) if row["publication"] else {}
        transport = publication.get("transport_identity_sha256", "")
        if (
            runtime is None
            or publication.get("generation") != runtime.generation
            or not _HEX.fullmatch(transport)
        ):
            raise _refuse("Project selection and transport publication differ.")
        return row, WorkerBeeProjectRoute(
            self.project_id,
            row["revision"],
            runtime,
            self.namespace,
            transport,
        )

    def _validate_store(self, db) -> None:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_scope'"
        ).fetchone():
            raise _refuse("The existing selector database has no project scope.")
        self._snapshot(db)

    def require_persisted_scope(self) -> None:
        """Verify the durable scope before a managed restart can stop its owner."""
        if not self.path.exists() and not self.path.is_symlink():
            return
        os.close(self._owned_file(self.path))
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            self._validate_store(db)

    def project_route(self) -> WorkerBeeProjectRoute | None:
        return self.project_readback()[1]

    def project_readback(self):
        with self._connection() as db:
            return self._snapshot(db)

    def authorize_oss_effect(self, scope, lease_id: str) -> None:
        self.authorize_project_effect(scope, lease_id, backend="oss")

    def authorize_project_effect(self, scope, lease_id: str, *, backend: str) -> None:
        """Fence one dispatch against the durable route and its pinned admission."""
        ticket = self.current_operation()
        with self._condition, self._connection() as db:
            state, route = self._snapshot(db)
            if (
                not self._serving or state["gate"] not in {"open", "draining"}
                or route is None or ticket is None or ticket.closed or ticket.uncertain
                or ticket.kind != "gateway_call" or route.runtime.backend != backend
                or (str(route.project_id), route.revision, route.runtime_project, str(self.source_root))
                != (scope.project_id, scope.route_revision, scope.project, scope.checkout)
                or (ticket.runtime, ticket.transport_identity, ticket.lease_id, ticket.binding_id)
                != (route.runtime, route.transport_identity_sha256, lease_id, scope.binding_id)
            ):
                raise _refuse("The admitted project effect no longer matches its committed route.")
            row = db.execute(
                "SELECT identity FROM admitted WHERE operation_id=? AND epoch=?",
                (ticket.operation_id, self._epoch),
            ).fetchone()
            if row is None or json.loads(row["identity"]).get("path_domain_receipt_sha256") != scope.path_domain_sha256:
                raise _refuse("The admitted project effect lost its durable checkout pin.")
            ticket.dispatch()

    def observe(self, provenance, *, reason):
        raise _refuse("Discovery cannot publish a project route.")

    def bootstrap(self, runtime, transport: str) -> None:
        if not _HEX.fullmatch(transport):
            raise _refuse("The initial project peer has no transport pin.")
        with self._gate_write() as db:
            row, prior = self._snapshot(db)
            if (
                prior is not None
                or (row["gate"], row["reason"])
                not in {
                    ("open", ""),
                    ("recovery_required", "project_initial_peer_unavailable"),
                }
                or row["transaction_id"] is not None
            ):
                raise _refuse("The project route already has a committed owner.")
            transaction_id = secrets.token_hex(12)
            record = {"api_version": ROUTE_SCHEMA, "project_id": str(self.project_id)}
            db.execute(
                "INSERT INTO switch_journal VALUES(?, 'bootstrap', 'project_initialized', ?)",
                (transaction_id, _json(record)),
            )
            self._write_selection(db, transaction_id, runtime, transport)
            db.execute("UPDATE project_scope SET revision=1 WHERE singleton=1")
            db.execute("UPDATE control SET gate='open', reason='' WHERE singleton=1")

    @staticmethod
    def _idle_peer_drift(row) -> bool:
        return (
            row["gate"] == "recovery_required"
            and row["reason"] == "project_peer_drift"
            and row["transaction_id"] is None
            and row["admitted"] == 0
        )

    def reopen_exact_peer(self, route: WorkerBeeProjectRoute) -> bool:
        """Clear only an unambiguous outage of the still-committed peer."""
        with self._gate_write() as db:
            row, current = self._snapshot(db)
            if current != route or not self._idle_peer_drift(row):
                return False
            receipt = {
                "api_version": RECOVERY_SCHEMA,
                "project_id": str(self.project_id),
                "source_revision": route.revision,
                "source": route.runtime.public_dict(),
                "source_transport_sha256": route.transport_identity_sha256,
            }
            db.execute(
                "INSERT INTO switch_journal VALUES (?, 'startup', 'exact_peer_returned', ?)",
                (secrets.token_hex(12), _json(receipt)),
            )
            db.execute("UPDATE control SET gate='open', reason='' WHERE singleton=1")
            return True

    def recovery_source(self) -> tuple[int, WorkerBeeProjectRoute]:
        with self._connection() as db:
            row, source = self._snapshot(db)
            if not self._serving or source is None or not self._idle_peer_drift(row):
                raise _refuse("Only an idle standalone project peer drift hold can be reviewed.")
            return row["epoch"], source

    def preview_recovery(
        self, transaction_id: str, controller: str, epoch: int, source: WorkerBeeProjectRoute,
        record: dict,
    ) -> None:
        with self._gate_write(notify=False) as db:
            row, current = self._snapshot(db)
            if not self._serving or current != source or row["epoch"] != epoch or not self._idle_peer_drift(row):
                raise _refuse("The project peer hold changed during preview.")
            db.execute(
                "INSERT INTO switch_journal VALUES (?, ?, 'peer_recovery_previewed', ?)",
                (transaction_id, controller, _json(record)),
            )

    def apply_recovery(
        self, transaction_id: str, controller: str, epoch: int, source: WorkerBeeProjectRoute,
        record: dict, target: WorkerBeeRuntimeSelection, transport: str,
        *, validate_publication: Callable[[], None],
    ) -> int:
        """Commit a freshly verified candidate and one route revision atomically."""
        with self._gate_write() as db:
            row, current = self._snapshot(db)
            journal = self._journal(db, transaction_id)
            if (
                not self._controller_active or not self._serving or current != source
                or row["epoch"] != epoch or not self._idle_peer_drift(row)
                or journal["controller"] != controller
                or journal["phase"] != "peer_recovery_previewed"
                or json.loads(journal["record"]) != record
                or record.get("api_version") != RECOVERY_SCHEMA
                or record.get("project_id") != str(self.project_id)
                or record.get("source_revision") != source.revision
                or record.get("source_transport_sha256") != source.transport_identity_sha256
                or record.get("target") != target.public_dict()
                or record.get("target_transport_sha256") != transport
                or source.revision >= 2**63 - 2
            ):
                raise _refuse("Project, controller, startup epoch, or reviewed peer has changed.")
            validate_publication()
            if record["kind"] == "exact_peer_returned":
                revision = source.revision
            else:
                self._write_selection(db, transaction_id, target, transport)
                db.execute("UPDATE project_scope SET revision=revision+1 WHERE singleton=1")
                revision = source.revision + 1
            db.execute(
                "UPDATE switch_journal SET phase='peer_recovery_verified' WHERE transaction_id=?",
                (transaction_id,),
            )
            db.execute("UPDATE control SET gate='open', reason='' WHERE singleton=1")
            return revision

    def _publish(
        self,
        db,
        state,
        transaction_id,
        record,
        target,
        transport_identity,
        validate_publication,
    ):
        _row, prior = self._snapshot(db)
        if prior is None or (
            record != json.loads(self._journal(db, transaction_id)["record"])
            or record.get("api_version") != SWITCH_SCHEMA
            or record.get("project_id") != str(self.project_id)
            or record.get("source_revision") != prior.revision
            or record.get("source") != prior.runtime.public_dict()
            or record.get("source_transport_sha256") != prior.transport_identity_sha256
            or record.get("target") != target.public_dict()
            or record.get("target_transport_sha256") != transport_identity
            or not _HEX.fullmatch(transport_identity)
            or prior.revision >= 2**63 - 2
        ):
            raise _refuse(
                "Project revision, selected peer or transport changed before publication."
            )
        if validate_publication is not None:
            validate_publication()
        self._write_selection(db, transaction_id, target, transport_identity)
        db.execute("UPDATE project_scope SET revision=revision+1 WHERE singleton=1")

    def _disposition_subject(self, db, operation_id: str):
        state, route = self._snapshot(db)
        if (
            not self._serving or self._active or route is None
            or state["gate"] != "recovery_required"
            or state["reason"] not in {"uncertain_operation", "orphaned_operations"}
            or state["transaction_id"] is not None or state["admitted"] != 1
            or route.revision >= 2**63 - 2
        ):
            raise _refuse("Operation disposition requires one idle, fenced project admission.")
        admitted = db.execute(
            "SELECT * FROM admitted WHERE operation_id=?", (operation_id,),
        ).fetchone()
        if admitted is None or admitted["kind"] != "gateway_call":
            raise _refuse("The reviewed gateway admission is unavailable.")
        identity = json.loads(admitted["identity"])
        if (
            identity.get("runtime") != route.runtime.public_dict()
            or identity.get("transport_identity_sha256") != route.transport_identity_sha256
            or not identity.get("lease_id") or not identity.get("binding_id")
            or not _HEX.fullmatch(str(identity.get("path_domain_receipt_sha256", "")))
        ):
            raise _refuse("The recorded operation no longer matches the exact selected peer and workspace.")
        subject = {
            "project_id": str(self.project_id),
            "route_revision": route.revision,
            "owner_epoch": state["epoch"],
            "operation_id": operation_id,
            "operation_epoch": admitted["epoch"],
            "admission_sha256": sha256(_json(dict(admitted)).encode()).hexdigest(),
        }
        return route, subject

    def disposition_subject(self, operation_id: str):
        with self._condition, self._connection() as db:
            return self._disposition_subject(db, operation_id)

    def record_disposition_preview(self, tx: str, controller: str, record: dict) -> None:
        with self._gate_write(notify=False) as db:
            _, subject = self._disposition_subject(db, record["operation_id"])
            if any(record.get(key) != value for key, value in subject.items()):
                raise _refuse("The exact operation changed during owner preview.")
            db.execute(
                "INSERT INTO switch_journal VALUES (?, ?, 'operation_disposition_previewed', ?)",
                (tx, controller, _json(record)),
            )

    def apply_disposition(
        self, tx: str, controller: str, record: dict, *, validate_publication: Callable[[], None],
    ) -> int:
        with self._gate_write() as db:
            route, subject = self._disposition_subject(db, record["operation_id"])
            journal = self._journal(db, tx)
            if (
                not self._controller_active or journal["controller"] != controller
                or journal["phase"] != "operation_disposition_previewed"
                or json.loads(journal["record"]) != record
                or any(record.get(key) != value for key, value in subject.items())
            ):
                raise _refuse("The owner or exact operation changed before disposition.")
            validate_publication()
            db.execute("DELETE FROM admitted WHERE operation_id=?", (record["operation_id"],))
            db.execute("UPDATE project_scope SET revision=revision+1 WHERE singleton=1")
            db.execute(
                "UPDATE switch_journal SET phase='operation_disposition_applied' WHERE transaction_id=?",
                (tx,),
            )
            db.execute("UPDATE control SET gate='open', reason='' WHERE singleton=1")
            return route.revision + 1


class WorkerBeeProjectSwitch:
    """Select an already held peer for one project without altering either peer."""

    def __init__(
        self,
        cutover: WorkerBeeProjectCutover,
        edge: ManagedEdgeAdapter,
        *,
        now=time.time,
    ) -> None:
        self.cutover, self.edge, self.now = cutover, edge, now

    def _verify(self, backend: str):
        if backend not in self.edge.peers:
            raise _refuse("The requested backend has no fixed managed peer.")
        peer = self.edge.peers[backend]
        generation = peer.identity.generation
        observed, qualification, evidence = self.edge.verify_selection(
            backend, generation
        )
        if evidence.identity != peer.identity or (
            qualification["transport_identity_sha256"] != peer.server_sha256
        ):
            raise _refuse(
                "The observed peer differs from its exact configured identity."
            )
        return make_runtime_selection(
            observed, generation=generation, reason="project route"
        ), peer.server_sha256

    def verify_active(self, route: WorkerBeeProjectRoute) -> None:
        runtime, pin = self._verify(route.runtime.backend)
        if (
            runtime.fingerprint != route.runtime.fingerprint
            or runtime.generation != route.runtime.generation
            or pin != route.transport_identity_sha256
        ):
            raise _refuse("The committed project peer or transport did not read back.")

    def preview_disposition(
        self, *, revision: int, operation_id: str, admission_sha256: str,
        disposition: str, evidence_sha256: str, controller: str,
    ) -> dict:
        """Pin the owner's external evidence. Review establishes the disposition."""
        route, subject = self.cutover.disposition_subject(operation_id)
        if (
            revision != route.revision or admission_sha256 != subject["admission_sha256"]
            or disposition not in DISPOSITIONS or not _HEX.fullmatch(evidence_sha256)
        ):
            raise _refuse("Operation disposition evidence does not match its reviewed scope.")
        self.verify_active(route)
        token, tx = secrets.token_urlsafe(24), secrets.token_hex(12)
        record = {
            **subject,
            "api_version": DISPOSITION_SCHEMA,
            "transaction_id": tx,
            "disposition": disposition,
            "evidence_sha256": evidence_sha256,
            "expires_at": self.now() + 120,
            "token_sha256": sha256(token.encode()).hexdigest(),
        }
        self.cutover.record_disposition_preview(tx, controller, record)
        return {**self._public(record), "preview_token": token, "phase": "operation_disposition_previewed"}

    def apply_disposition(
        self, tx: str, *, token: str, revision: int, confirm_evidence: str, controller: str,
    ) -> dict:
        with self.cutover.controller():
            record = self.cutover.journal(tx, controller=controller)
            if (
                record.pop("phase") != "operation_disposition_previewed"
                or record.get("api_version") != DISPOSITION_SCHEMA
                or record.get("route_revision") != revision
                or record.get("evidence_sha256") != confirm_evidence
                or not secrets.compare_digest(record["token_sha256"], sha256(token.encode()).hexdigest())
            ):
                raise _refuse("The operation disposition confirmation is stale or out of scope.")
            route, subject = self.cutover.disposition_subject(record["operation_id"])
            if any(record.get(key) != value for key, value in subject.items()):
                raise _refuse("The exact operation changed after owner review.")

            def validate_publication() -> None:
                if self.now() >= record["expires_at"]:
                    raise _refuse("The operation disposition preview expired.")

            validate_publication()
            self.verify_active(route)
            new_revision = self.cutover.apply_disposition(
                tx, controller, record, validate_publication=validate_publication,
            )
            return {**self._public(record), "revision": new_revision, "phase": "operation_disposition_applied"}

    def start(self, initial_backend: str) -> None:
        self.cutover.start()
        try:
            route = self.cutover.project_route()
            if route is None:
                try:
                    initial = self._verify(initial_backend)
                except WorkerBeeCutoverError:
                    self.cutover.hold("project_initial_peer_unavailable")
                else:
                    self.cutover.bootstrap(*initial)
                    route = self.cutover.project_route()
            if route is not None:
                self._recover(route)
            self.cutover.enable_serving()
        except BaseException:
            self.cutover.stop()
            raise

    def _recover(self, route: WorkerBeeProjectRoute) -> None:
        posture = self.cutover.posture()
        if posture["admitted"] or (
            posture["admission"] == "recovery_required"
            and posture["reason"] not in {"project_peer_drift", "switch_verification_or_recovery_required"}
        ):
            return
        tx = posture["transaction_id"]
        record = self.cutover.journal(tx) if tx else {}
        phase = record.pop("phase", None)
        exact_scope = record.get("api_version") == SWITCH_SCHEMA and record.get(
            "project_id"
        ) == str(route.project_id)
        before_publication = (
            exact_scope
            and phase == "draining"
            and posture["admission"] == "draining"
            and record.get("source_revision") == route.revision
            and record.get("source") == route.runtime.public_dict()
            and record.get("source_transport_sha256") == route.transport_identity_sha256
        )
        try:
            self.verify_active(route)
        except WorkerBeeCutoverError:
            # An unpublished route has no remote effect. Keep its admission
            # closed and retain its exact phase for a later startup readback.
            if not before_publication:
                self.cutover.hold(
                    "switch_verification_or_recovery_required"
                    if tx
                    else "project_peer_drift"
                )
            return
        if posture["reason"] == "project_peer_drift" and self.cutover.reopen_exact_peer(route):
            return
        if posture["admission"] == "open" or not exact_scope:
            return
        if phase == "published" and (
            record.get("target") == route.runtime.public_dict()
            and record.get("target_transport_sha256") == route.transport_identity_sha256
            and record.get("source_revision", -2) + 1 == route.revision
            and posture["reason"] in ("", "switch_verification_or_recovery_required")
        ):
            self.cutover.advance(
                tx,
                phase,
                "verified",
                record,
                reopen=True,
                expected_selection=route.runtime,
            )
        elif before_publication:
            self.cutover.advance(
                tx,
                phase,
                "interrupted_before_publication",
                record,
                reopen=True,
                expected_selection=route.runtime,
            )

    @staticmethod
    def _recovery_kind(
        source: WorkerBeeProjectRoute, target: WorkerBeeRuntimeSelection, transport: str,
    ) -> str:
        if target.generation == source.runtime.generation and target.fingerprint == source.runtime.fingerprint:
            return (
                "exact_peer_returned" if transport == source.transport_identity_sha256
                else "transport_renewed"
            )
        if target.generation == source.runtime.generation + 1:
            return "peer_replaced"
        raise _refuse("A different project peer requires the next runtime generation.")

    def preview_recovery(self, *, revision: int, controller: str) -> dict:
        epoch, source = self.cutover.recovery_source()
        if source.revision != revision:
            raise _refuse("The project route revision is stale.")
        target, transport = self._verify(source.runtime.backend)
        kind = self._recovery_kind(source, target, transport)
        token = secrets.token_urlsafe(24)
        tx = secrets.token_hex(12)
        record = {
            "api_version": RECOVERY_SCHEMA,
            "transaction_id": tx,
            "project_id": str(source.project_id),
            "runtime_project": source.runtime_project,
            "source_root": str(self.cutover.source_root),
            "source_revision": source.revision,
            "source": source.runtime.public_dict(),
            "source_transport_sha256": source.transport_identity_sha256,
            "target": target.public_dict(),
            "target_transport_sha256": transport,
            "kind": kind,
            "owner_epoch": epoch,
            "token_sha256": sha256(token.encode()).hexdigest(),
            "expires_at": self.now() + 120,
        }
        self.cutover.preview_recovery(tx, controller, epoch, source, record)
        return {**self._public(record), "preview_token": token, "phase": "peer_recovery_previewed"}

    def apply_recovery(
        self, tx: str, *, token: str, revision: int, confirm_transport: str, controller: str,
    ) -> dict:
        with self.cutover.controller():
            epoch, source = self.cutover.recovery_source()
            record = self.cutover.journal(tx, controller=controller)
            phase = record.pop("phase")
            if (
                phase != "peer_recovery_previewed"
                or record.get("api_version") != RECOVERY_SCHEMA
                or record.get("project_id") != str(source.project_id)
                or record.get("owner_epoch") != epoch
                or record.get("source_revision") != revision or source.revision != revision
                or record.get("source") != source.runtime.public_dict()
                or record.get("source_transport_sha256") != source.transport_identity_sha256
                or record.get("target_transport_sha256") != confirm_transport
                or self.now() >= record["expires_at"]
                or not secrets.compare_digest(sha256(token.encode()).hexdigest(), record["token_sha256"])
            ):
                raise _refuse("The peer recovery confirmation is stale or out of scope.")
            verified, transport = self._verify(source.runtime.backend)
            target = decode_runtime_selection(record["target"])
            if (
                verified.fingerprint != target.fingerprint or verified.generation != target.generation
                or transport != confirm_transport
                or self._recovery_kind(source, verified, transport) != record["kind"]
                or self.now() >= record["expires_at"]
            ):
                raise _refuse("The reviewed peer changed during recovery.")
            def validate_publication() -> None:
                if self.now() >= record["expires_at"]:
                    raise _refuse("The peer recovery approval expired before publication.")

            revision = self.cutover.apply_recovery(
                tx, controller, epoch, source, record, target, transport,
                validate_publication=validate_publication,
            )
            return {**self._public(record), "phase": "peer_recovery_verified", "revision": revision}

    def preview(self, backend: str, *, revision: int, controller: str) -> dict:
        with self.cutover.operation("project_route_preview"):
            route = self.cutover.project_route()
            if route is None or route.revision != revision:
                raise _refuse("The project route revision is stale.")
            self.verify_active(route)
            target, transport = self._verify(backend)
            token = secrets.token_urlsafe(24)
            tx = secrets.token_hex(12)
            record = dict(
                api_version=SWITCH_SCHEMA,
                transaction_id=tx,
                project_id=str(route.project_id),
                source_revision=route.revision,
                source=route.runtime.public_dict(),
                source_transport_sha256=route.transport_identity_sha256,
                target=target.public_dict(),
                target_transport_sha256=transport,
                token_sha256=sha256(token.encode()).hexdigest(),
                expires_at=self.now() + 120,
            )
            self.cutover.preview(tx, controller, record)
        return {**self._public(record), "preview_token": token, "phase": "previewed"}

    @staticmethod
    def _public(record: dict) -> dict:
        return {name: value for name, value in record.items() if name != "token_sha256"}

    def apply(
        self,
        tx: str,
        *,
        token: str,
        revision: int,
        confirm_backend: str,
        controller: str,
    ) -> dict:
        with self.cutover.controller():
            record = self.cutover.journal(tx, controller=controller)
            phase = record.pop("phase")
            route = self.cutover.project_route()
            if (
                phase != "previewed"
                or route is None
                or route.revision != revision
                or record.get("api_version") != SWITCH_SCHEMA
                or record.get("project_id") != str(route.project_id)
                or record["source_revision"] != route.revision
                or record["source"] != route.runtime.public_dict()
                or confirm_backend != record["target"]["backend"]
                or self.now() >= record["expires_at"]
                or not secrets.compare_digest(
                    sha256(token.encode()).hexdigest(), record["token_sha256"]
                )
            ):
                raise _refuse(
                    "The project route confirmation is stale or out of scope."
                )
            self.cutover.claim(tx, controller, phase=phase, selection=route.runtime)
            if not self.cutover.drain(tx, timeout=30):
                self.cutover.advance(
                    tx, "draining", "drain_timeout", record, reopen=True
                )
                raise _refuse("Project operations did not drain.")
            self.verify_active(route)
            target, transport = self._verify(confirm_backend)
            if (
                target.fingerprint != record["target"]["fingerprint"]
                or target.generation != record["target"]["generation"]
                or transport != record["target_transport_sha256"]
            ):
                raise _refuse("The target project peer changed after preview.")
            if (
                route.runtime.fingerprint == target.fingerprint
                and route.runtime.generation == target.generation
            ):
                self.cutover.advance(
                    tx, "draining", "verified_noop", record, reopen=True
                )
                return {
                    **self._public(record),
                    "phase": "verified_noop",
                    "revision": route.revision,
                }

            def validate_publication():
                if self.now() >= record["expires_at"]:
                    raise _refuse("The project preview expired before publication.")

            target = decode_runtime_selection(record["target"])
            self.cutover.advance(
                tx,
                "draining",
                "published",
                record,
                publish=target,
                expected_selection=route.runtime,
                transport_identity=transport,
                validate_publication=validate_publication,
            )
            published = self.cutover.project_route()
            assert published is not None
            try:
                self.verify_active(published)
            except WorkerBeeCutoverError:
                self.cutover.advance(
                    tx,
                    "published",
                    "published",
                    record,
                    hold="switch_verification_or_recovery_required",
                )
                raise
            self.cutover.advance(
                tx,
                "published",
                "verified",
                record,
                reopen=True,
                expected_selection=target,
            )
            return {
                **self._public(record),
                "phase": "verified",
                "revision": published.revision,
            }

    def read(self) -> dict:
        row, route = self.cutover.project_readback()
        return {
            "api_version": ROUTE_SCHEMA,
            "project_id": str(self.cutover.project_id),
            "revision": route.revision if route else None,
            "runtime_project": self.cutover.namespace,
            "selected": route.runtime.public_dict() if route else None,
            "transport_identity_sha256": route.transport_identity_sha256
            if route
            else None,
            "admission": {
                "admission": row["gate"],
                "reason": row["reason"],
                "admitted": row["admitted"],
            },
        }
