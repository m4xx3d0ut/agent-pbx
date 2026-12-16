from __future__ import annotations

import base64
import configparser
import csv
import hashlib
import io
import os
import re
import stat
from dataclasses import asdict, dataclass
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from packaging.utils import canonicalize_name, parse_wheel_filename

from .contracts import ENTRY_POINT_GROUP, ContractError, decode, manifest

MAX_WHEEL = 8 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
ENTRY = re.compile(r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*):([A-Za-z_][A-Za-z0-9_]*)")


@dataclass(frozen=True)
class WheelReceipt:
    wheel_sha256: str
    distribution: str
    version: str
    entry_point: str
    manifest: dict
    filename: str

    def public(self) -> dict:
        return asdict(self)


def read_wheel(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as wire:
        if not stat.S_ISREG(os.fstat(wire.fileno()).st_mode):
            raise ContractError("wheel must be an ordinary file")
        raw = wire.read(MAX_WHEEL + 1)
    if len(raw) > MAX_WHEEL:
        raise ContractError("wheel exceeds the staging limit")
    return raw


def _members(wheel: ZipFile) -> set[str]:
    files = wheel.infolist()
    if len(files) > 256 or sum(item.file_size for item in files) > MAX_EXPANDED:
        raise ContractError("wheel expands beyond the staging limit")
    names = set()
    for item in files:
        name = item.filename
        parts = PurePosixPath(name).parts
        if (
            not parts or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in (".", "..")
                             for part in parts)
            or "/".join(parts) != name or name in names
            or item.is_dir() or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
            or not name.endswith((".py", ".json", ".txt", ".md", "/METADATA", "/WHEEL",
                                  "/RECORD", "/LICENSE"))
            or any(part.endswith(".data") for part in parts)
            or parts[0] in ("sitecustomize.py", "usercustomize.py")
        ):
            raise ContractError("unsupported or unsafe wheel member")
        names.add(name)
    return names


def _record(wheel: ZipFile, names: set[str], path: str) -> None:
    seen = set()
    for row in csv.reader(io.StringIO(wheel.read(path).decode("utf-8"))):
        if len(row) != 3 or row[0] not in names or row[0] in seen:
            raise ContractError("wheel RECORD does not match members")
        member, checksum, size = row
        seen.add(member)
        if member == path and not checksum and not size:
            continue
        raw = wheel.read(member)
        expected = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
        if checksum != f"sha256={expected}" or size != str(len(raw)):
            raise ContractError("wheel RECORD member verification failed")
    if seen != names:
        raise ContractError("wheel RECORD is incomplete")


def inspect_wheel(raw: bytes, filename: str) -> WheelReceipt:
    """Inspect the bounded wheel bytes without installing or importing them."""
    if len(raw) > MAX_WHEEL:
        raise ContractError("wheel exceeds the staging limit")
    try:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}\.whl", filename):
            raise ContractError("invalid wheel filename")
        name, version, _, tags = parse_wheel_filename(filename)
        if any(tag.abi != "none" or tag.platform != "any" for tag in tags):
            raise ContractError("only pure Python wheel artifacts are supported")
        with ZipFile(io.BytesIO(raw)) as wheel:
            names = _members(wheel)
            metadata_dirs = {n.split("/")[0] for n in names if n.split("/")[0].endswith(".dist-info")}
            if len(metadata_dirs) != 1:
                raise ContractError("wheel must contain one distribution")
            dist = metadata_dirs.pop()
            meta = BytesParser().parsebytes(wheel.read(f"{dist}/METADATA"))
            if (
                canonicalize_name(meta["Name"] or "") != name or meta["Version"] != str(version)
                or meta.get_all("Requires-Dist")
                or f"{name.replace('-', '_')}-{version}.dist-info" != dist
            ):
                raise ContractError("distribution identity mismatch or unreviewed runtime dependency")
            policy = BytesParser().parsebytes(wheel.read(f"{dist}/WHEEL"))
            if policy["Root-Is-Purelib"] != "true":
                raise ContractError("wheel must use purelib")
            _record(wheel, names, f"{dist}/RECORD")
            config = configparser.ConfigParser(interpolation=None)
            config.optionxform = str
            config.read_string(wheel.read(f"{dist}/entry_points.txt").decode("utf-8"))
            if config.defaults() or config.sections() != [ENTRY_POINT_GROUP]:
                raise ContractError("wheel must expose only the plugin entry point")
            entries = list(config.items(ENTRY_POINT_GROUP))
            if len(entries) != 1:
                raise ContractError("wheel must expose one plugin")
            plugin_id, target = entries[0]
            entry = ENTRY.fullmatch(target)
            if entry is None:
                raise ContractError("malformed plugin entry point")
            module, _ = entry.groups()
            module_path = module.replace(".", "/")
            package = module_path if f"{module_path}/__init__.py" in names else module_path.rpartition("/")[0]
            if not package or not {f"{package}/__init__.py", f"{package}/agent-pbx-plugin.json"} <= names:
                raise ContractError("entry module does not own an adjacent manifest")
            if f"{module_path}/__init__.py" not in names and f"{module_path}.py" not in names:
                raise ContractError("entry module is absent")
            declared = manifest(decode(wheel.read(f"{package}/agent-pbx-plugin.json"), maximum=16_384))
            if declared["plugin_id"] != plugin_id:
                raise ContractError("entry point and manifest IDs differ")
    except (BadZipFile, KeyError, OSError, UnicodeError, ValueError, configparser.Error) as exc:
        if isinstance(exc, ContractError):
            raise
        raise ContractError("invalid plugin wheel metadata") from exc
    return WheelReceipt(hashlib.sha256(raw).hexdigest(), name, str(version), target, declared, filename)
