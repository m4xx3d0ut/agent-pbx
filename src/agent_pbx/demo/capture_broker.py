"""Owner-admitted terminal and browser capture with private job artifacts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
from threading import Event, Lock
from time import monotonic, sleep, time
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ..agent_messaging import MessagingIdentity, messaging_identity
from ..persistence.connection import SQLiteConnectionFactory
from ..persistence.transactions import begin_immediate
from ..scope_loopback import read_owner_scope_profile
from .capture_targets import CaptureTargets, panes, read_frames


CAPTURE_TOOLS = ("pbx_capture_targets", "pbx_capture_start", "pbx_capture_status", "pbx_capture_stop")
PLUGIN_ID = "agent-pbx.demo-capture"
MAX_OUTPUT = 128 * 1024 * 1024
MAX_INPUT = 64 * 1024 * 1024
MAX_ROWS = 5000
OPEN_STATES = ("pending", "queued", "running", "stopping")
WORKER_LOADER = (
    "import hashlib,os,stat,sys;"
    "p,h=sys.argv[1:];"
    "f=os.fdopen(os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb');"
    "s=os.fstat(f.fileno());"
    "assert stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_size<131072;"
    "b=f.read(131072);f.close();assert hashlib.sha256(b).hexdigest()==h;"
    "exec(compile(b,p,'exec'),{'__name__':'__main__','__file__':p})"
)


def origin(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Provide an approved HTTP(S) browser origin.")
    return f"{parsed.scheme}://{parsed.netloc}"


@dataclass(frozen=True)
class CaptureProfile:
    director: str
    requesters: frozenset[str]
    outer_socket: str
    outer_tmux: str
    origins: tuple[str, ...]
    python: str
    worker: str
    worker_sha256: str
    browser: str | None = None
    browser_sha256: str | None = None
    browser_cache: str | None = None
    browser_requesters: frozenset[str] = frozenset()

    @classmethod
    def load(cls, path):
        raw = read_owner_scope_profile(path)
        keys = {"version", "director", "requesters", "outer_socket", "outer_tmux", "origins",
                "python", "worker", "worker_sha256"}
        if (not isinstance(raw, dict) or not keys <= raw.keys()
                or raw.keys() - keys - {"browser", "browser_sha256", "browser_cache", "browser_requesters"}
                or raw["version"] != 1):
            raise ValueError("Invalid capture profile.")
        for name in ("outer_socket", "outer_tmux", "python", "worker"):
            if not isinstance(raw[name], str) or not Path(raw[name]).is_absolute():
                raise ValueError("Capture worker and terminal paths must be absolute.")
        if (not isinstance(raw["requesters"], list) or len(raw["requesters"]) > 128
                or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", v)
                       for v in (raw["director"], *raw["requesters"]))
                or not isinstance(raw["worker_sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", raw["worker_sha256"])):
            raise ValueError("Invalid capture authority or worker identity.")
        if (not isinstance(raw["origins"], list) or len(raw["origins"]) > 20
                or any(not isinstance(value, str) or origin(value) != value for value in raw["origins"])):
            raise ValueError("Capture browser origins must be exact HTTP(S) origins.")
        browser, browser_sha = raw.get("browser"), raw.get("browser_sha256")
        if raw["origins"] and (not isinstance(browser, str) or not Path(browser).is_absolute()
                               or not isinstance(browser_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", browser_sha)):
            raise ValueError("Browser capture requires a pinned executable.")
        cache = raw.get("browser_cache")
        if cache is not None and (not isinstance(cache, str) or not Path(cache).is_absolute()):
            raise ValueError("Browser cache path must be absolute.")
        browser_requesters = raw.get("browser_requesters", [])
        if (not isinstance(browser_requesters, list)
                or any(not isinstance(agent, str) or agent not in raw["requesters"]
                       for agent in browser_requesters)):
            raise ValueError("Browser requesters must be individually enrolled for capture.")
        return cls(raw["director"], frozenset(raw["requesters"]), raw["outer_socket"], raw["outer_tmux"],
                   tuple(raw["origins"]), raw["python"], raw["worker"], raw["worker_sha256"], browser, browser_sha,
                   cache, frozenset(browser_requesters))

    def may_request_browser(self, agent):
        return agent == self.director or agent in self.browser_requesters


class BrowserStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["click", "press", "wait"]
    value: str = Field(default="", max_length=160)
    delay_ms: int = Field(default=0, ge=0, le=4000)


class CaptureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    target: Literal["self", "managed-pane", "outer-pane", "outer-window", "browser"] = "self"
    selector: str = Field(default="", max_length=400)
    output: Literal["png", "log", "webm"] = "png"
    history: bool = False
    full_page: bool = False
    width: int | None = Field(default=None, ge=320, le=2560)
    height: int | None = Field(default=None, ge=180, le=1600)
    seconds: int = Field(default=8, ge=1, le=120)
    fps: int = Field(default=8, ge=2, le=12)
    playback_speed: float = Field(default=1, ge=0.5, le=3)
    steps: list[BrowserStep] = Field(default_factory=list, max_length=12)

    def checked(self, profile):
        if str(UUID(self.request_id)) != self.request_id:
            raise ValueError("Capture requires a canonical request UUID.")
        if (self.width is None) != (self.height is None):
            raise ValueError("Set both pixel dimensions or use the rendered size.")
        if self.output == "webm" and self.width is not None and (self.width % 2 or self.height % 2):
            raise ValueError("WebM pixel dimensions must both be even.")
        if self.output == "log" and (self.width is not None or self.target in {"browser", "outer-window"}):
            raise ValueError("Pane text exports have no pixel dimensions.")
        if self.history and (self.target in ("outer-window", "browser") or self.output == "webm"):
            raise ValueError("History export requires a single pane and PNG or log output.")
        if self.steps and self.target != "browser":
            raise ValueError("Browser steps require a browser capture.")
        if self.full_page and (self.target != "browser" or self.output != "png"):
            raise ValueError("Full-page capture requires a browser PNG.")
        if self.target == "browser" and origin(self.selector) not in profile.origins:
            raise ValueError("The browser origin is outside the protected capture profile.")


class CaptureBroker:
    def __init__(self, state, store, profile, active_artifact, *, seat_admission=None):
        self.root = state / "demo-capture"
        self.root.mkdir(mode=0o700, exist_ok=True)
        custody = self.root.lstat()
        if not stat.S_ISDIR(custody.st_mode) or custody.st_uid != os.geteuid() or custody.st_mode & 0o077:
            raise ValueError("Capture output requires an owner-only directory.")
        self.profile = profile
        self.targets = CaptureTargets(store, profile)
        self.active_artifact = active_artifact
        self.seat_admission = seat_admission
        self.db = SQLiteConnectionFactory(self.root / "jobs.sqlite")
        self.lock = Lock()
        self.closing = Event()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="capture")
        with self.db.managed() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, thread TEXT NOT NULL, role TEXT NOT NULL,
                request TEXT NOT NULL, target TEXT NOT NULL, artifact TEXT NOT NULL,
                digest TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, result TEXT
            )""")
            db.execute("UPDATE jobs SET state='interrupted' WHERE state IN ('pending','queued','running','stopping')")
        (self.root / "jobs.sqlite").chmod(0o600)

    def close(self):
        self.closing.set()
        self.pool.shutdown(wait=True, cancel_futures=True)

    def register_mcp(self, mcp):
        def actor():
            value = messaging_identity.get()
            if not self.eligible(value):
                raise ValueError("Capture requires an enrolled managed Agent.")
            return value

        @mcp.tool()
        def pbx_capture_targets() -> dict:
            """List the current capture surfaces allowed for this managed Agent."""
            return self.catalog(actor())

        @mcp.tool()
        def pbx_capture_start(request: CaptureRequest) -> dict:
            """Request an owner-reviewed browser or outer capture, or capture your own managed pane."""
            return self.request(actor(), request)

        @mcp.tool()
        def pbx_capture_status(job_id: str) -> dict:
            """Get the state and local artifact receipt of your exact capture job."""
            return self.status(actor(), job_id)

        @mcp.tool()
        def pbx_capture_stop(job_id: str) -> dict:
            """Stop your exact capture job and finalize terminal frames already acquired."""
            return self.status(actor(), job_id, stop=True)

    def _enrolled(self, actor):
        return bool(actor and actor.agent_id in {*self.profile.requesters, self.profile.director}
                    and self.active_artifact())

    def _seat(self, actor, *, starting=False):
        if self.seat_admission is not None and actor.agent_id.startswith("codex-plugin-"):
            return self.seat_admission(actor.agent_id, actor.session_id, starting=starting)
        return None

    def discoverable(self, actor):
        return self._enrolled(actor) and (self.eligible(actor) or bool(self._seat(actor, starting=True)))

    def eligible(self, actor):
        if not self._enrolled(actor) or not self.targets.actor_current(actor):
            return False
        return (self.seat_admission is None or not actor.agent_id.startswith("codex-plugin-")
                or bool(self._seat(actor)))

    def catalog(self, actor):
        if not self.eligible(actor):
            raise ValueError("Capture requires an enrolled managed Agent.")
        result = {"self": True}
        if self.profile.may_request_browser(actor.agent_id):
            result["browser_origins"] = list(self.profile.origins)
        if actor.agent_id == self.profile.director:
            binary, socket = self.targets.outer()
            result["outer"] = [{"pane": row.pane, "window": row.window, "columns": row.cols, "rows": row.rows}
                               for row in panes(binary, socket, "-a")]
            result["managed"] = [row["entity_id"] for row in self.targets.store.list_tmux_runtime_mappings()
                                 if row["state"] == "ready" and row["server_mode"] == "dedicated"]
        return result

    def _target(self, actor, request):
        target = self.targets.target(actor, request.target, request.selector)
        seat = self._seat(actor)
        return target | {"seat_transition": seat} if seat else target

    @staticmethod
    def _public(row):
        request = json.loads(row["request"])
        target = json.loads(row["target"])
        return {"id": row["id"], "agent": row["agent"], "digest": row["digest"], "state": row["state"],
                "created_at": row["created"],
                "target": request["target"], "selector": request["selector"], "output": request["output"],
                "seconds": request["seconds"], "width": request["width"], "height": request["height"],
                "fps": request["fps"], "playback_speed": request["playback_speed"],
                "history": request["history"], "full_page": request["full_page"],
                "panes": [pane["pane"] for pane in target.get("panes", ())],
                "browser_steps": request["steps"], "result": json.loads(row["result"]) if row["result"] else None}

    @staticmethod
    def _expire(db):
        db.execute("UPDATE jobs SET state='expired' WHERE state='pending' AND created<?", (time() - 300,))

    @staticmethod
    def _row(db, job):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if row is None:
            raise KeyError(job)
        return dict(row)

    def request(self, actor, request):
        if not self.eligible(actor):
            raise ValueError("Capture requires an enrolled managed Agent.")
        request.checked(self.profile)
        target = self._target(actor, request)
        body = request.model_dump_json()
        pin = json.dumps(target, sort_keys=True)
        artifact = self.active_artifact()
        if artifact is None:
            raise ValueError("The demo capture package is no longer active.")
        digest = sha256(json.dumps([actor.agent_id, actor.session_id, body, pin, artifact]).encode()).hexdigest()
        queued = request.target == "self"
        with self.lock, self.db.managed() as db:
            begin_immediate(db)
            self._expire(db)
            exists = db.execute("SELECT digest FROM jobs WHERE id=?", (request.request_id,)).fetchone()
            if exists:
                if exists["digest"] != digest:
                    raise ValueError("Capture request ID belongs to another target or thread.")
                return self._public(self._row(db, request.request_id))
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('pending','queued','running','stopping')").fetchone()[0]
            stored = sum(p.stat().st_size for p in self.root.glob("*/artifact-*") if p.is_file())
            if count >= 6 or stored > 1024**3 or db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] >= 1000:
                raise ValueError("The capture storage, queue, or receipt limit was reached.")
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                       (request.request_id, actor.agent_id, actor.session_id, actor.agent_type, body, pin,
                        artifact, digest, "queued" if queued else "pending", time()))
            public = self._public(self._row(db, request.request_id))
        if queued:
            self.pool.submit(self._run, request.request_id)
        return public

    def approve(self, job, digest, approve):
        with self.lock, self.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, job)
            if row["state"] != "pending" or digest != row["digest"] or time() - row["created"] > 300:
                raise ValueError("That capture approval is no longer current.")
            if approve:
                actor = MessagingIdentity(row["agent"], row["thread"], row["role"])
                request = CaptureRequest.model_validate_json(row["request"])
                self._retained(row, actor, request, json.loads(row["target"]))
            db.execute("UPDATE jobs SET state=? WHERE id=?", ("queued" if approve else "denied", job))
            public = self._public(self._row(db, job))
        if approve:
            self.pool.submit(self._run, job)
        return public

    def list(self):
        with self.lock, self.db.managed() as db:
            self._expire(db)
            return [self._public(dict(row)) for row in db.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 80")]

    def has_open_jobs(self, agent_id):
        with self.db.managed() as db:
            return bool(db.execute(
                """SELECT 1 FROM jobs WHERE agent=? AND
                   (state IN ('queued','running','stopping') OR (state='pending' AND created>=?))
                   LIMIT 1""", (agent_id, time() - 300),
            ).fetchone())

    def status(self, actor, job, stop=False):
        with self.lock, self.db.managed() as db:
            if stop:
                begin_immediate(db)
            row = self._row(db, job)
            if actor is not None and (not self.eligible(actor)
                                       or (row["agent"], row["thread"]) != (actor.agent_id, actor.session_id)):
                raise ValueError("Capture belongs to another managed thread.")
            if stop and row["state"] in OPEN_STATES:
                state = "stopping" if row["state"] in ("running", "stopping") else "canceled"
                db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job))
            return self._public(self._row(db, job))

    def _retained(self, row, actor, request, target):
        if (self.closing.is_set() or not self.eligible(actor) or row["artifact"] != self.active_artifact()
                or self._target(actor, request) != target):
            raise ValueError("Capture stopped because the approved runtime or authority changed.")

    def _frames(self, row, actor, request, target, path):
        count = 0
        start = monotonic()
        with path.open("xb") as wire:
            while True:
                state = self.status(None, row["id"])["state"]
                if state == "stopping" and count:
                    break
                if state != "running":
                    raise ValueError("Capture stopped before it acquired a frame.")
                self._retained(row, actor, request, target)
                frames = read_frames(target, request.history, request.output != "log")
                self._retained(row, actor, request, target)
                if any(len(frame["lines"]) > MAX_ROWS for frame in frames):
                    raise ValueError("Retained history exceeds the capture row limit.")
                wire.write((json.dumps({"at": monotonic() - start, "panes": frames}, ensure_ascii=False) + "\n").encode())
                count += 1
                if wire.tell() > MAX_INPUT:
                    raise ValueError("Capture input budget exhausted.")
                if request.output != "webm" or monotonic() >= start + request.seconds:
                    break
                sleep(min(1 / request.fps, max(0, count / request.fps - (monotonic() - start))))
        return count

    def _export(self, row, job, request, frame_count, actor, target):
        config = request.model_dump() | {"origins": self.profile.origins, "frames": frame_count,
                                         "browser": self.profile.browser, "browser_sha256": self.profile.browser_sha256}
        with (job / "request.json").open("x", encoding="utf-8") as wire:
            json.dump(config, wire)
        command = [self.profile.python, "-I", "-B", "-c", WORKER_LOADER,
                   self.profile.worker, self.profile.worker_sha256]
        env = {"PATH": "/usr/bin:/bin", "HOME": str(job), "LANG": "C.UTF-8",
               "XDG_CACHE_HOME": str(job), "TMPDIR": str(job), "PYTHONDONTWRITEBYTECODE": "1"}
        if self.profile.browser_cache:
            env["PLAYWRIGHT_BROWSERS_PATH"] = self.profile.browser_cache
        with subprocess.Popen(command, cwd=job, env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            deadline = monotonic() + request.seconds + 35
            check_storage = 0
            try:
                while proc.poll() is None:
                    self._retained(row, actor, request, target)
                    if request.target == "browser" and self.status(None, row["id"])["state"] == "stopping":
                        raise ValueError("Browser recording stopped before finalization.")
                    if request.target == "browser" and monotonic() >= check_storage:
                        self._check_workspace_budget(job)
                        check_storage = monotonic() + 0.5
                    if monotonic() >= deadline:
                        raise ValueError("The capture renderer did not finish in time.")
                    sleep(0.15)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=3)
            if proc.returncode:
                raise ValueError("The configured capture renderer failed.")
        self._retained(row, actor, request, target)
        artifacts = []
        total = 0
        suffix = "txt" if request.output == "log" else request.output
        for path in sorted(job.glob("artifact-*." + suffix)):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise ValueError("Unexpected capture artifact custody.")
            total += info.st_size
            if total > MAX_OUTPUT or len(artifacts) >= 16:
                raise ValueError("Capture output budget exhausted.")
            with path.open("rb") as stream:
                digest = sha256()
                for chunk in iter(lambda: stream.read(262144), b""):
                    digest.update(chunk)
            artifacts.append({"path": str(path), "bytes": info.st_size, "sha256": digest.hexdigest()})
        if not artifacts:
            raise ValueError("The renderer returned no capture artifact.")
        return {"artifacts": artifacts, "frames": frame_count, "playback_speed": request.playback_speed}

    @staticmethod
    def _check_workspace_budget(job):
        total, entries = 0, 0
        for directory, subdirs, files in os.walk(job):
            entries += len(subdirs) + len(files)
            for name in files:
                try:
                    info = (Path(directory) / name).lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    total += info.st_blocks * 512
            if entries > 4096 or total > 2 * MAX_OUTPUT:
                raise ValueError("Browser capture exceeded its private workspace budget.")

    def _run(self, job_id):
        with self.lock, self.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, job_id)
            if row["state"] != "queued":
                return
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (job_id,))
        actor = MessagingIdentity(row["agent"], row["thread"], row["role"])
        request = CaptureRequest.model_validate_json(row["request"])
        target = json.loads(row["target"])
        job = self.root / job_id
        try:
            self._retained(row, actor, request, target)
            job.mkdir(mode=0o700)
            count = self._frames(row, actor, request, target, job / "frames.jsonl") if request.target != "browser" else 0
            result = self._export(row, job, request, count, actor, target)
            retained = {Path(artifact["path"]).name for artifact in result["artifacts"]}
            for path in job.iterdir():
                if path.name not in retained:
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            state = "complete"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            state, result = "failed", {"reason": str(exc)[:240]}
            if job.is_dir() and not job.is_symlink():
                try:
                    shutil.rmtree(job)
                except OSError:
                    result["cleanup_required"] = True
        with self.lock, self.db.managed() as db:
            db.execute("UPDATE jobs SET state=?,result=? WHERE id=?", (state, json.dumps(result), job_id))
