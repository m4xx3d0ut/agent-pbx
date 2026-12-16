"""Owner-local provisioning of an enrolled, stopped plugin seat."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import io
import os
import re
import stat
import uuid
from pathlib import Path
from zipfile import ZipFile

from ..codex.event_bridge import AppServerBridgeError, AppServerJsonlClient
from ..codex_sessions import codex_session_metadata_from_file, default_codex_home, find_codex_session_file
from ..persistence.transactions import begin_immediate
from .packages import inspect_wheel, read_wheel
from .repository import PluginConflict
from .seats import PluginSeats, SeatEnrollment


class PluginSeatProvisioner:
    def __init__(self, seats: PluginSeats, plugin_root: Path, codex_bin: str) -> None:
        self.seats = seats
        self.repository = seats.repository
        self.plugin_root = plugin_root
        self.workspaces = self.repository.db.path.parent / "plugin-seats"
        self.codex_bin = codex_bin
        self.client_factory = AppServerJsonlClient
        with self.repository.db.managed() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS plugin_seat_provisions (
                    artifact TEXT PRIMARY KEY REFERENCES plugin_revisions(digest) ON DELETE CASCADE,
                    workspace TEXT NOT NULL UNIQUE,
                    thread_id TEXT
                )
            """)

    @staticmethod
    def _private_directory(path: Path) -> None:
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if (
            path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077
        ):
            raise PluginConflict("The managed seat directory must be private and owner-controlled.")

    def _reserve(self, namespace: str, artifact: str) -> tuple[Path, str | None]:
        with self.repository.db.managed() as db:
            begin_immediate(db)
            row = db.execute(
                "SELECT workspace,thread_id FROM plugin_seat_provisions WHERE artifact=?", (artifact,),
            ).fetchone()
            if row is not None:
                return Path(row["workspace"]), row["thread_id"]
            workspace = self.workspaces / f"{namespace}-{uuid.uuid4().hex[:12]}"
            db.execute("""
                INSERT INTO plugin_seat_provisions(artifact,workspace) VALUES (?,?)
            """, (artifact, str(workspace)))
            return workspace, None

    def _seat(self, namespace: str) -> dict | None:
        return next((seat for seat in self.seats.list() if seat["namespace"] == namespace), None)

    def _prepare_workspace(self, workspace: Path, artifact: str) -> None:
        if workspace.parent != self.workspaces:
            raise PluginConflict("The saved setup workspace is outside the managed seat directory.")
        self._private_directory(workspace)
        revision = self.repository.inspect(artifact)
        raw = read_wheel(self.plugin_root / f"{revision['wheel_sha256']}.whl")
        if hashlib.sha256(raw).hexdigest() != revision["wheel_sha256"]:
            raise PluginConflict("The reviewed package bytes changed.")
        package = revision["package"]
        wheel = inspect_wheel(raw, package["filename"])
        module = wheel.entry_point.partition(":")[0].replace(".", "/")
        with ZipFile(io.BytesIO(raw)) as archive:
            package_dir = module if f"{module}/__init__.py" in archive.namelist() else module.rpartition("/")[0]
            persona = f"{package_dir}/persona.md"
            if persona not in archive.namelist():
                return
            if archive.getinfo(persona).file_size > 16_384:
                raise PluginConflict("The starter persona exceeds the setup limit.")
            content = archive.read(persona)
        try:
            content.decode("utf-8")
        except UnicodeError as exc:
            raise PluginConflict("The starter persona must be UTF-8 text.") from exc
        path = workspace / "AGENTS.md"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.stat().st_size != len(content) or path.read_bytes() != content:
                raise PluginConflict("The prepared workspace already has different instructions.")
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)

    @staticmethod
    def _rollout_matches(thread_id: str, workspace: Path) -> bool:
        home = default_codex_home().resolve()
        path = find_codex_session_file(thread_id, codex_home=home)
        if path is None:
            return False
        if path.is_symlink() or not path.resolve().is_relative_to(home / "sessions"):
            raise PluginConflict("The prepared thread is outside the owner-local Codex session store.")
        identity = codex_session_metadata_from_file(path)
        if (identity.get("id"), identity.get("cwd")) != (thread_id, str(workspace)):
            raise PluginConflict("The prepared Codex thread identity or workspace changed.")
        return True

    async def _create_thread(self, workspace: Path, artifact: str, title: str,
                             previous_thread: str | None) -> str:
        client = self.client_factory(
            [self.codex_bin, "-c", "mcp_servers={}", "app-server", "--listen", "stdio://"],
            request_timeout=8.0,
        )
        try:
            await client.start()
            found = await client.request("thread/list", {"cwd": str(workspace), "limit": 2})
            rows = found["data"]
            if found.get("nextCursor") or (rows and not (
                len(rows) == 1 and previous_thread and rows[0].get("id") == previous_thread
            )):
                raise PluginConflict("An existing thread needs review. Use the verified existing-seat setup.")
            if rows:
                thread_id = previous_thread
            else:
                started = await client.request("thread/start", {
                    "cwd": str(workspace), "approvalPolicy": "never", "sandbox": "read-only",
                    "ephemeral": False,
                })
                thread = started["thread"]
                thread_id = thread["id"]
                if str(uuid.UUID(thread_id)) != thread_id or thread["cwd"] != str(workspace):
                    raise PluginConflict("Codex returned a different workspace or invalid thread identity.")
                with self.repository.db.managed() as db:
                    recorded = db.execute("""
                        UPDATE plugin_seat_provisions SET thread_id=?
                        WHERE artifact=? AND workspace=? AND EXISTS (
                            SELECT 1 FROM plugin_types WHERE active_digest=?
                        )
                    """, (thread_id, artifact, str(workspace), artifact))
                    if recorded.rowcount != 1:
                        raise PluginConflict("The active plugin revision changed during seat setup.")
            # Naming commits the empty session to Codex's rollout store. No turn is needed.
            await client.request("thread/name/set", {"threadId": thread_id, "name": title})
        except (AppServerBridgeError, OSError, KeyError, TypeError, ValueError, asyncio.TimeoutError) as exc:
            if isinstance(exc, PluginConflict):
                raise
            raise PluginConflict("Codex seat setup did not finish. Retry Create seat to check the saved preparation.") from exc
        finally:
            await client.close()
        if not self._rollout_matches(thread_id, workspace):
            raise PluginConflict("Codex has not saved the prepared thread. Retry Create seat.")
        return thread_id

    async def create(self, plugin_id: str, artifact: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{64}", artifact):
            raise PluginConflict("Review the exact installed plugin revision before creating a seat.")
        with self.repository.db.managed() as db:
            descriptor = self.seats._descriptor(db, plugin_id, artifact)
        if descriptor["workspace_kind"] != "owner-local":
            raise PluginConflict("Create seat requires an owner-local plugin workspace.")
        namespace = descriptor["namespace"]
        self._private_directory(self.workspaces)
        path = self.workspaces / f".{namespace}.setup.lock"
        with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "rb") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                raise PluginConflict("The seat setup lock is outside owner custody.")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PluginConflict("Seat setup is already running. Refresh the plugin after it finishes.") from exc
            existing = self._seat(namespace)
            if existing is not None:
                if (existing["plugin_id"], existing["artifact"]) != (plugin_id, artifact):
                    raise PluginConflict("A different seat is already enrolled for this plugin namespace.")
                return existing
            workspace, thread_id = self._reserve(namespace, artifact)
            self._prepare_workspace(workspace, artifact)
            if thread_id is None or not self._rollout_matches(thread_id, workspace):
                thread_id = await self._create_thread(workspace, artifact, descriptor["display"]["name"], thread_id)
            return self.seats.enroll(SeatEnrollment(plugin_id, artifact, str(workspace), thread_id))
