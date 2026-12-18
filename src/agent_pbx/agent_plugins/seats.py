"""Owner-enrolled plugin seats and exact managed runtime transitions."""

from __future__ import annotations

import json
import os
import time
import re
import sqlite3
import stat
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..agent_messaging import TOKEN_KIND, session_id
from ..codex_sessions import codex_session_metadata_from_file, default_codex_home, find_codex_session_file
from ..lifecycle import LifecycleService
from ..runtime_tmux import runtime_mapping_tmux_binary
from ..terminal_delivery import classify_codex_terminal_capture
from ..tmux import capture_pane
from ..persistence.transactions import begin_immediate
from ..operator_handoff_delivery import HandoffDeliveryAttempts
from ..store import Store
from .contracts import ContractError, text
from .repository import PluginConflict, PluginRepository


@dataclass(frozen=True)
class SeatEnrollment:
    plugin_id: str
    artifact: str
    workspace: str
    codex_session_id: str

    def __post_init__(self) -> None:
        text(self.plugin_id, 100)
        if not re.fullmatch(r"[a-f0-9]{64}", text(self.artifact, 64)):
            raise ContractError("expected an exact plugin artifact")
        text(self.workspace, 4096)
        if str(uuid.UUID(self.codex_session_id)) != self.codex_session_id:
            raise ContractError("expected a canonical retained Codex thread ID")


MANAGED_SEAT_PREFIX = "codex-plugin-"


