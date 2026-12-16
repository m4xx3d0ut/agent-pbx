"""Owner-selected host execution operations for an opted-in local broker."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
from time import monotonic
from typing import Any

from .scope_loopback import OPERATION_NAME, read_owner_scope_profile


OUTPUT_MAX = 16 * 1024
RUN_SECONDS = 60


@dataclass(frozen=True)
class HostOperation:
    roots: tuple[Path, ...]
    # None is an explicit owner policy allowing any native executable.
    executables: tuple[Path, ...] | None
    requesters: frozenset[str] | None = None

    def allows(self, agent_id: str) -> bool:
        return self.requesters is None or agent_id in self.requesters

    def scope(self) -> dict[str, Any]:
        return {
            "provider": "host_exec",
            "target": {
                "working_roots": [str(root) for root in self.roots],
                "executables": (
                    "any" if self.executables is None
                    else [str(executable) for executable in self.executables]
                ),
                "principal_uid": os.geteuid(),
            },
        }

    def invocation(self, argv: list[str], cwd: str) -> dict[str, Any]:
        if (
            not isinstance(argv, list) or not argv or len(argv) > 64
            or any(not isinstance(arg, str) or "\0" in arg or len(arg) > 4096 for arg in argv)
        ):
            raise ValueError("Host execution requires a bounded argument list")
        executable = canonical_path(argv[0])
        root = canonical_path(cwd)
        if not root.is_dir() or not any(root.is_relative_to(parent) for parent in self.roots):
            raise ValueError("Host working directory is outside the owner scope")
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("Requested host executable is unavailable")
        if self.executables is not None and executable not in self.executables:
            raise ValueError("Host executable is outside the owner scope")
        return {"argv": [str(executable), *argv[1:]], "cwd": str(root)}

    def execute(self, invocation: dict[str, Any]) -> dict[str, Any]:
        checked = self.invocation(invocation["argv"], invocation["cwd"])
        if checked != invocation:
            raise ValueError("The approved host invocation changed")
        environment = {
            name: value for name in ("HOME", "PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR")
            if (value := os.getenv(name)) is not None
        }
        with subprocess.Popen(
            checked["argv"], cwd=checked["cwd"], env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as process:
            output = bytearray()
            deadline = monotonic() + RUN_SECONDS
            try:
                with selectors.DefaultSelector() as selector:
                    assert process.stdout is not None
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        if not selector.select(max(0, deadline - monotonic())):
                            raise RuntimeError("Approved host process timed out")
                        data = os.read(process.stdout.fileno(), 4096)
                        if not data:
                            break
                        output.extend(data)
                        if len(output) > OUTPUT_MAX:
                            raise RuntimeError("Approved host process exceeded its output limit")
                code = process.wait(timeout=max(0, deadline - monotonic()))
            except BaseException as exc:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise RuntimeError("Approved host process timed out") from None
                raise
        return {"exit_code": code, "output": output.decode("utf-8", errors="replace")}


def canonical_path(value: str) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("Host scope requires an absolute path")
    return Path(value).resolve(strict=True)


def configured_host_operations() -> dict[str, HostOperation]:
    path = os.getenv("AGENT_PBX_SCOPE_HOST_PROFILE", "").strip()
    if not path:
        return {}
    document = read_owner_scope_profile(path)
    if (
        not isinstance(document, dict) or set(document) != {"version", "operations"}
        or type(document["version"]) is not int or document["version"] != 1
        or not isinstance(document["operations"], dict) or len(document["operations"]) > 64
    ):
        raise ValueError("Expected a version 1 host operation profile")
    result = {}
    for name, data in document["operations"].items():
        if (
            not OPERATION_NAME.fullmatch(name) or not isinstance(data, dict)
            or not {"working_roots", "executables"} <= data.keys()
            or data.keys() - {"working_roots", "executables", "requesters"}
            or not isinstance(data["working_roots"], list) or not data["working_roots"]
            or not (data["executables"] == "any" or isinstance(data["executables"], list))
        ):
            raise ValueError("Invalid owner host operation")
        roots = tuple(sorted({canonical_path(value) for value in data["working_roots"]}))
        if any(not root.is_dir() for root in roots):
            raise ValueError("Host working root must be a directory")
        executables = (
            None if data["executables"] == "any"
            else tuple(sorted({canonical_path(value) for value in data["executables"]}))
        )
        requesters = data.get("requesters")
        if "requesters" in data and (
            not isinstance(requesters, list) or len(requesters) > 128
            or any(not isinstance(agent, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", agent)
                   for agent in requesters)
        ):
            raise ValueError("Invalid host operation requester list")
        result[name] = HostOperation(roots, executables, None if requesters is None else frozenset(requesters))
    return result
