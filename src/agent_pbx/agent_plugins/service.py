from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import stat
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from . import contracts
from .continuations import Continuations
from .inputs import LocalInputs
from .packages import WheelReceipt, inspect_wheel, read_wheel
from .repository import PluginConflict, PluginRepository
from .runner import IsolatedRunner
from .sources import QualifiedSourceSupervisor, build_reviewed_source, git_snapshot, local_snapshot

MAX_RUN_SECONDS = 30
POLL_SECONDS = 5
INPUT_MAX_AGE_SECONDS = 300
InputProvider = Callable[[str], dict]


class _UnavailableInput(ValueError):
    pass


async def _settle_owned_task(task: asyncio.Task[None]) -> None:
    cancellation: asyncio.CancelledError | None = None
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                # Another cancellation can arrive while we still own the lock.
                cancellation = exc
        task.result()
    finally:
        if cancellation is not None:
            raise cancellation


class PluginService:
    def __init__(
        self, database: Path, *, enabled: bool, runner: IsolatedRunner | None = None,
        providers: dict[str, InputProvider] | None = None, clock: Callable[[], float] = time.time,
        source_root: Path | None = None, source_supervisor: QualifiedSourceSupervisor | None = None,
    ) -> None:
        self.repository = PluginRepository(database)
        self.root = database.parent / f"{database.name}.agent-plugins"
        self.lock_path = self.root / "controller.lock"
        self.enabled = enabled
        self.runner = runner
        self.source_root = source_root
        self.source_supervisor = source_supervisor
        local_inputs = LocalInputs(self.root / "inputs")
        self.providers = {
            "pbx.project.workerbee_catalog_summary": local_inputs.catalog,
            "pbx.project.opportunity_inbox": local_inputs.opportunity,
            **(providers or {}),
        }
        self.clock = clock
        self._wake = asyncio.Event()
        self._controller = False
        self.continuations = None
        if enabled:
            self._private_root()
            self.continuations = Continuations(self.root / "continuations.sqlite")

    def _private_root(self) -> None:
        self.root.mkdir(mode=0o700, exist_ok=True)
        attrs = self.root.lstat()
        if not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
            raise PluginConflict("plugin artifact root must be a private owner directory")

    def stage_wheel(self, path: Path, provenance: dict) -> str:
        if not self.enabled:
            raise PluginConflict("plugin management is disabled")
        raw = read_wheel(path)
        receipt = inspect_wheel(raw, path.name)
        self._private_root()
        target = self.root / f"{receipt.wheel_sha256}.whl"
        if not target.exists():
            scratch = self.root / f".stage-{uuid.uuid4().hex}"
            try:
                with scratch.open("xb") as output:
                    os.fchmod(output.fileno(), 0o400)
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    os.link(scratch, target, follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                scratch.unlink(missing_ok=True)
        if hashlib.sha256(read_wheel(target)).hexdigest() != receipt.wheel_sha256:
            raise PluginConflict("staged artifact digest mismatch")
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return self.repository.stage(receipt, provenance, now=int(self.clock()))

    def stage_source(
        self, source: str, *, origin: str, reviewed_source_sha256: str,
        executor_sha256: str, dependency_sha256: str,
    ) -> str:
        supervisor = self.source_supervisor
        now = int(self.clock())
        if not self.enabled or self.source_root is None or supervisor is None:
            raise PluginConflict("qualified source staging is unavailable")
        qualification = supervisor.qualification()
        if qualification is None or not qualification.admits(executor_sha256, now):
            raise PluginConflict("qualified source staging is unavailable")
        base = self.source_root.resolve(strict=True)
        if source.startswith("git+"):
            snapshot = git_snapshot(
                source, base, origin, supervisor, executor_sha256=executor_sha256, now=now,
            )
        else:
            path = Path(source)
            snapshot = local_snapshot(path if path.is_absolute() else base / path, base, origin)
        if snapshot.sha256 != reviewed_source_sha256:
            raise PluginConflict("source no longer matches reviewed bytes")
        filename, wheel, provenance = build_reviewed_source(
            snapshot, supervisor=supervisor, executor_sha256=executor_sha256,
            dependency_sha256=dependency_sha256, now=int(self.clock()),
        )
        self._private_root()
        with TemporaryDirectory(prefix="verified-build-", dir=self.root) as directory:
            path = Path(directory) / filename
            path.write_bytes(wheel)
            return self.stage_wheel(path, provenance)

    def posture(self) -> dict:
        qualification = self._qualification()
        ready = qualification is not None and qualification.admits(
            qualification.executor_sha256, int(self.clock())
        )
        return {
            "enabled": self.enabled, "controller": self._controller,
            "runner": "qualified" if ready else "unavailable",
            "source_staging_configured": self.source_root is not None and self.source_supervisor is not None,
            **self.repository.health(),
        }

    def _qualification(self):
        try:
            return self.runner.qualification() if self.runner is not None else None
        except Exception:
            return None

    def wake(self) -> None:
        self._wake.set()

    @asynccontextmanager
    async def lifespan(self, *, daemon_owner: bool):
        if not self.enabled or not daemon_owner:
            yield
            return
        self._private_root()
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        worker = None
        stopping = asyncio.Event()
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise PluginConflict("unsafe scheduler owner lock")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PluginConflict("plugin scheduler already has a daemon owner") from exc
            recovery = asyncio.create_task(asyncio.to_thread(self._recover))
            await _settle_owned_task(recovery)
            self._controller = True
            worker = asyncio.create_task(self._loop(stopping), name="agent-pbx-plugin-scheduler")
            yield
        finally:
            try:
                if worker is not None:
                    stopping.set()
                    self._wake.set()
                    # The qualified supervisor owns the execution and reap
                    # deadline. Keep the lock until the current tick settles.
                    await _settle_owned_task(worker)
            finally:
                self._controller = False
                os.close(descriptor)

    def _recover(self) -> None:
        now = int(self.clock())
        self.repository.recover(now)
        if self.continuations is not None:
            self.continuations.recover(now=now)
        if self.runner is not None:
            for run, supervisor in self.repository.pending_reconciliation():
                self._reconcile_owned(run, supervisor)

    async def _loop(self, stopping: asyncio.Event) -> None:
        while not stopping.is_set():
            self._wake.clear()
            await asyncio.to_thread(self.step)
            next_due = await asyncio.to_thread(lambda: self.repository.health()["next_due"])
            delay = min(POLL_SECONDS, max(0.1, next_due - self.clock())) if next_due else POLL_SECONDS
            if not stopping.is_set():
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

    def step(self) -> str | None:
        if not self._controller:
            raise PluginConflict("plugin scheduling requires the daemon owner")
        now = int(self.clock())
        self.repository.tick(now)
        row = self.repository.claim(now)
        if row is None:
            return None
        self._execute(row)
        return row["id"]

    def _finish(self, row: dict, state: str, **kwargs) -> None:
        self.repository.finish(row["id"], row["claim"], state, now=int(self.clock()), **kwargs)

    def _inputs(self, row: dict, now: int) -> dict:
        values = {}
        for name in json.loads(row["grants_json"]):
            provider = self.providers.get(name)
            try:
                datum = provider(row["project"]) if provider is not None else None
                if datum is None:
                    raise _UnavailableInput("input_missing")
                if not isinstance(datum, dict) or datum.get("project_id") != row["project"] or (
                    type(datum.get("observed_at")) is not int or datum["observed_at"] > now
                ):
                    raise _UnavailableInput("input_invalid")
                if now - datum["observed_at"] > INPUT_MAX_AGE_SECONDS:
                    raise _UnavailableInput("input_stale")
                if name == "pbx.project.workerbee_catalog_summary":
                    count = datum.get("tool_count")
                    if type(count) is not int or not 0 <= count <= 512:
                        raise PluginConflict("invalid catalog count")
                    values[name] = {"tool_count": count, "observed_at": datum["observed_at"]}
                elif name == "pbx.project.opportunity_inbox":
                    if (
                        datum.get("source_kind") not in ("synthetic", "owner_note")
                        or not isinstance(datum.get("items"), list) or len(datum["items"]) > 100
                    ):
                        raise PluginConflict("local intake envelope is invalid")
                    # This provider is an owner-authored/synthetic local
                    # intake projection, with no accounts or raw connectors.
                    values[name] = {
                        "observed_at": datum["observed_at"], "items": datum["items"],
                        "source_kind": datum["source_kind"],
                        "seen_ids": self.repository.seen_leads(
                            row["instance_id"], datum["source_kind"],
                            [item["local_item_id"] for item in datum["items"]
                             if isinstance(item, dict) and isinstance(item.get("local_item_id"), str)],
                        ),
                    }
                else:
                    raise PluginConflict("unknown provider")
            except FileNotFoundError as exc:
                raise _UnavailableInput("input_missing") from exc
            except _UnavailableInput:
                raise
            except (OSError, ValueError) as exc:
                raise _UnavailableInput("input_invalid") from exc
        return values

    def _execute(self, row: dict) -> None:
        revision = self.repository.inspect(row["artifact"])
        runner = self.runner
        now = int(self.clock())
        qualification = self._qualification()
        if runner is None or qualification is None or not qualification.admits(
            revision["provenance"]["executor_sha256"], now,
        ):
            self._finish(row, "blocked", reason="qualified_runner_unavailable")
            return
        receipt = WheelReceipt(**revision["package"])
        wheel = self.root / f"{receipt.wheel_sha256}.whl"
        try:
            if inspect_wheel(read_wheel(wheel), receipt.filename) != receipt:
                raise PluginConflict("wheel identity changed")
        except (OSError, ValueError):
            self._finish(row, "blocked", reason="artifact_verification_failed")
            return
        try:
            inputs = self._inputs(row, now)
            limit = min(MAX_RUN_SECONDS, row["deadline"] - int(self.clock()))
            body = contracts.encode(contracts.request({
                "api_version": contracts.REQUEST_VERSION, "run_id": row["id"],
                "instance_id": row["instance_id"], "project_id": row["project"],
                "trigger": row["trigger"], "config": json.loads(row["config_json"]),
                "scheduled_for_utc": row["due"], "deadline_utc": int(self.clock()) + limit,
                "inputs": inputs,
            }))
        except _UnavailableInput as exc:
            self._finish(row, "blocked", reason=str(exc))
            return
        except (ValueError, KeyError):
            self._finish(row, "blocked", reason="input_unavailable_or_invalid")
            return
        supervisor = f"pbx-plugin-{row['id']}"
        if limit <= 0:
            self._finish(row, "blocked", reason="admission_deadline_elapsed")
            return
        if not self.repository.start(row["id"], row["claim"], supervisor, int(self.clock())):
            self._finish(row, "blocked", reason="admission_changed")
            return
        try:
            returned = runner.execute(supervisor, wheel, receipt, body, limit)
        except Exception:
            self._finish(row, "interrupted", reason="worker_outcome_unavailable")
            return
        cleanup = returned.cleanup_receipt
        if cleanup is not None:
            try:
                contracts.text(cleanup, 160)
            except ValueError:
                cleanup = None
        if returned.status != "success" or returned.result is None:
            reason = returned.status if returned.status in {"timeout", "exit_nonzero", "protocol"} else "protocol"
            self._finish(row, "timeout" if reason == "timeout" else "failed", reason=reason, cleanup=cleanup)
            return
        try:
            result = contracts.result(contracts.decode(returned.result))
        except ValueError:
            self._finish(row, "failed", reason="invalid_result", cleanup=cleanup)
            return
        accepted: tuple[str, list[str]] | None = None
        inbox = inputs.get("pbx.project.opportunity_inbox")
        if inbox is not None and "processed_ids" in result.get("data", {}):
            source_kind = inbox["source_kind"]
            permitted = {
                item["local_item_id"] for item in inbox["items"]
                if isinstance(item, dict) and isinstance(item.get("local_item_id"), str)
                and item.get("source_kind") == source_kind
            }
            returned_ids = result.get("data", {}).get("processed_ids", [])
            if (
                source_kind not in ("synthetic", "owner_note")
                or not isinstance(returned_ids, list) or len(returned_ids) > 5
                or any(not isinstance(item, str) or item not in permitted for item in returned_ids)
            ):
                self._finish(row, "failed", reason="invalid_local_intake_receipt", cleanup=cleanup)
                return
            accepted = (source_kind, returned_ids)
        self._finish(row, "success", result=result, cleanup=cleanup, accepted_leads=accepted)

    def reconcile(self, run: str, supervisor: str) -> bool:
        if not self._controller or self.runner is None:
            raise PluginConflict("plugin reconciliation requires the daemon owner and runner")
        return self._reconcile_owned(run, supervisor)

    def _reconcile_owned(self, run: str, supervisor: str) -> bool:
        runner = self.runner
        if runner is None:
            return False
        artifact = self.repository.recovery_artifact(run, supervisor)
        if artifact is None:
            return False
        qualification = self._qualification()
        revision = self.repository.inspect(artifact)
        if qualification is None or not qualification.admits(
            revision["provenance"]["executor_sha256"], int(self.clock()),
        ):
            return False
        try:
            receipt = runner.reconcile(supervisor)
        except (OSError, ValueError):
            return False
        return bool(receipt and self.repository.reconciled(run, supervisor, receipt, int(self.clock())))