class PluginSeats:
    def __init__(self, store: Store, repository: PluginRepository):
        self.store = store
        self.repository = repository
        self.lifecycle = LifecycleService(store)
        self.can_stop = None
        self.has_capture_jobs = None
        with repository.db.managed() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS plugin_managed_seats (
                    namespace TEXT PRIMARY KEY,
                    plugin_id TEXT NOT NULL UNIQUE REFERENCES plugin_types(id),
                    artifact TEXT NOT NULL REFERENCES plugin_revisions(digest),
                    agent_id TEXT NOT NULL UNIQUE,
                    workspace TEXT NOT NULL UNIQUE,
                    codex_session_id TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL CHECK(state IN ('off','starting','on','stopping')),
                    transition_id TEXT
                );
                CREATE TABLE IF NOT EXISTS plugin_purged_seats (
                    agent_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS plugin_seat_introductions (
                    namespace TEXT PRIMARY KEY REFERENCES plugin_managed_seats(namespace) ON DELETE CASCADE,
                    codex_session_id TEXT NOT NULL,
                    shown_at REAL
                );
            """)

    def _descriptor(self, db, plugin_id: str, artifact: str) -> dict:
        if self.repository._active(db, plugin_id) != artifact:
            raise PluginConflict("the reviewed plugin revision is no longer active")
        package = self.repository._revision(db, artifact)
        manifest = package["package"]["manifest"]
        descriptor = manifest.get("managed_agent")
        if package["plugin_id"] != plugin_id or descriptor is None:
            raise PluginConflict("active package does not declare a managed Agent")
        return descriptor | {"display": manifest["display"], "help": manifest.get("help")}

    @staticmethod
    def _workspace(path: str) -> Path:
        workspace = Path(path)
        try:
            if (
                not workspace.is_absolute() or workspace.resolve(strict=True) != workspace
                or not workspace.is_dir()
            ):
                raise PluginConflict("workspace must be an existing canonical directory")
            custody = workspace.stat()
        except OSError as exc:
            raise PluginConflict("owner workspace is unavailable") from exc
        if custody.st_uid != os.getuid() or custody.st_mode & 0o022:
            raise PluginConflict("workspace must be controlled by the daemon owner")
        return workspace

    @staticmethod
    def _row(db, namespace: str) -> dict:
        row = db.execute(
            """SELECT s.*, (i.namespace IS NOT NULL AND i.shown_at IS NULL) AS introduction_pending
               FROM plugin_managed_seats s LEFT JOIN plugin_seat_introductions i
                 ON s.namespace=i.namespace AND s.codex_session_id=i.codex_session_id
               WHERE s.namespace=?""", (namespace,),
        ).fetchone()
        if row is None:
            raise KeyError(namespace)
        return dict(row)

    def enroll(self, enrollment: SeatEnrollment) -> dict:
        workspace = self._workspace(enrollment.workspace)
        codex_home = default_codex_home().resolve()
        path = find_codex_session_file(enrollment.codex_session_id, codex_home=codex_home)
        if path is None or path.is_symlink() or not path.resolve().is_relative_to(codex_home / "sessions"):
            raise PluginConflict("owner-local retained Codex rollout is unavailable")
        snapshot = codex_session_metadata_from_file(path)
        if (snapshot.get("id"), snapshot.get("cwd")) != (enrollment.codex_session_id, str(workspace)):
            raise PluginConflict("retained Codex thread is outside the reviewed workspace")

        with self.repository.db.managed() as db:
            begin_immediate(db)
            descriptor = self._descriptor(db, enrollment.plugin_id, enrollment.artifact)
            if descriptor["workspace_kind"] != "owner-local":
                raise PluginConflict("this enrollment requires an owner-local plugin workspace")
            namespace = descriptor["namespace"]
            agent_id = MANAGED_SEAT_PREFIX + namespace
            key = (namespace, enrollment.plugin_id, enrollment.artifact, agent_id,
                   str(workspace), enrollment.codex_session_id)
            previous = db.execute("SELECT * FROM plugin_managed_seats WHERE namespace=?", (namespace,)).fetchone()
            if previous is None:
                if db.execute("SELECT 1 FROM agents WHERE agent_id=?", (agent_id,)).fetchone() and not db.execute(
                    "SELECT 1 FROM plugin_purged_seats WHERE agent_id=?", (agent_id,),
                ).fetchone():
                    raise PluginConflict("managed plugin Agent ID is already in use")
                try:
                    db.execute(
                        """INSERT INTO plugin_managed_seats
                           VALUES (?, ?, ?, ?, ?, ?, 'off', NULL)""", key,
                    )
                except sqlite3.IntegrityError as exc:
                    raise PluginConflict("plugin, workspace or retained thread is already enrolled") from exc
            elif tuple(previous[field] for field in (
                "namespace", "plugin_id", "artifact", "agent_id", "workspace", "codex_session_id",
            )) != key:
                raise PluginConflict("managed seat is already enrolled with a different identity")
            if previous is None:
                current = time.time()
                if descriptor["help"] is not None:
                    db.execute(
                        "INSERT INTO plugin_seat_introductions VALUES (?, ?, NULL)",
                        (namespace, enrollment.codex_session_id),
                    )
                metadata = {
                    "cwd": str(workspace), "codex_session_id": enrollment.codex_session_id,
                    "launched_by": "agent-pbx-tui", "pbx_mode": "report",
                }
                db.execute(
                    """INSERT INTO agents(agent_id,agent_type,project,name,status,pbx_active,
                                          metadata_json,created_at,last_seen_at,dismissed_at)
                       VALUES (?,'caller',?,?,'online',0,?,?,?,?)
                       ON CONFLICT(agent_id) DO UPDATE SET name=excluded.name,status='online',pbx_active=0,
                           metadata_json=excluded.metadata_json,last_seen_at=excluded.last_seen_at,
                           dismissed_at=excluded.dismissed_at""",
                    (agent_id, namespace, descriptor["display"]["name"], json.dumps(metadata),
                     current, current, current),
                )
                db.execute("DELETE FROM plugin_purged_seats WHERE agent_id=?", (agent_id,))
            row = self._row(db, namespace)
        return self._public(row, descriptor)

    def uninstall(self, plugin_id: str, expected: str) -> list[str]:
        rollout = quarantine = None
        try:
            with self.repository.db.managed() as db:
                begin_immediate(db)
                seat = db.execute("SELECT * FROM plugin_managed_seats WHERE plugin_id=?", (plugin_id,)).fetchone()
                if seat is not None:
                    agent_id = seat["agent_id"]
                    if seat["state"] != "off" or self.store.get_tmux_runtime_mapping(agent_id) is not None:
                        raise PluginConflict("Turn the plugin Off and finish its transition before uninstall.")
                    agent = self._agent(dict(seat))
                    if agent.get("queued_command_count") or agent.get("active_campaign_count"):
                        raise PluginConflict("Settle the plugin's pending work before uninstall.")
                    if self.can_stop is not None and not self.can_stop(agent_id):
                        raise PluginConflict("Retire the plugin's workspace lease before uninstall.")
                    home = default_codex_home().resolve()
                    rollout = find_codex_session_file(seat["codex_session_id"], codex_home=home)
                    if rollout is not None:
                        info = rollout.lstat()
                        snapshot = codex_session_metadata_from_file(rollout)
                        if (
                            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                            or not rollout.resolve().is_relative_to(home / "sessions")
                            or (snapshot.get("id"), snapshot.get("cwd")) != (seat["codex_session_id"], seat["workspace"])
                        ):
                            raise PluginConflict("Cannot verify the exact retained Codex rollout for purge.")
                        destination = rollout.with_name(f".apbx-purge-{uuid.uuid4().hex}")
                        os.replace(rollout, destination)
                        quarantine = destination
                    for table in ("reports", "poll_events", "joplin_logs", "joplin_sync_jobs"):
                        db.execute(f"DELETE FROM {table} WHERE agent_id=?", (agent_id,))
                    HandoffDeliveryAttempts.purge_thread_commands(db, agent_id)
                    db.execute("DELETE FROM plugin_seat_introductions WHERE namespace=?", (seat["namespace"],))
                    db.execute("DELETE FROM plugin_managed_seats WHERE plugin_id=?", (plugin_id,))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='plugin_workspace_grants'").fetchone():
                        db.execute("DELETE FROM plugin_workspace_grants WHERE agent_id=?", (agent_id,))
                    db.execute(
                        "UPDATE agents SET metadata_json='{}',pbx_active=0,starred_at=NULL,dismissed_at=? WHERE agent_id=?",
                        (time.time(), agent_id),
                    )
                    db.execute("INSERT OR IGNORE INTO plugin_purged_seats VALUES (?)", (agent_id,))
                wheels = self.repository.remove_package(db, plugin_id, expected)
        except BaseException:
            if rollout is not None and quarantine is not None:
                os.replace(quarantine, rollout)
            raise
        if quarantine is not None:
            quarantine.unlink()
        return wheels

    def state_for(self, agent_id: str) -> str | None:
        with self.repository.db.managed() as db:
            row = db.execute("SELECT state FROM plugin_managed_seats WHERE agent_id=?", (agent_id,)).fetchone()
        return row["state"] if row else None

    def credentials_admitted(self, agent_id: str) -> bool:
        return not agent_id.startswith(MANAGED_SEAT_PREFIX) or self.state_for(agent_id) in {"starting", "on"}

    def scope_artifact(self, agent_id: str, thread: str, *, starting: bool = False) -> str | None:
        with self.repository.db.managed() as db:
            row = db.execute(
                """SELECT s.artifact FROM plugin_managed_seats s JOIN plugin_types p ON s.plugin_id=p.id
                   WHERE s.agent_id=? AND s.codex_session_id=? AND s.artifact=p.active_digest
                   AND (s.state='on' OR (? AND s.state='starting'))""", (agent_id, thread, starting),
            ).fetchone()
        return row["artifact"] if row else None

    def capture_admission(self, agent_id: str, thread: str, *, starting: bool = False) -> str | None:
        with self.repository.db.managed() as db:
            row = db.execute(
                """SELECT s.transition_id FROM plugin_managed_seats s JOIN plugin_types p ON s.plugin_id=p.id
                   WHERE s.agent_id=? AND s.codex_session_id=? AND s.artifact=p.active_digest
                   AND (s.state='on' OR (? AND s.state='starting'))""",
                (agent_id, thread, starting),
            ).fetchone()
        return row["transition_id"] if row else None

    def coordinator_admitted(self, agent_id: str, thread: str) -> bool:
        return self.scope_artifact(agent_id, thread) is not None and self.has_capability(
            agent_id, thread, "campaign_handoff",
        )

    def has_capability(self, agent_id: str, thread: str, capability: str) -> bool:
        with self.repository.db.managed() as db:
            row = db.execute(
                "SELECT * FROM plugin_managed_seats WHERE agent_id=? AND state='on' AND codex_session_id=?",
                (agent_id, thread),
            ).fetchone()
            if row is None:
                return False
            try:
                descriptor = self._descriptor(db, row["plugin_id"], row["artifact"])
                return capability in descriptor["capabilities"] and self._agent(dict(row))["pbx_active"]
            except PluginConflict:
                return False

    def may_register(self, request) -> bool:
        with self.repository.db.managed() as db:
            row = db.execute(
                "SELECT * FROM plugin_managed_seats WHERE agent_id=? AND state IN ('starting','on')",
                (request.agent_id,),
            ).fetchone()
        return bool(
            row is not None and request.agent_type == "caller" and request.project == row["namespace"]
            and request.metadata.get("cwd") == row["workspace"]
            and session_id({"metadata": request.metadata}) == row["codex_session_id"]
            and request.metadata.get("launched_by") == "agent-pbx-tui"
        )

    def list(self) -> list[dict]:
        with self.repository.db.managed() as db:
            result = []
            for item in db.execute("SELECT namespace FROM plugin_managed_seats ORDER BY namespace"):
                row = self._row(db, item["namespace"])
                manifest = self.repository._revision(db, row["artifact"])["package"]["manifest"]
                result.append(self._public(row, manifest["managed_agent"] | {
                    "display": manifest["display"], "help": manifest.get("help"),
                }))
            return result

    def _agent(self, row: dict) -> dict:
        agent = self.store.get_agent(row["agent_id"])
        if (
            not agent or agent["agent_type"] != "caller" or agent["project"] != row["namespace"]
            or session_id(agent) != row["codex_session_id"]
            or agent["metadata"].get("cwd") != row["workspace"]
        ):
            raise PluginConflict("managed Caller no longer matches its enrollment")
        return agent

    @staticmethod
    def _mapping_matches(row: dict, mapping: dict, *, states: tuple[str, ...] = ("ready",)) -> bool:
        return (
            mapping.get("server_mode") == "dedicated" and mapping.get("state") in states
            and mapping.get("codex_session_id") == row["codex_session_id"]
            and mapping.get("cwd") == row["workspace"]
        )

    @staticmethod
    def _runtime_idle(mapping: dict) -> bool:
        try:
            captured = capture_pane(
                mapping["pane_id"], lines=0, socket_path=mapping["socket_path"],
                tmux_bin=runtime_mapping_tmux_binary(mapping),
            )
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False
        return classify_codex_terminal_capture(captured).ready

    def begin(self, namespace: str, enabled: bool) -> dict:
        with self.repository.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, namespace)
            descriptor = self._descriptor(db, row["plugin_id"], row["artifact"])
            self._workspace(row["workspace"])
            agent = self._agent(row)
            mapping = self.store.get_tmux_runtime_mapping(row["agent_id"])
            if row["state"] == "starting" or (enabled and row["state"] == "stopping"):
                raise PluginConflict("managed seat transition requires observed completion")
            if enabled:
                if row["state"] == "on":
                    if mapping and self._mapping_matches(row, mapping) and self.lifecycle._assess_mapping(mapping)["state"] == "ready":
                        return self._public(row, descriptor)
                    raise PluginConflict("active plugin seat requires exact runtime reconciliation")
                if mapping is not None:
                    raise PluginConflict("previous runtime mapping has not retired")
                state = "starting"
            else:
                if row["state"] == "off":
                    return self._public(row, descriptor)
                pending = row["state"] == "stopping"
                states = ("ready", "stopping") if pending else ("ready",)
                if (
                    (mapping is None and not pending)
                    or (mapping is not None and not self._mapping_matches(row, mapping, states=states))
                ):
                    raise PluginConflict("managed seat mapping changed")
                if mapping and mapping.get("writer_lease_active"):
                    raise PluginConflict(
                        "The seat has an active terminal writer. Clear or submit any draft, then "
                        "use /tmux return to view in the terminal's owning TUI and retry Off."
                    )
                if agent.get("queued_command_count") or agent.get("active_campaign_count"):
                    raise PluginConflict("Finish the seat's queued work and active campaigns before turning it Off.")
                if self.can_stop is not None and not self.can_stop(row["agent_id"]):
                    raise PluginConflict("retire the current project lease before stopping the seat")
                if self.has_capture_jobs is not None and self.has_capture_jobs(row["agent_id"]):
                    raise PluginConflict("settle or cancel the seat's capture jobs before stopping it")
                if pending:
                    return self._public(row, descriptor) | {"agent": agent, "runtime_present": mapping is not None}
                if self.lifecycle._assess_mapping(mapping)["state"] != "ready":
                    raise PluginConflict("managed seat runtime requires reconciliation")
                if not self._runtime_idle(mapping):
                    raise PluginConflict("Wait for an empty Codex prompt, then retry Off.")
                state = "stopping"
            transition = str(uuid.uuid4())
            db.execute(
                "UPDATE plugin_managed_seats SET state=?,transition_id=? WHERE namespace=?",
                (state, transition, namespace),
            )
            return self._public(row | {"state": state, "transition_id": transition}, descriptor) | {
                "agent": agent, "runtime_present": mapping is not None,
            }

    def finish(self, namespace: str, transition_id: str) -> dict:
        with self.repository.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, namespace)
            descriptor = self._descriptor(db, row["plugin_id"], row["artifact"])
            self._agent(row)
            if transition_id != row["transition_id"]:
                raise PluginConflict("managed seat transition identity changed")
            if row["state"] in {"off", "on"}:
                return self._public(row, descriptor)
            mapping = self.store.get_tmux_runtime_mapping(row["agent_id"])
            if row["state"] == "starting":
                if (
                    not mapping or not self._mapping_matches(row, mapping)
                    or self.lifecycle._assess_mapping(mapping)["state"] != "ready"
                    or not self._runtime_idle(mapping)
                ):
                    raise PluginConflict("starting seat requires live proof of its enrolled thread")
                state = "on"
                db.execute("UPDATE agents SET dismissed_at=NULL,pbx_active=1 WHERE agent_id=?", (row["agent_id"],))
            else:
                if mapping is not None:
                    raise PluginConflict("stopping seat requires managed stop finalization")
                state = "off"
                db.execute(
                    "UPDATE tokens SET revoked_at=COALESCE(revoked_at,?) WHERE kind=? AND allowed_agent_ids_json=?",
                    (time.time(), TOKEN_KIND, json.dumps([row["agent_id"]])),
                )
                db.execute(
                    "UPDATE agents SET dismissed_at=COALESCE(dismissed_at,strftime('%s','now')),pbx_active=0 WHERE agent_id=?",
                    (row["agent_id"],),
                )
            db.execute("UPDATE plugin_managed_seats SET state=? WHERE namespace=?", (state, namespace))
            return self._public(row | {"state": state}, descriptor)

    def acknowledge_introduction(self, namespace: str, thread: str, artifact: str) -> dict:
        with self.repository.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, namespace)
            descriptor = self._descriptor(db, row["plugin_id"], row["artifact"])
            if (row["state"], row["codex_session_id"], row["artifact"]) != ("on", thread, artifact):
                raise PluginConflict("the introductory guide is for a different active seat")
            self._agent(row)
            db.execute(
                """UPDATE plugin_seat_introductions SET shown_at=COALESCE(shown_at, ?)
                   WHERE namespace=? AND codex_session_id=?""", (time.time(), namespace, thread),
            )
            return self._public(self._row(db, namespace), descriptor)

    @staticmethod
    def _public(row: dict, descriptor: dict) -> dict:
        return dict(row) | {"display": descriptor["display"], "commands": descriptor["commands"],
                            "capabilities": descriptor["capabilities"], "help": descriptor.get("help"),
                            "introduction_pending": bool(row.get("introduction_pending") and row["state"] == "on"
                                                         and descriptor.get("help"))}
