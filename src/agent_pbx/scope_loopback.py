"""Owner-configured, exact loopback reads for the local permission broker."""

from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import ip_address
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any


OPERATION_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
JSON_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
PATH = re.compile(r"/[A-Za-z0-9._~/-]{0,255}")
MAX_PROFILE = 64 * 1024
MAX_BODY = 16 * 1024
TIMEOUT = 3.0


@dataclass(frozen=True)
class LoopbackRead:
    scheme: str
    host: str
    port: int
    path: str
    fields: tuple[str, ...]

    def scope(self) -> dict[str, Any]:
        return {
            "provider": "loopback_http",
            "target": {
                "scheme": self.scheme,
                "host": self.host,
                "port": self.port,
                "method": "GET",
                "path": self.path,
                "fields": list(self.fields),
            },
        }

    def read(self) -> dict[str, Any]:
        connect = HTTPSConnection if self.scheme == "https" else HTTPConnection
        conn = connect(self.host, self.port, timeout=TIMEOUT)
        try:
            conn.request("GET", self.path, headers={"Accept": "application/json"})
            response = conn.getresponse()
            result: dict[str, Any] = {
                "status_code": response.status,
                "observed_at": datetime.now(timezone.utc).isoformat(),
            }
            if 200 <= response.status < 300 and self.fields:
                media_type = response.headers.get_content_type()
                if media_type != "application/json":
                    raise ValueError("Loopback read expected a JSON response")
                raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise ValueError("Loopback response exceeds the JSON read limit")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("Loopback read expected a JSON object")
                result["fields"] = {
                    key: value
                    for key in self.fields
                    if key in payload and allowed_scalar(value := payload[key])
                }
            return result
        except (OSError, HTTPException) as exc:
            raise RuntimeError("Approved loopback read failed") from exc
        finally:
            conn.close()


def allowed_scalar(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= 256 and all(character.isprintable() for character in value)
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, (bool, int))


def parse_read(data: Any) -> LoopbackRead:
    if not isinstance(data, dict) or set(data) != {
        "scheme",
        "host",
        "port",
        "path",
        "fields",
    }:
        raise ValueError(
            "A loopback operation requires scheme, host, port, path and fields"
        )
    scheme, host, port, path, fields = (
        data[key] for key in ("scheme", "host", "port", "path", "fields")
    )
    if not isinstance(scheme, str) or scheme not in {"http", "https"}:
        raise ValueError("Loopback scheme must be http or https")
    if not isinstance(host, str) or "%" in host or not ip_address(host).is_loopback:
        raise ValueError("Loopback host must be a literal loopback address")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid loopback port")
    if (
        not isinstance(path, str)
        or not PATH.fullmatch(path)
        or "//" in path
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError(
            "Loopback path must be an exact absolute route without a query"
        )
    if (
        not isinstance(fields, list)
        or len(fields) > 16
        or any(
            not isinstance(key, str) or not JSON_FIELD.fullmatch(key) for key in fields
        )
        or len(set(fields)) != len(fields)
    ):
        raise ValueError("Loopback fields must be distinct top-level JSON names")
    return LoopbackRead(
        scheme, str(ip_address(host)), port, path, tuple(sorted(fields))
    )


def read_owner_scope_profile(path: str) -> Any:
    if not Path(path).is_absolute():
        raise ValueError("Scope loopback profile requires an absolute owner path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as profile:
        identity = os.fstat(profile.fileno())
        if (
            not stat.S_ISREG(identity.st_mode)
            or identity.st_uid != os.geteuid()
            or identity.st_mode & 0o077
        ):
            raise ValueError(
                "Scope loopback profile must be an owner-only regular file"
            )
        raw = profile.read(MAX_PROFILE + 1)
    if len(raw) > MAX_PROFILE:
        raise ValueError("Scope loopback profile exceeds the read limit")
    return json.loads(raw)


def configured_loopback_reads() -> dict[str, LoopbackRead]:
    path = os.getenv("AGENT_PBX_SCOPE_LOOPBACK_PROFILE", "").strip()
    if not path:
        return {}
    data = read_owner_scope_profile(path)
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "operations"}
        or type(data["version"]) is not int
        or data["version"] != 1
    ):
        raise ValueError("Expected a version 1 scope loopback profile")
    operations = data["operations"]
    if (
        not isinstance(operations, dict)
        or len(operations) > 64
        or any(not OPERATION_NAME.fullmatch(name) for name in operations)
    ):
        raise ValueError("Invalid scope loopback operation catalogue")
    return {name: parse_read(target) for name, target in operations.items()}
