"""Read fixture admission inputs from the invoking principal and namespace."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess


def pinned_artifact(value: str) -> tuple[Path, str]:
    path, sep, digest = value.rpartition("=")
    if not sep or not path or not re.fullmatch("[0-9a-f]{64}", digest):
        raise argparse.ArgumentTypeError("expected PATH=SHA256")
    return Path(path), digest


def read_artifact(path: Path) -> str | None:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            digest = hashlib.sha256()
            for block in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(block)
            return digest.hexdigest()
    except OSError:
        return None


def has_user_manager() -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "-p", "Version", "--value"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", type=int, required=True, help="expected fixture effective UID")
    parser.add_argument("--artifact", type=pinned_artifact, action="append", required=True)
    parser.add_argument("--mount", type=Path, action="append", default=[])
    parser.add_argument("--device", type=Path, action="append", default=[])
    parser.add_argument("--user-manager", action="store_true")
    parser.add_argument("--mount-namespace")
    parser.add_argument("--network-namespace")
    args = parser.parse_args()
    mount_ns = os.readlink("/proc/self/ns/mnt")
    net_ns = os.readlink("/proc/self/ns/net")
    evidence = {"euid": os.geteuid(), "mount_namespace": mount_ns, "network_namespace": net_ns}
    first = None
    if os.geteuid() != args.uid:
        first = "effective_uid"
    elif args.mount_namespace and args.mount_namespace != mount_ns:
        first = "mount_namespace"
    elif args.network_namespace and args.network_namespace != net_ns:
        first = "network_namespace"
    elif args.user_manager and not has_user_manager():
        first = "user_service_manager"
    elif missing := next((path for path in args.mount if not path.is_mount()), None):
        first = f"mount:{missing}"
    elif missing := next((path for path in args.device if not path.is_char_device()), None):
        first = f"device:{missing}"
    verified = []
    if first is None:
        for path, expected in args.artifact:
            if read_artifact(path) != expected:
                first = f"artifact:{path}"
                break
            verified.append({"path": str(path), "sha256": expected})
    print(json.dumps({**evidence, "admission_inputs_match": first is None,
                      "first_missing_operand": first, "verified_artifacts": verified}))
    return 0 if first is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
