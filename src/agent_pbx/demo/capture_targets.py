"""Read exact tmux surfaces without attaching a client or touching terminal input."""

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
from time import monotonic

from ..agent_messaging import session_id
from ..runtime_tmux import process_start_ticks, resolve_runtime_tmux_server


PANE = re.compile(r"%[0-9]+")
WINDOW = re.compile(r"@[0-9]+")
FORMAT = "#{pane_id}|#{window_id}|#{pane_pid}|#{pane_width}|#{pane_height}|#{pane_left}|#{pane_top}"


@dataclass(frozen=True)
class Pane:
    pane: str
    window: str
    pid: int
    ticks: int
    cols: int
    rows: int
    left: int
    top: int


def tmux_read(binary, socket, *args):
    deadline = monotonic() + 3
    data = bytearray()
    with subprocess.Popen([binary, "-S", socket, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    if not selector.select(max(0, deadline - monotonic())):
                        raise ValueError("The tmux capture read timed out.")
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > 2 * 1024 * 1024:
                        raise ValueError("The terminal capture read budget was exhausted.")
            if process.wait(timeout=max(0, deadline - monotonic())):
                raise ValueError("The capture target is unavailable.")
        finally:
            if process.poll() is None:
                process.kill()
    return data.decode("utf-8", errors="replace")


def panes(binary, socket, *target):
    data = tmux_read(binary, socket, "list-panes", *target, "-F", FORMAT)
    result = []
    for row in data.splitlines():
        pane, window, *values = row.split("|")
        pid, cols, rows, left, top = map(int, values)
        ticks = process_start_ticks(pid)
        if ticks is None or not PANE.fullmatch(pane) or not WINDOW.fullmatch(window):
            raise ValueError("The terminal pane identity is unavailable.")
        result.append(Pane(pane, window, pid, ticks, cols, rows, left, top))
    return result


def socket_pin(path):
    path = Path(path)
    info = path.lstat()
    if (not path.is_absolute() or path.resolve() != path or not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.geteuid()):
        raise ValueError("The approved tmux socket has changed.")
    return [info.st_dev, info.st_ino]


class CaptureTargets:
    def __init__(self, store, profile):
        self.store = store
        self.profile = profile

    def actor_current(self, identity):
        actor = self.store.get_agent(identity.agent_id)
        return bool(actor and actor["pbx_active"] and identity.agent_type == actor["agent_type"]
                    and identity.session_id == session_id(actor))

    def outer(self):
        path = self.profile.outer_socket
        socket_pin(path)
        return self.profile.outer_tmux, path

    def target(self, identity, target, selector):
        if not self.actor_current(identity):
            raise ValueError("The current managed thread is unavailable.")
        if target == "browser":
            if not self.profile.may_request_browser(identity.agent_id):
                raise ValueError("Browser capture requires a protected profile enrollment.")
            return {"browser": selector}

        if target in {"self", "managed-pane"}:
            if target == "managed-pane" and identity.agent_id != self.profile.director:
                raise ValueError("Other panes are restricted to the protected demo director.")
            entity = identity.agent_id if target == "self" else selector
            row = self.store.get_tmux_runtime_mapping(entity)
            subject = self.store.get_agent(entity)
            thread = identity.session_id if target == "self" else (session_id(subject) if subject else None)
            server = resolve_runtime_tmux_server("dedicated")
            if (not row or not thread or row["state"] != "ready" or row["server_mode"] != "dedicated"
                    or row["codex_session_id"] != thread
                    or row["socket_path"] != server.socket_path or row["server_id"] != server.server_id):
                raise ValueError("Capture requires the caller's current dedicated managed pane.")
            binary, socket = server.command_prefix[0], server.socket_path
            selected = [pane for pane in panes(binary, socket, "-a") if pane.pane == row["pane_id"]]
            if (len(selected) != 1 or selected[0].pid != row["pane_pid"]
                    or selected[0].ticks != row["process_start_ticks"]):
                raise ValueError("The managed pane process has changed.")
        else:
            if identity.agent_id != self.profile.director:
                raise ValueError("Other panes are restricted to the protected demo director.")
            binary, socket = self.outer()
            pattern = PANE if target == "outer-pane" else WINDOW
            if not pattern.fullmatch(selector):
                raise ValueError("Select an exact outer pane or window ID from the capture catalog.")
            visible = panes(binary, socket, "-a" if target == "outer-pane" else "-t",
                            *(() if target == "outer-pane" else (selector,)))
            selected = [pane for pane in visible if getattr(pane, "pane" if target == "outer-pane" else "window") == selector]
        if not selected or len(selected) > 12:
            raise ValueError("The selected terminal surface is not available.")
        return {"binary": binary, "socket": socket, "pin": socket_pin(socket),
                **({"thread": thread} if target in {"self", "managed-pane"} else {}),
                "panes": [asdict(pane) for pane in sorted(selected, key=lambda p: (p.top, p.left))]}


def read_frames(target, history, styled):
    binary, socket = target["binary"], target["socket"]
    result = []
    for pane in target["panes"]:
        args = ["capture-pane", "-p"]
        if styled:
            args.append("-e")
        if history:
            args += ["-S", "-"]
        rows = tmux_read(binary, socket, *args, "-t", pane["pane"]).removesuffix("\n").split("\n")
        result.append(pane | {"lines": rows})
    return result
