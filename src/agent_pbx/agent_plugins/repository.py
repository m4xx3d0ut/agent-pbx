from __future__ import annotations

import json
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from ..persistence.connection import SQLiteConnectionFactory
from ..persistence.transactions import begin_immediate
from . import contracts
from .cron import Cron
from .packages import WheelReceipt

ACTIVE = ("claimed", "running")
GRACE_SECONDS = 300
ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
DIGEST = re.compile(r"[0-9a-f]{64}")


class PluginConflict(ValueError):
    """An exact revision, grant, or run ownership check failed."""


def _json(value: Any) -> str:
    return contracts.encode(value).decode()


def _event(conn: sqlite3.Connection, event: str, subject: str, now: int, **fields: Any) -> None:
    payload = {"schema": 1, **fields}
    conn.execute(
        "INSERT INTO events(type, subject_id, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (f"plugin_{event}", subject, _json(payload), now),
    )


def _row(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        raise KeyError("plugin record not found")
    return dict(row)


class PluginRepository:
    def __init__(self, db: Path, *, grace_seconds: int = GRACE_SECONDS, concurrency: int = 2) -> None:
        if not 1 <= concurrency <= 8 or not 1 <= grace_seconds <= 900:
            raise ValueError("invalid plugin admission bounds")
        self.db = SQLiteConnectionFactory(db)
        self.grace = grace_seconds
        self.concurrency = concurrency

    def stage(self, receipt: WheelReceipt, provenance: dict, *, now: int) -> str:
        source = contracts.object_fields(provenance, required={
            "kind", "origin", "source_sha256", "executor_sha256", "dependency_sha256",
        }, optional={"commit", "catalog"})
        if (
            source["kind"] not in {"wheel", "local", "git+file", "git+https"}
            or any(not isinstance(source[key], str) or not DIGEST.fullmatch(source[key])
                   for key in ("source_sha256", "executor_sha256", "dependency_sha256"))
            or (source["kind"].startswith("git+") and not re.fullmatch(r"[0-9a-f]{40,64}", source.get("commit", "")))
        ):
            raise contracts.ContractError("invalid package provenance")
        origin = contracts.text(source["origin"], 200)
        catalog = source.get("catalog")
        if catalog is not None:
            catalog = contracts.object_fields(catalog, required={"url", "commit", "tag"})
            contracts.text(catalog["url"], 200)
            contracts.text(catalog["tag"], 96)
            if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value)
                   for value in (source.get("commit"), catalog["commit"])):
                raise contracts.ContractError("invalid catalog provenance")
        package = receipt.public()
        artifact = contracts.digest({"package": package, "provenance": source})
        plugin = receipt.manifest["plugin_id"]
        with self.db.managed() as conn:
            begin_immediate(conn)
            conn.execute("INSERT OR IGNORE INTO plugin_types(id, origin) VALUES (?, ?)", (plugin, origin))
            row = _row(conn.execute("SELECT origin FROM plugin_types WHERE id = ?", (plugin,)).fetchone())
            if row["origin"] != origin and catalog is None:
                raise PluginConflict("package origin changed and requires a distinct owner review")
            inserted = conn.execute(
                """INSERT OR IGNORE INTO plugin_revisions
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (artifact, plugin, receipt.wheel_sha256, _json(package), _json(source), now),
            )
            if inserted.rowcount:
                _event(conn, "staged", plugin, now, artifact=artifact)
        return artifact

    def inspect(self, artifact: str) -> dict:
        with self.db.managed() as conn:
            return self._revision(conn, artifact)

    @staticmethod
    def _revision(conn: sqlite3.Connection, artifact: str) -> dict:
        row = _row(conn.execute("SELECT * FROM plugin_revisions WHERE digest = ?", (artifact,)).fetchone())
        row["package"] = json.loads(row.pop("package_json"))
        row["provenance"] = json.loads(row.pop("provenance_json"))
        return row

    def activate(self, plugin: str, artifact: str, *, expected: str | None,
                 reviewed_capabilities: list[str], now: int,
                 reviewed_managed_capabilities: list[str] | None = None) -> None:
        with self.db.managed() as conn:
            begin_immediate(conn)
            revision = self._revision(conn, artifact)
            current = _row(conn.execute("SELECT * FROM plugin_types WHERE id=?", (plugin,)).fetchone())
            if revision["plugin_id"] != plugin or current["active_digest"] != expected:
                raise PluginConflict("package activation identity changed")
            manifest = revision["package"]["manifest"]
            if sorted(reviewed_capabilities) != sorted(manifest["requested_capabilities"]):
                raise PluginConflict("activation requires exact reviewed capabilities")
            origin = revision["provenance"]["origin"]
            managed = manifest.get("managed_agent", {})
            if reviewed_managed_capabilities is not None:
                if sorted(reviewed_managed_capabilities) != sorted(managed.get("capabilities", [])):
                    raise PluginConflict("activation requires exact reviewed managed capabilities")
            elif origin != current["origin"]:
                raise PluginConflict("Review the catalog source switch before activation.")
            instances = conn.execute(
                "SELECT id, config_json FROM plugin_instances WHERE plugin_id=?", (plugin,)
            ).fetchall()
            for instance in instances:
                contracts.config_for(manifest, json.loads(instance["config_json"]))
            if expected == artifact:
                return
            self._rebind_seat(conn, plugin, artifact, expected, managed, reviewed_managed_capabilities)
            conn.execute("UPDATE plugin_types SET active_digest=?,origin=? WHERE id=?", (artifact, origin, plugin))
            conn.execute(
                """UPDATE plugin_instances SET paused=1, grant_digest=NULL,
                   grants_json='[]', revision=revision+1 WHERE plugin_id=?""", (plugin,)
            )
            self._cancel_queued(conn, plugin, now, "revision_changed", by_package=True)
            _event(conn, "activated", plugin, now, artifact=artifact, previous=expected)

    @staticmethod
    def _rebind_seat(conn, plugin, artifact, expected, managed, reviewed_managed_capabilities):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='plugin_managed_seats'").fetchone():
            return
        seat = conn.execute("SELECT * FROM plugin_managed_seats WHERE plugin_id=?", (plugin,)).fetchone()
        if seat is None:
            return
        if reviewed_managed_capabilities is None or seat["state"] != "off" or seat["artifact"] != expected:
            raise PluginConflict("Turn the enrolled seat Off and review the exact package switch.")
        if managed.get("namespace") != seat["namespace"] or managed.get("workspace_kind") != "owner-local":
            raise PluginConflict("The replacement package requires a separate seat migration.")
        if conn.execute("SELECT 1 FROM tmux_runtime_mappings WHERE entity_id=?", (seat["agent_id"],)).fetchone():
            raise PluginConflict("The seat still has a managed runtime.")
        if conn.execute("SELECT 1 FROM commands WHERE agent_id=? AND status IN ('queued','preparing')",
                        (seat["agent_id"],)).fetchone() or conn.execute(
            """SELECT 1 FROM operator_campaign_assignments WHERE target_agent_id=?
               AND state IN ('pending','sent','acknowledged','running','working','waiting')""", (seat["agent_id"],),
        ).fetchone():
            raise PluginConflict("Settle the seat's pending work before switching.")
        conn.execute("UPDATE plugin_managed_seats SET artifact=?,transition_id=NULL WHERE plugin_id=?",
                     (artifact, plugin))

    def configure(self, instance: str, plugin: str, project: str, config: dict, *, now: int) -> None:
        if not ID.fullmatch(instance) or not instance.startswith("plugin-"):
            raise contracts.ContractError("plugin instance ID must use the reserved plugin- prefix")
        contracts.text(project, 120)
        with self.db.managed() as conn:
            begin_immediate(conn)
            artifact = self._active(conn, plugin)
            contracts.config_for(self._revision(conn, artifact)["package"]["manifest"], config)
            previous = conn.execute("SELECT * FROM plugin_instances WHERE id=?", (instance,)).fetchone()
            if previous is not None and (previous["plugin_id"], previous["project"]) != (plugin, project):
                raise PluginConflict("instance project and package are immutable")
            conn.execute(
                """INSERT INTO plugin_instances(id,plugin_id,project,config_json,grants_json)
                   VALUES(?,?,?,?,'[]')
                   ON CONFLICT(id) DO UPDATE SET config_json=excluded.config_json,
                   paused=1, revision=plugin_instances.revision+1""",
                (instance, plugin, project, _json(config)),
            )
            self._cancel_queued(conn, instance, now, "configuration_changed")
            _event(conn, "configured", instance, now)

    def grant(self, instance: str, project: str, artifact: str, providers: list[str], *, now: int) -> None:
        with self.db.managed() as conn:
            begin_immediate(conn)
            row = self._instance(conn, instance)
            if (row["project"], self._active(conn, row["plugin_id"])) != (project, artifact):
                raise PluginConflict("grant project or revision changed")
            caps = self._revision(conn, artifact)["package"]["manifest"]["requested_capabilities"]
            if sorted(caps) != sorted(providers):
                raise PluginConflict("grant must match the reviewed required providers")
            conn.execute(
                """UPDATE plugin_instances SET grant_digest=?, grants_json=?, paused=1,
                   revision=revision+1 WHERE id=?""", (artifact, _json(sorted(providers)), instance)
            )
            self._cancel_queued(conn, instance, now, "grant_changed")
            _event(conn, "granted", instance, now, artifact=artifact)

    def set_schedule(self, instance: str, expression: str, *, now: int) -> list[int]:
        cron = Cron.parse(expression)
        preview = cron.preview(now)
        with self.db.managed() as conn:
            begin_immediate(conn)
            self._instance(conn, instance)
            conn.execute(
                """INSERT INTO plugin_schedules VALUES (?,?,1,?)
                   ON CONFLICT(instance_id) DO UPDATE SET expression=excluded.expression,
                   revision=plugin_schedules.revision+1, next_due=excluded.next_due""",
                (instance, cron.expression, preview[0]),
            )
            self._cancel_queued(conn, instance, now, "schedule_changed", by_schedule=True)
            _event(conn, "scheduled", instance, now, next_due=preview[0])
        return preview

    def set_paused(self, instance: str, pause: bool, *, now: int) -> None:
        with self.db.managed() as conn:
            begin_immediate(conn)
            row = self._instance(conn, instance)
            if bool(row["paused"]) == pause:
                return
            if not pause and row["grant_digest"] != self._active(conn, row["plugin_id"]):
                raise PluginConflict("instance requires grants for the exact active revision")
            conn.execute("UPDATE plugin_instances SET paused=?, revision=revision+1 WHERE id=?",
                         (int(pause), instance))
            if pause:
                self._cancel_queued(conn, instance, now, "paused")
            else:
                schedule = conn.execute(
                    "SELECT expression FROM plugin_schedules WHERE instance_id=?", (instance,)
                ).fetchone()
                if schedule:
                    next_due = Cron.parse(schedule["expression"]).next(now)
                    conn.execute("UPDATE plugin_schedules SET next_due=? WHERE instance_id=?",
                                 (next_due, instance))
            _event(conn, "paused" if pause else "resumed", instance, now)

    @staticmethod
    def _cancel_queued(conn: sqlite3.Connection, subject: str, now: int, reason: str, *,
                       by_package: bool = False, by_schedule: bool = False) -> None:
        selector = ("instance_id IN (SELECT id FROM plugin_instances WHERE plugin_id=?)"
                    if by_package else "instance_id=?")
        if by_schedule:
            selector += " AND trigger='schedule'"
        rows = conn.execute(
            f"""UPDATE plugin_runs SET state='skipped', reason=?, finished_at=?
                WHERE state IN ('queued','claimed') AND {selector}
                RETURNING instance_id, id""",
            (reason, now, subject),
        ).fetchall()
        for row in rows:
            _event(conn, "run", row["instance_id"], now, run_id=row["id"], state="skipped", reason=reason)

    @staticmethod
    def _instance(conn: sqlite3.Connection, instance: str) -> dict:
        return _row(conn.execute("SELECT * FROM plugin_instances WHERE id=?", (instance,)).fetchone())

    @staticmethod
    def _active(conn: sqlite3.Connection, plugin: str) -> str:
        row = conn.execute("SELECT active_digest FROM plugin_types WHERE id=?", (plugin,)).fetchone()
        if row is None or row["active_digest"] is None:
            raise PluginConflict("plugin has no active revision")
        return row["active_digest"]

    def _enqueue(self, conn: sqlite3.Connection, instance: dict, *, now: int, due: int | None = None,
                 schedule_revision: int | None = None, manual_key: str | None = None,
                 coalesced_from: int | None = None) -> str:
        identity = instance["id"]
        artifact = self._active(conn, instance["plugin_id"])
        snapshot = {
            "instance_id": identity, "project": instance["project"], "artifact": artifact,
            "config": json.loads(instance["config_json"]), "grants": json.loads(instance["grants_json"]),
        }
        deadline = (due if due is not None else now) + self.grace
        overlapping = conn.execute(
            """SELECT 1 FROM plugin_runs WHERE instance_id=?
               AND (state IN ('claimed','running') OR cleanup_required=1) LIMIT 1""", (identity,)
        ).fetchone()
        reason = None
        if instance["paused"] or instance["grant_digest"] != artifact:
            reason = "disabled"
        elif now >= deadline:
            reason = "expired"
        elif overlapping and due is not None:
            reason = "overlap_or_recovery"
        run_id = f"run-{uuid.uuid4().hex}"
        state = "skipped" if reason else "queued"
        conn.execute(
            """INSERT INTO plugin_runs
               (id,instance_id,trigger,schedule_revision,due,manual_key,queued_at,deadline,artifact,
                config_json,grants_json,snapshot_sha256,state,reason,coalesced_from,finished_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id, identity, "schedule" if due is not None else "manual", schedule_revision,
             due, manual_key, now, deadline, artifact, instance["config_json"], instance["grants_json"],
             contracts.digest(snapshot), state, reason, coalesced_from, now if reason else None),
        )
        _event(conn, "run", identity, now, run_id=run_id, state=state, reason=reason)
        return run_id

    def manual(self, instance: str, key: str, *, now: int) -> str:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", key):
            raise contracts.ContractError("invalid manual request ID")
        with self.db.managed() as conn:
            begin_immediate(conn)
            prior = conn.execute("SELECT id FROM plugin_runs WHERE instance_id=? AND manual_key=?",
                                 (instance, key)).fetchone()
            return prior["id"] if prior else self._enqueue(
                conn, self._instance(conn, instance), now=now, manual_key=key
            )

    def tick(self, now: int) -> int:
        with self.db.managed() as conn:
            begin_immediate(conn)
            due = conn.execute(
                """SELECT s.* FROM plugin_schedules s JOIN plugin_instances i ON s.instance_id=i.id
                   WHERE s.next_due<=? ORDER BY s.next_due, s.instance_id LIMIT 64""", (now,)
            ).fetchall()
            for schedule in due:
                cron = Cron.parse(schedule["expression"])
                latest = cron.previous(now)
                cursor = schedule["next_due"]
                self._enqueue(
                    conn, self._instance(conn, schedule["instance_id"]), now=now, due=latest,
                    schedule_revision=schedule["revision"],
                    coalesced_from=cursor if latest != cursor else None,
                )
                conn.execute("UPDATE plugin_schedules SET next_due=? WHERE instance_id=?",
                             (cron.next(latest), schedule["instance_id"]))
            expired = conn.execute(
                """UPDATE plugin_runs SET state='skipped',reason='expired',finished_at=?
                   WHERE state='queued' AND deadline<=? RETURNING id,instance_id""", (now, now)
            ).fetchall()
            for row in expired:
                _event(conn, "run", row["instance_id"], now, run_id=row["id"], state="skipped", reason="expired")
            conn.execute("INSERT OR REPLACE INTO plugin_scheduler_health VALUES (1,?)", (now,))
            return len(due)

    def claim(self, now: int) -> dict | None:
        with self.db.managed() as conn:
            begin_immediate(conn)
            active = conn.execute(
                """SELECT COUNT(*) FROM plugin_runs
                   WHERE state IN ('claimed','running') OR cleanup_required=1"""
            ).fetchone()[0]
            if active >= self.concurrency:
                return None
            row = conn.execute(
                """SELECT r.*, i.project FROM plugin_runs r
                   JOIN plugin_instances i ON i.id=r.instance_id
                   JOIN plugin_types p ON p.id=i.plugin_id
                   WHERE r.state='queued' AND r.deadline>? AND i.paused=0
                     AND r.artifact=p.active_digest AND r.artifact=i.grant_digest
                     AND NOT EXISTS (
                       SELECT 1 FROM plugin_runs x WHERE x.instance_id=i.id
                       AND (x.state IN ('claimed','running') OR x.cleanup_required=1)
                     )
                   ORDER BY r.queued_at, r.id LIMIT 1""", (now,)
            ).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            conn.execute("UPDATE plugin_runs SET state='claimed', claim=? WHERE id=?", (token, row["id"]))
            return {**dict(row), "claim": token, "state": "claimed"}

    def start(self, run: str, token: str, supervisor: str, now: int) -> bool:
        with self.db.managed() as conn:
            begin_immediate(conn)
            result = conn.execute(
                """UPDATE plugin_runs SET state='running',supervisor=?,started_at=?
                   WHERE id=? AND claim=? AND state='claimed' AND deadline>?""",
                (supervisor, now, run, token, now),
            )
            return result.rowcount == 1

    def finish(self, run: str, token: str, state: str, *, now: int, reason: str | None = None,
               result: dict | None = None, cleanup: str | None = None,
               accepted_leads: tuple[str, list[str]] | None = None) -> bool:
        if state not in {"success", "blocked", "failed", "timeout", "interrupted"}:
            raise ValueError("unknown plugin outcome")
        if result is not None:
            contracts.result(result)
        with self.db.managed() as conn:
            begin_immediate(conn)
            current = conn.execute(
                "SELECT * FROM plugin_runs WHERE id=? AND claim=? AND state IN ('claimed','running')",
                (run, token),
            ).fetchone()
            if current is None:
                return False
            if current["state"] == "running" and not cleanup:
                state, reason, result = "interrupted", "cleanup_unproven", None
            conn.execute(
                """UPDATE plugin_runs SET state=?,reason=?,result_json=?,finished_at=?,claim=NULL,
                   cleanup_required=?,cleanup_receipt=? WHERE id=?""",
                (state, reason, _json(result) if result is not None else None, now,
                 int(state == "interrupted" and not cleanup), cleanup, run),
            )
            if result is not None and state == "success":
                self._alerts(conn, current["instance_id"], run, result, now)
                if accepted_leads:
                    source, identifiers = accepted_leads
                    conn.executemany(
                        "INSERT OR IGNORE INTO plugin_opportunity_seen VALUES (?,?,?,?)",
                        [(current["instance_id"], source, item, run) for item in identifiers],
                    )
            _event(conn, "run", current["instance_id"], now, run_id=run, state=state, reason=reason)
            return True

    @staticmethod
    def _alerts(conn: sqlite3.Connection, instance: str, run: str, result: dict, now: int) -> None:
        for key in result.get("resolved_alert_keys", []):
            conn.execute("UPDATE plugin_alerts SET resolved_at=? WHERE instance_id=? AND key=? AND resolved_at IS NULL",
                         (now, instance, key))
        key = result.get("alert_key")
        if key and result["level"] != "ok":
            conn.execute(
                """INSERT INTO plugin_alerts(instance_id,key,run_id,severity,count,updated_at)
                   VALUES (?,?,?,?,1,?)
                   ON CONFLICT(instance_id,key) DO UPDATE SET
                     run_id=excluded.run_id,severity=excluded.severity,updated_at=excluded.updated_at,
                     count=plugin_alerts.count+1,seen_at=NULL,acknowledged_at=NULL,resolved_at=NULL""",
                (instance, key, run, result["level"], now),
            )

    def recover(self, now: int) -> None:
        with self.db.managed() as conn:
            begin_immediate(conn)
            conn.execute("UPDATE plugin_runs SET state='queued',claim=NULL WHERE state='claimed'")
            rows = conn.execute(
                """UPDATE plugin_runs SET state='interrupted',reason='daemon_restart',
                   finished_at=?,claim=NULL,cleanup_required=1 WHERE state='running'
                   RETURNING id,instance_id""", (now,)
            ).fetchall()
            for row in rows:
                _event(conn, "run", row["instance_id"], now, run_id=row["id"], state="interrupted",
                       reason="daemon_restart")

    def recovery_artifact(self, run: str, supervisor: str) -> str | None:
        with self.db.managed() as conn:
            row = conn.execute(
                """SELECT artifact FROM plugin_runs WHERE id=? AND supervisor=?
                   AND state='interrupted' AND cleanup_required=1""", (run, supervisor),
            ).fetchone()
            return row["artifact"] if row else None

    def pending_reconciliation(self) -> list[tuple[str, str]]:
        with self.db.managed() as conn:
            rows = conn.execute(
                """SELECT id,supervisor FROM plugin_runs
                   WHERE state='interrupted' AND cleanup_required=1 AND supervisor IS NOT NULL
                   ORDER BY finished_at,id LIMIT 128"""
            )
            return [(row["id"], row["supervisor"]) for row in rows]

    def reconciled(self, run: str, supervisor: str, receipt: str, now: int) -> bool:
        contracts.text(receipt, 160)
        with self.db.managed() as conn:
            begin_immediate(conn)
            row = conn.execute(
                """UPDATE plugin_runs SET cleanup_required=0,cleanup_receipt=?
                   WHERE id=? AND supervisor=? AND state='interrupted' AND cleanup_required=1
                   RETURNING instance_id""", (receipt, run, supervisor)
            ).fetchone()
            if row:
                _event(conn, "reconciled", row["instance_id"], now, run_id=run)
            return row is not None

    def instance_list(self) -> list[dict]:
        with self.db.managed() as conn:
            return [dict(row) for row in conn.execute(
                """SELECT i.id,i.plugin_id,i.project,i.paused,i.revision,p.active_digest,
                   i.grant_digest,s.expression,s.next_due,r.package_json
                   FROM plugin_instances i JOIN plugin_types p ON i.plugin_id=p.id
                   LEFT JOIN plugin_schedules s ON s.instance_id=i.id
                   LEFT JOIN plugin_revisions r ON p.active_digest=r.digest ORDER BY i.id LIMIT 500"""
            )]

    def history(self, instance: str, *, limit: int = 30) -> list[dict]:
        with self.db.managed() as conn:
            return [dict(row) for row in conn.execute(
                """SELECT id,trigger,due,queued_at,deadline,artifact,started_at,finished_at,state,
                   reason,coalesced_from,result_json,cleanup_required
                   FROM plugin_runs WHERE instance_id=? ORDER BY queued_at DESC,id DESC LIMIT ?""",
                (instance, min(100, max(1, limit))),
            )]

    def health(self) -> dict:
        with self.db.managed() as conn:
            tick = conn.execute("SELECT last_tick FROM plugin_scheduler_health").fetchone()
            next_due = conn.execute(
                """SELECT MIN(s.next_due) FROM plugin_schedules s JOIN plugin_instances i
                   ON i.id=s.instance_id WHERE i.paused=0"""
            ).fetchone()[0]
            counts = {row["state"]: row["amount"] for row in conn.execute(
                "SELECT state,COUNT(*) amount FROM plugin_runs GROUP BY state"
            )}
            return {"last_tick": tick[0] if tick else None, "next_due": next_due, "counts": counts}

    def alerts(self, *, project: str | None = None) -> list[dict]:
        with self.db.managed() as conn:
            return [dict(row) for row in conn.execute(
                """SELECT a.*,i.project FROM plugin_alerts a JOIN plugin_instances i
                    ON i.id=a.instance_id WHERE a.acknowledged_at IS NULL AND a.resolved_at IS NULL
                    AND (? IS NULL OR i.project=?)
                    ORDER BY CASE a.severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                    a.updated_at, a.instance_id,a.key LIMIT 50""", (project, project),
            )]

    def read_alert(self, instance: str, key: str, run: str, *, acknowledge: bool, now: int) -> None:
        with self.db.managed() as conn:
            begin_immediate(conn)
            record = conn.execute(
                """UPDATE plugin_alerts SET seen_at=COALESCE(seen_at,?),
                   acknowledged_at=CASE WHEN ? THEN COALESCE(acknowledged_at,?) ELSE acknowledged_at END
                   WHERE instance_id=? AND key=? AND run_id=? AND resolved_at IS NULL
                   RETURNING run_id""", (now, int(acknowledge), now, instance, key, run),
            ).fetchone()
            if record is None:
                raise PluginConflict("plugin alert occurrence changed")
            if acknowledge:
                _event(conn, "alert_acknowledged", instance, now, run_id=run)

    def package_list(self) -> list[dict]:
        with self.db.managed() as conn:
            return [
                self._revision(conn, row["digest"])
                for row in conn.execute(
                    "SELECT digest FROM plugin_revisions ORDER BY created_at DESC,digest LIMIT 100"
                )
            ]

    def installed_packages(self) -> list[dict]:
        with self.db.managed() as conn:
            return [self._revision(conn, row[0]) for row in conn.execute(
                "SELECT active_digest FROM plugin_types WHERE active_digest IS NOT NULL ORDER BY id",
            )]

    def remove_package(self, conn, plugin: str, expected: str) -> list[str]:
        if self._active(conn, plugin) != expected:
            raise PluginConflict("The installed revision changed. Review uninstall again.")
        if conn.execute(
            """SELECT 1 FROM plugin_runs r JOIN plugin_instances i ON i.id=r.instance_id
               WHERE i.plugin_id=? AND (r.finished_at IS NULL OR r.cleanup_required=1)""", (plugin,),
        ).fetchone():
            raise PluginConflict("Settle the plugin runs and cleanup before uninstall.")
        instances = "SELECT id FROM plugin_instances WHERE plugin_id=?"
        for table in ("plugin_alerts", "plugin_opportunity_seen", "plugin_runs", "plugin_schedules"):
            conn.execute(f"DELETE FROM {table} WHERE instance_id IN ({instances})", (plugin,))
        conn.execute(
            f"DELETE FROM events WHERE type LIKE 'plugin_%' AND subject_id IN ({instances})", (plugin,),
        )
        conn.execute("DELETE FROM plugin_instances WHERE plugin_id=?", (plugin,))
        wheels = [row[0] for row in conn.execute(
            "SELECT DISTINCT wheel_sha256 FROM plugin_revisions WHERE plugin_id=?", (plugin,),
        )]
        conn.execute("UPDATE plugin_types SET active_digest=NULL WHERE id=?", (plugin,))
        conn.execute("DELETE FROM plugin_revisions WHERE plugin_id=?", (plugin,))
        conn.execute("DELETE FROM plugin_types WHERE id=?", (plugin,))
        conn.execute("DELETE FROM events WHERE type LIKE 'plugin_%' AND subject_id=?", (plugin,))
        return wheels

    def run_detail(self, instance: str, run: str) -> dict:
        with self.db.managed() as conn:
            return _row(conn.execute(
                """SELECT id,trigger,due,queued_at,deadline,artifact,started_at,finished_at,state,
                   reason,coalesced_from,result_json,cleanup_required
                   FROM plugin_runs WHERE instance_id=? AND id=?""",
                (instance, run),
            ).fetchone())

    def seen_leads(self, instance: str, source: str, item_ids: list[str]) -> list[str]:
        if not item_ids:
            return []
        placeholders = ",".join("?" for _ in item_ids)
        with self.db.managed() as conn:
            return [row["item_id"] for row in conn.execute(
                f"""SELECT item_id FROM plugin_opportunity_seen WHERE instance_id=? AND source_kind=?
                    AND item_id IN ({placeholders}) ORDER BY item_id""", (instance, source, *item_ids),
            )]
