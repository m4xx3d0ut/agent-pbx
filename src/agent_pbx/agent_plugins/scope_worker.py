"""Fixed stock scope bootstraps. This module never imports plugin code on the host."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from textwrap import indent

PYTHON = "/usr/bin/python3"
BWRAP = "/usr/bin/bwrap"
SYSTEMD_RUN = "/usr/bin/systemd-run"
MEMORY = 128 * 1024 * 1024
TASKS = 16
CPU = "50000 100000"
CGROUP_ROOT = Path("/sys/fs/cgroup")

BOOTSTRAP_ENTERED = b"apbx-probe-bootstrap-v1\n"
CGROUP_VERIFIED = b"apbx-probe-cgroup-ok-v1\n"
CGROUP_REFUSED = b"apbx-probe-cgroup-refused-v1\n"
SANDBOX_EXEC_REFUSED = b"apbx-probe-sandbox-exec-refused-v1\n"
INNER_ENTERED = b"apbx-probe-inner-v1\n"
INNER_REFUSED = b"apbx-probe-inner-refused-v1\n"
ISOLATION_OK = b"apbx-plugin-isolation-ok\n"
TIMED_ARMED = b"apbx-plugin-timeout-armed\n"


def _emit(marker: bytes) -> str:
    return f"print({marker.decode().rstrip()!r}, flush=True)\n"


# The program runs only after the kernel cgroup and Bubblewrap admission.
WORKER = r"""
import importlib.util
import json
import os
import sys

request = json.load(sys.stdin)
wire = os.dup(1)
os.set_inheritable(wire, False)
with open('/dev/null', 'wb') as sink:
    os.dup2(sink.fileno(), 1)
    os.dup2(sink.fileno(), 2)
sys.path.insert(0, '/artifact.whl')
module, attribute = sys.argv[1].split(':')
top = module.split('.')[0]
spec = importlib.util.find_spec(top)
if spec is None or not (spec.origin or '').startswith('/artifact.whl/'):
    raise SystemExit(70)
target = __import__(module, fromlist=[attribute])
if not (target.__spec__.origin or '').startswith('/artifact.whl/'):
    raise SystemExit(70)
result = getattr(target, attribute)(request)
with os.fdopen(wire, 'w', encoding='utf-8') as output:
    json.dump(result, output, allow_nan=False, separators=(',', ':'))
"""

PROBE_CHECKS = r"""
import errno
import os
import socket

assert set(os.environ) <= {'HOME', 'TMPDIR', 'LC_CTYPE', 'PWD'}
assert os.environ['HOME'] == '/home' and os.environ['TMPDIR'] == '/scratch'
# Bubblewrap synthesizes PWD after changing to the fixed sandbox directory.
assert os.environ.get('PWD', '/scratch') == '/scratch'
assert socket.if_nameindex() == [(1, 'lo')]
try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(('192.0.2.1', 9))
except OSError as error:
    assert error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH)
else:
    raise RuntimeError('network route available')
assert not os.listdir('/home') and not os.path.exists('/run') and not os.path.exists('/etc')
with open('/scratch/probe', 'xb') as file:
    file.write(b'isolation-probe')
assert os.statvfs('/home').f_flag & os.ST_RDONLY
assert os.statvfs('/usr').f_flag & os.ST_RDONLY
"""

PROBE = (
    _emit(INNER_ENTERED) + "try:\n" + indent(PROBE_CHECKS.lstrip(), "    ")
    + "except (AssertionError, ImportError, KeyError, OSError, RuntimeError):\n"
    + indent(_emit(INNER_REFUSED) + "raise SystemExit(72)\n", "    ")
    + _emit(ISOLATION_OK)
)
TIMED_PROBE = _emit(INNER_ENTERED) + "import time\n" + _emit(TIMED_ARMED) + "time.sleep(120)\n"


def cgroup_parent(uid: int) -> Path:
    return CGROUP_ROOT / f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice"


def _require_scope(group: Path) -> None:
    expected = str(group.relative_to(CGROUP_ROOT))
    if Path("/proc/self/cgroup").read_text().strip() != f"0::/{expected}":
        raise ValueError("plugin scope membership mismatch")
    for name, limit in (
        ("memory.max", str(MEMORY)), ("memory.swap.max", "0"),
        ("pids.max", str(TASKS)), ("cpu.max", CPU),
    ):
        if (group / name).read_text().strip() != limit:
            raise ValueError("plugin scope limits are unavailable")


def _sandbox(kind: str, args: list[str]) -> list[str]:
    command = [
        BWRAP, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-net",
        "--unshare-uts", "--unshare-cgroup", "--die-with-parent", "--new-session",
        "--clearenv", "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--remount-ro", "/proc", "--dev", "/dev",
        "--dir", "/home", "--tmpfs", "/scratch", "--setenv", "HOME", "/home",
        "--setenv", "TMPDIR", "/scratch", "--chdir", "/scratch",
    ]
    if kind == "wheel":
        wheel, entry = args
        command += ["--ro-bind", wheel, "/artifact.whl"]
        interpreter = [WORKER, entry]
    elif kind == "probe":
        interpreter = [PROBE]
    elif kind == "timeout":
        interpreter = [TIMED_PROBE]
    else:
        raise ValueError("unknown plugin scope operation")
    return command + ["--remount-ro", "/", "--", PYTHON, "-I", "-B", "-S", "-c", *interpreter]


def main() -> None:
    # The only caller is the stock supervisor with an exact private scope name.
    name, kind, *args = sys.argv[1:]
    group = cgroup_parent(os.getuid()) / name
    if kind == "wheel":
        _require_scope(group)
        command = _sandbox(kind, args)
        os.execve(command[0], command, {})
        return
    os.write(1, BOOTSTRAP_ENTERED)
    try:
        _require_scope(group)
    except (OSError, ValueError):
        os.write(1, CGROUP_REFUSED)
        raise SystemExit(71) from None
    os.write(1, CGROUP_VERIFIED)
    command = _sandbox(kind, args)
    try:
        os.execve(command[0], command, {})
    except OSError:
        os.write(1, SANDBOX_EXEC_REFUSED)
        raise SystemExit(71) from None


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError):
        raise SystemExit(71) from None
