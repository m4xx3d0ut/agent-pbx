"""Explicit, boot-qualified wheel execution through one Linux user scope per run."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .contracts import MAX_DOCUMENT, decode
from .packages import WheelReceipt, inspect_wheel, read_wheel
from .runner import RunnerQualification, WorkerResult
from .scope_worker import (
    BOOTSTRAP_ENTERED, BWRAP, CGROUP_REFUSED, CGROUP_VERIFIED, INNER_ENTERED, INNER_REFUSED,
    ISOLATION_OK, MEMORY, PYTHON, SANDBOX_EXEC_REFUSED, SYSTEMD_RUN, TASKS, TIMED_ARMED, cgroup_parent,
)

QUALIFICATION_ENV = "AGENT_PBX_AGENT_PLUGIN_RUNNER_RECEIPT"
RECEIPT_VERSION = "agent-pbx.plugin-linux-runner/v1"
MAX_PROOF_AGE = 4 * 60 * 60
RUN_ID = re.compile(r"pbx-plugin-(?:run|probe)-[0-9a-f]{32}")
BOOT = Path("/proc/sys/kernel/random/boot_id")
BOOTSTRAP = Path(__file__).with_name("scope_worker.py").resolve()
MAX_REAP_SECONDS = 3

_PROBE_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
_BOOTSTRAP_READY = BOOTSTRAP_ENTERED + CGROUP_VERIFIED
_INNER_READY = _BOOTSTRAP_READY + INNER_ENTERED
_WIRE = (
    (BOOTSTRAP_ENTERED, "bootstrap_entered"),
    (BOOTSTRAP_ENTERED + CGROUP_REFUSED, "cgroup_refused"),
    (_BOOTSTRAP_READY, "cgroup_verified"),
    (_BOOTSTRAP_READY + SANDBOX_EXEC_REFUSED, "sandbox_exec_refused"),
    (_INNER_READY, "inner_entered"),
    (_INNER_READY + INNER_REFUSED, "inner_refused"),
    (_INNER_READY + ISOLATION_OK, "isolation_ok"),
    (_INNER_READY + TIMED_ARMED, "timed_armed"),
)


class _Stage(str, Enum):
    CONFIGURATION = "configuration"
    IDENTITY = "identity"
    SCOPE_PREFLIGHT = "scope_preflight"
    INTENT = "intent"
    REQUEST = "request"
    SPAWN = "spawn"
    LAUNCHER_WITNESS = "launcher_witness"
    LAUNCHER_RECORD = "launcher_record"
    CAPTURE_READ = "capture_read"
    CAPTURE_WAIT = "capture_wait"
    LAUNCHER_CLOSE = "launcher_close"
    LAUNCHER_POLL = "launcher_poll"
    LAUNCHER_KILL = "launcher_kill"
    LAUNCHER_WAIT = "launcher_wait"
    SCOPE_READ = "scope_read"
    SETTLED_RECORD = "settled_record"
    PROOF = "proof"


class _Reason(str, Enum):
    OPERATION_FAILED = "operation_failed"
    DEADLINE = "deadline"
    UNEXPECTED_WIRE = "unexpected_wire"
    UNEXPECTED_EXIT = "unexpected_exit"
    BOOTSTRAP_UNOBSERVED = "bootstrap_unobserved"
    CGROUP_UNOBSERVED = "cgroup_verification_unobserved"
    CGROUP_REFUSED = "cgroup_refused"
    SANDBOX_EXEC_REFUSED = "sandbox_exec_refused"
    SANDBOX_ENTRY_UNOBSERVED = "sandbox_entry_unobserved"
    INNER_REFUSED = "inner_refused"
    INNER_OUTCOME_UNOBSERVED = "inner_outcome_unobserved"
    CLEANUP_UNPROVEN = "cleanup_unproven"
    IDENTITY_CHANGED = "identity_changed"


@dataclass
class _Probe:
    timed: bool = False
    stage: _Stage = _Stage.CONFIGURATION
    first: tuple[_Stage, _Reason] | None = None
    marker: str = "none"
    outcome: str = "not_observed"
    witness: str = "not_observed"
    cleanup: str = "not_started"

    def fail(self, reason: _Reason = _Reason.OPERATION_FAILED) -> None:
        if self.first is None:
            self.first = self.stage, reason

    def observe(self, output: bytes | bytearray) -> None:
        for prefix, marker in _WIRE:
            if output.startswith(prefix):
                self.marker = marker

    def accepts(self, status: str, output: bytes | None) -> bool:
        expected = _INNER_READY + (TIMED_ARMED if self.timed else ISOLATION_OK)
        expected_status = "exit_nonzero" if self.timed else "success"
        return status == expected_status and output == expected

    def capture_result(self, status: str, output: bytes | None) -> None:
        if status in ("success", "exit_nonzero", "timeout", "protocol"):
            self.outcome = status
        if self.accepts(status, output):
            return
        if status == "timeout":
            self.fail(_Reason.DEADLINE)
            return
        expected = _INNER_READY + (TIMED_ARMED if self.timed else ISOLATION_OK)
        if output == expected:
            self.fail(_Reason.UNEXPECTED_EXIT)
            return
        absent_or_refused = {
            b"": _Reason.BOOTSTRAP_UNOBSERVED, BOOTSTRAP_ENTERED: _Reason.CGROUP_UNOBSERVED,
            BOOTSTRAP_ENTERED + CGROUP_REFUSED: _Reason.CGROUP_REFUSED,
            _BOOTSTRAP_READY: _Reason.SANDBOX_ENTRY_UNOBSERVED,
            _BOOTSTRAP_READY + SANDBOX_EXEC_REFUSED: _Reason.SANDBOX_EXEC_REFUSED,
            _INNER_READY: _Reason.INNER_OUTCOME_UNOBSERVED,
            _INNER_READY + INNER_REFUSED: _Reason.INNER_REFUSED,
        }
        self.fail(absent_or_refused.get(output, _Reason.UNEXPECTED_WIRE)
                  if status == "exit_nonzero" else _Reason.UNEXPECTED_WIRE)

    def error(self) -> ProbeQualificationError:
        self.fail()
        assert self.first is not None
        stage, reason = self.first
        return ProbeQualificationError(
            probe="timed" if self.timed else "isolation",
            stage=stage.value, reason=reason.value, last_marker=self.marker, capture_outcome=self.outcome,
            launcher_witness=self.witness, cleanup=self.cleanup,
        )


class ProbeQualificationError(ValueError):
    def __init__(self, **fields: str) -> None:
        super().__init__("stock plugin runner host qualification unavailable")
        self.diagnostic = {"schema": "agent-pbx.plugin-probe-diagnosis/v1", **fields}


def _boot() -> str:
    return str(uuid.UUID(BOOT.read_text().strip()))


def _private_directory(path: Path) -> None:
    attrs = path.lstat()
    if path.resolve() != path or not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
        raise ValueError("runner state must be a canonical owner-private directory")


def _read_record(path: Path) -> dict:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        attrs = os.fstat(file.fileno())
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
            raise ValueError("runner record must be a private ordinary file")
        record = decode(file.read(4097), maximum=4096)
        if not isinstance(record, dict):
            raise ValueError("invalid runner record")
        return record


def _write_record(path: Path, record: dict) -> None:
    # Exclusive create fences duplicate dispatch across processes and restarts.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as file:
        file.write((json.dumps(record, sort_keys=True) + "\n").encode())
        file.flush()
        os.fsync(file.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _executor_digest() -> str:
    digest = hashlib.sha256(RECEIPT_VERSION.encode())
    for path in (Path(__file__).resolve(), BOOTSTRAP, *(Path(p).resolve(strict=True) for p in (BWRAP, SYSTEMD_RUN, PYTHON))):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _process_start(pid: int) -> int | None:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except FileNotFoundError:
        return None


def _capture(process: subprocess.Popen, deadline: float, probe: _Probe | None = None) -> tuple[str, bytes | None]:
    assert process.stdout is not None
    output = bytearray()
    with selectors.DefaultSelector() as select:
        select.register(process.stdout, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0:
            if not select.select(remaining):
                break
            chunk = os.read(process.stdout.fileno(), min(4096, MAX_DOCUMENT + 1 - len(output)))
            if not chunk:
                if probe is not None:
                    probe.stage = _Stage.CAPTURE_WAIT
                try:
                    code = process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    break
                return ("success" if code == 0 else "exit_nonzero"), bytes(output)
            output.extend(chunk)
            if probe is not None:
                probe.observe(output)
            if len(output) > MAX_DOCUMENT:
                return "protocol", None
    return "timeout", None


def _reap_launcher(child: subprocess.Popen, probe: _Probe | None) -> None:
    try:
        if probe is not None:
            probe.stage = _Stage.LAUNCHER_CLOSE
        if child.stdout is not None:
            child.stdout.close()
        if probe is not None:
            probe.stage = _Stage.LAUNCHER_POLL
        if child.poll() is None:
            if probe is not None:
                probe.stage = _Stage.LAUNCHER_KILL
            with suppress(ProcessLookupError):
                child.kill()
            # RuntimeMaxSec still fences all descendants if the launcher dies.
            if probe is not None:
                probe.stage = _Stage.LAUNCHER_WAIT
            child.wait(timeout=MAX_REAP_SECONDS)
    except _PROBE_ERRORS as exc:
        if probe is not None:
            wait_timeout = isinstance(exc, subprocess.TimeoutExpired)
            probe.cleanup = probe.stage.value + ("_timeout" if wait_timeout else "_failed")
            reason = _Reason.DEADLINE if wait_timeout else _Reason.OPERATION_FAILED
            probe.fail(reason)
        raise
    if probe is not None:
        probe.cleanup = "launcher_reaped_scope_unchecked"


class StockLinuxRunner:
    def __init__(self, root: Path, receipt: Path) -> None:
        if (
            not root.is_absolute() or root.resolve() != root
            or not receipt.is_absolute() or receipt.resolve() != receipt
        ):
            raise ValueError("runner requires canonical absolute paths")
        _private_directory(root.parent)
        _private_directory(receipt.parent)
        self.root = root
        self.receipt = receipt
        self.uid = os.getuid()
        if not self.uid or not BOOT.is_file():
            raise ValueError("runner requires an unprivileged Linux owner")
        self.group_parent = cgroup_parent(self.uid)
        self.executor_sha256 = _executor_digest()

    def qualification(self) -> RunnerQualification | None:
        try:
            proof = _read_record(self.receipt)
            now = int(time.time())
            if (
                set(proof) != {"schema", "boot_id", "uid", "issued_at", "expires_at", "executor_sha256"}
                or proof["schema"] != RECEIPT_VERSION or proof["boot_id"] != _boot() or proof["uid"] != self.uid
                or type(proof["issued_at"]) is not int or type(proof["expires_at"]) is not int
                or not proof["issued_at"] <= now < proof["expires_at"] <= proof["issued_at"] + MAX_PROOF_AGE
                or proof["executor_sha256"] != self.executor_sha256 or _executor_digest() != self.executor_sha256
            ):
                return None
            _private_directory(self.receipt.parent)
            return RunnerQualification(proof["executor_sha256"], True, True, True, True, True, True, proof["expires_at"])
        except (OSError, ValueError, TypeError):
            return None

    def _scope(self, supervisor: str) -> str:
        if not RUN_ID.fullmatch(supervisor):
            raise ValueError("invalid plugin supervisor identity")
        identity = hashlib.sha256(os.fsencode(self.root) + b"\0" + supervisor.encode()).hexdigest()
        return f"apbx-plugin-{identity[:32]}.scope"

    def _scope_empty(self, scope: str) -> bool:
        # An absent child is evidence only with the exact delegated parent readable.
        (self.group_parent / "cgroup.controllers").read_text()
        try:
            rows = (self.group_parent / scope / "cgroup.events").read_text().splitlines()
        except FileNotFoundError:
            return not (self.group_parent / scope).exists()
        return "populated 0" in rows

    def _launch(
        self, kind: str, supervisor: str, request: bytes, limit: int, *args: str, probe: _Probe | None = None,
    ) -> WorkerResult:
        if type(limit) is not int or not 1 <= limit <= 30 or len(request) > MAX_DOCUMENT:
            raise ValueError("invalid plugin execution bounds")
        self.root.mkdir(mode=0o700, exist_ok=True)
        _private_directory(self.root)
        scope = self._scope(supervisor)
        if probe is not None:
            probe.stage = _Stage.SCOPE_PREFLIGHT
        if not self._scope_empty(scope) or (self.group_parent / scope).exists():
            raise ValueError("plugin scope is already present")
        boot = _boot()
        intent = self.root / f"{scope}.intent"
        launcher = self.root / f"{scope}.launcher"
        checked = self.root / f"{scope}.settled"
        if probe is not None:
            probe.stage = _Stage.INTENT
        _write_record(intent, {"boot_id": boot})
        runtime = f"/run/user/{self.uid}"
        command = [
            SYSTEMD_RUN, "--user", "--scope", "--quiet", "--slice=app.slice", f"--unit={scope}",
            f"--property=MemoryMax={MEMORY}", "--property=MemorySwapMax=0",
            f"--property=TasksMax={TASKS}", "--property=CPUQuota=50%",
            f"--property=RuntimeMaxSec={limit}s", "--property=TimeoutStopSec=1s",
            "--property=KillMode=control-group", "--property=SendSIGKILL=yes", "--",
            PYTHON, "-I", "-B", "-S", str(BOOTSTRAP), scope, kind, *args,
        ]
        deadline = time.monotonic() + limit
        # A fresh private request FD is the only input. No daemon environment,
        # terminal, state directory, token, or unexpected descriptors reach the scope.
        if probe is not None:
            probe.stage = _Stage.REQUEST
        request_fd = os.memfd_create("apbx-plugin-request", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
        with os.fdopen(request_fd, "w+b") as input_file:
            input_file.write(request)
            input_file.flush()
            fcntl.fcntl(request_fd, fcntl.F_ADD_SEALS,
                        fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
            input_file.seek(0)
            if probe is not None:
                probe.stage = _Stage.SPAWN
                probe.cleanup = "launch_unobserved"
            child = subprocess.Popen(
                command, stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=self.root, start_new_session=True, close_fds=True,
                env={"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": runtime,
                     "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"},
            )
            if probe is not None:
                probe.cleanup = "launcher_unproven"
                probe.stage = _Stage.LAUNCHER_WITNESS
            try:
                start = _process_start(child.pid)
                if start is not None:
                    if probe is not None:
                        probe.stage = _Stage.LAUNCHER_RECORD
                    _write_record(launcher, {"pid": child.pid, "start": start})
                    if probe is not None:
                        probe.witness = "recorded"
                # Observe a qualified scope's own timeout without first
                # terminating the launcher during this trusted probe.
                read_deadline = deadline + MAX_REAP_SECONDS if kind == "timeout" else deadline
                if probe is None:
                    status, result = _capture(child, read_deadline)
                else:
                    probe.stage = _Stage.CAPTURE_READ
                    status, result = _capture(child, read_deadline, probe)
                    probe.capture_result(status, result)
            except BaseException as exc:
                malformed_witness = (
                    probe is not None and probe.stage is _Stage.LAUNCHER_WITNESS and isinstance(exc, IndexError)
                )
                if probe is not None and (isinstance(exc, _PROBE_ERRORS) or malformed_witness):
                    probe.fail()
                try:
                    _reap_launcher(child, probe)
                except _PROBE_ERRORS:
                    if probe is None:
                        raise
                if malformed_witness:
                    raise probe.error() from None
                raise
            else:
                _reap_launcher(child, probe)
            reap_until = deadline + MAX_REAP_SECONDS
            if probe is not None:
                probe.stage = _Stage.SCOPE_READ
                probe.cleanup = "scope_empty_unproven"
            while not self._scope_empty(scope):
                if time.monotonic() >= reap_until:
                    if probe is not None:
                        probe.cleanup = "scope_deadline"
                        probe.fail(_Reason.DEADLINE)
                    return WorkerResult("protocol", None, None)
                time.sleep(0.05)
        if probe is not None:
            probe.stage = _Stage.SETTLED_RECORD
            probe.cleanup = "empty_scope_receipt_unproven"
        _write_record(checked, {"boot_id": boot})
        if probe is not None:
            probe.cleanup = "settled"
        return WorkerResult(status, result, f"scope-empty:{scope}")

    def execute(self, supervisor: str, wheel: Path, receipt: WheelReceipt,
                request: bytes, timeout_seconds: int) -> WorkerResult:
        if self.qualification() is None:
            raise ValueError("stock plugin runner qualification unavailable")
        raw = read_wheel(wheel)
        if receipt != inspect_wheel(raw, receipt.filename):
            raise ValueError("plugin wheel or entry point drift")
        # Mount an exclusive private copy of the reverified bytes. It remains
        # read-only inside the worker and survives only this call.
        self.root.mkdir(mode=0o700, exist_ok=True)
        _private_directory(self.root)
        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            staged = Path(scratch) / "artifact.whl"
            staged.write_bytes(raw)
            staged.chmod(0o400)
            return self._launch("wheel", supervisor, request, timeout_seconds, str(staged), receipt.entry_point)

    def reconcile(self, supervisor: str) -> str | None:
        scope = self._scope(supervisor)
        try:
            _private_directory(self.root)
            intent = _read_record(self.root / f"{scope}.intent")
            if intent != {"boot_id": _boot()}:
                return None
            if not self._scope_empty(scope):
                return None
            settled = self.root / f"{scope}.settled"
            if settled.exists():
                if _read_record(settled) != intent:
                    return None
            else:
                launch = _read_record(self.root / f"{scope}.launcher")
                pid, start = launch["pid"], launch["start"]
                if type(pid) is not int or type(start) is not int or pid <= 1 or start <= 0:
                    return None
                if _process_start(pid) == start or not self._scope_empty(scope):
                    return None
            return f"scope-empty:{scope}"
        except (OSError, ValueError, KeyError):
            # Intent without launcher evidence is ambiguous across a crash.
            return None

    def qualify_host(self) -> dict:
        """Run only trusted probes through the same scope and containment path."""
        probe = _Probe()
        try:
            if self.receipt.exists():
                raise ValueError("runner proof already exists")
            probe.stage = _Stage.IDENTITY
            before = _executor_digest(), _boot()
            self._qualify_probe(probe, "probe", 5)
            probe = _Probe(timed=True)
            self._qualify_probe(probe, "timeout", 2)
            probe.stage = _Stage.IDENTITY
            if before != (_executor_digest(), _boot()):
                probe.fail(_Reason.IDENTITY_CHANGED)
                raise probe.error()
            now = int(time.time())
            proof = {"schema": RECEIPT_VERSION, "boot_id": before[1], "uid": self.uid,
                     "issued_at": now, "expires_at": now + MAX_PROOF_AGE, "executor_sha256": before[0]}
            probe.stage = _Stage.PROOF
            _write_record(self.receipt, proof)
            return proof
        except ProbeQualificationError:
            raise
        except _PROBE_ERRORS:
            raise probe.error() from None

    def _qualify_probe(self, probe: _Probe, kind: str, limit: int) -> None:
        outcome = self._launch(kind, f"pbx-plugin-probe-{uuid.uuid4().hex}", b"", limit, probe=probe)
        if probe.first is None and not probe.accepts(outcome.status, outcome.result):
            probe.capture_result(outcome.status, outcome.result)
        if probe.first is None and not outcome.cleanup_receipt:
            probe.fail(_Reason.CLEANUP_UNPROVEN)
        if probe.first is not None:
            raise probe.error()
