"""Owner-added Git catalogs for reviewed wheels and data-only palettes."""

from __future__ import annotations

import base64
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Literal
from urllib.parse import urlsplit

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidWheelFilename, parse_wheel_filename

from .. import __version__
from ..persistence.connection import SQLiteConnectionFactory
from . import contracts
from .packages import MAX_WHEEL, inspect_wheel
from .repository import PluginConflict


Kind = Literal["plugin", "theme"]
HEX = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}")
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
PALETTE = frozenset(
    "primary secondary warning error success accent foreground background surface panel boost".split()
)
MAX_CATALOG = 96_000
MAX_ENTRIES = 32


def repository_url(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9.:@/_-]{1,200}", value):
        raise ValueError("Use an explicit HTTPS or SSH Git repository URL.")
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError as exc:
        raise ValueError("Invalid Git repository port.") from exc
    if (
        url.scheme not in {"https", "ssh"} or not url.hostname
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", url.hostname)
        or url.password or url.query or url.fragment or port == 0
        or (url.username is not None and (url.scheme != "ssh" or url.username != "git"))
        or not url.path.endswith(".git")
        or any(not part or part in {".", ".."} or part.startswith("-") for part in url.path[1:].split("/"))
    ):
        raise ValueError("Use an explicit HTTPS or SSH Git repository URL without credentials.")
    return value


def blob_path(value: str, suffix: str) -> str:
    if not isinstance(value, str) or len(value) > 220 or not value.endswith(suffix):
        raise ValueError(f"Expected a repository {suffix} path.")
    path = PurePosixPath(value)
    if (
        str(path) != value or path.is_absolute()
        or not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in path.parts)
    ):
        raise ValueError("Catalog entries require canonical repository file paths.")
    return value


def content_hash(value: bytes) -> str:
    return sha256(value).hexdigest()


class MissingCatalogHead(PluginConflict):
    """The Git server explicitly reported that its HEAD ref is unavailable."""


class GitSnapshot:
    """Fetch one explicit ref into an empty bare repo and read bounded Git blobs."""

    def __init__(self, root: Path, url: str, ref: str, *, expected: str | None = None):
        self.root = root
        self.environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(Path.home()),
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_SSH_COMMAND": (
                "/usr/bin/ssh -o BatchMode=yes -o StrictHostKeyChecking=yes "
                "-o ConnectTimeout=6 -o ForwardAgent=no -o ClearAllForwardings=yes "
                "-o PermitLocalCommand=no"
            ),
        }
        if "SSH_AUTH_SOCK" in os.environ:
            self.environment["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
        self.git("init", "--bare", "-q", "--template=")
        fetch = ("fetch", "--quiet", "--no-tags", "--depth=1", "--", repository_url(url))
        try:
            self.git(*fetch, ref)
        except MissingCatalogHead:
            self.git(*fetch, "refs/heads/main")
        self.commit = self.git("rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        if not COMMIT.fullmatch(self.commit) or (expected is not None and self.commit != expected):
            raise PluginConflict("The external tag no longer matches its reviewed commit.")

    def git(self, *args: str) -> bytes:
        try:
            result = subprocess.run(
                ["/usr/bin/git", "-c", "protocol.allow=never", "-c", "protocol.ssh.allow=always",
                 "-c", "protocol.https.allow=always", "-c", "http.followRedirects=false",
                 "-c", "transfer.fsckObjects=true", "-C", str(self.root), *args],
                env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=16, check=True,
            )
            return result.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            if (
                args[0] == "fetch" and args[-1] == "HEAD"
                and isinstance(exc, subprocess.CalledProcessError)
                and (exc.stderr or b"").strip() == b"fatal: couldn't find remote ref HEAD"
            ):
                raise MissingCatalogHead("Git server did not advertise a HEAD ref.") from exc
            raise PluginConflict("Git catalog fetch failed. Check the repository URL and its access.") from exc

    def blob(self, path: str, size_limit: int) -> bytes:
        row = self.git("ls-tree", "-z", self.commit, "--", path)
        if not re.fullmatch(rb"100(?:644|755) blob [0-9a-f]{40}\t" + re.escape(path.encode()) + rb"\x00", row):
            raise ValueError("Catalog paths must refer to regular Git blobs.")
        operand = f"{self.commit}:{path}"
        if not 0 < int(self.git("cat-file", "-s", operand)) <= size_limit:
            raise ValueError("Catalog file exceeds its size limit.")
        return self.git("cat-file", "blob", operand)


def _digest(value: object) -> str:
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise ValueError("Catalog entry requires a SHA-256 digest.")
    return value


def _entry(kind: Kind, entry: object, git: GitSnapshot) -> dict:
    keys = {"id", "name", "description"}
    if kind == "plugin":
        keys |= {"source", "wheel", "host"}
    else:
        keys |= {"file", "sha256"}
    optional = {"full_description", "icon"} if kind == "plugin" else set()
    out = dict(contracts.object_fields(entry, required=keys, optional=optional))
    if not isinstance(out["id"], str) or not IDENTIFIER.fullmatch(out["id"]):
        raise ValueError("Invalid catalog entry ID.")
    if not isinstance(out["name"], str) or not LABEL.fullmatch(out["name"]):
        raise ValueError("Invalid catalog display name.")
    contracts.text(out["description"], 240)
    if kind == "plugin":
        if "full_description" in out:
            description = out["full_description"]
            if not isinstance(description, str) or len(description) > 4000:
                raise ValueError("Invalid plugin full description.")
            contracts.text(description.replace("\n", " "), 4000)
        if "icon" in out:
            icon = contracts.object_fields(out["icon"], required={"file", "sha256"})
            filename = icon["file"]
            suffix = PurePosixPath(filename).suffix if isinstance(filename, str) else ""
            media = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}.get(suffix)
            if media is None:
                raise ValueError("Plugin icons must be PNG, JPEG or WebP files.")
            raw = git.blob(blob_path(filename, suffix), 65536)
            if content_hash(raw) != _digest(icon["sha256"]):
                raise PluginConflict("Plugin icon does not match the catalog digest.")
            out["icon_data"] = f"data:image/{media};base64," + base64.b64encode(raw).decode("ascii")
        source = contracts.object_fields(out["source"], required={"url", "tag", "commit"})
        repository_url(source["url"])
        if not isinstance(source["commit"], str) or not COMMIT.fullmatch(source["commit"]):
            raise ValueError("Plugin entries require an immutable source commit.")
        if not isinstance(source["tag"], str) or not TAG.fullmatch(source["tag"]) or ".." in source["tag"]:
            raise ValueError("Plugin entries require an approved Git tag.")
        wheel = contracts.object_fields(out["wheel"], required={"file", "sha256", "executor", "dependencies"})
        blob_path(wheel["file"], ".whl")
        try:
            out["version"] = str(parse_wheel_filename(PurePosixPath(wheel["file"]).name)[1])
        except InvalidWheelFilename as exc:
            raise ValueError("Invalid plugin wheel filename.") from exc
        for field in ("sha256", "executor", "dependencies"):
            _digest(wheel[field])
        try:
            spec = SpecifierSet(contracts.text(out["host"], 80))
        except InvalidSpecifier as exc:
            raise ValueError("Invalid Agent PBX compatibility range.") from exc
        out["compatible"] = spec.contains(__version__, prereleases=True)
    else:
        raw = git.blob(blob_path(out["file"], ".json"), 8_192)
        if content_hash(raw) != _digest(out["sha256"]):
            raise PluginConflict("Theme data does not match the catalog digest.")
        theme = contracts.object_fields(json.loads(raw), required={"dark", "palette"})
        palette = contracts.object_fields(theme["palette"], required=PALETTE)
        if type(theme["dark"]) is not bool or any(
            not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color)
            for color in palette.values()
        ):
            raise ValueError("Themes require an explicit dark flag and RGB palette colors.")
        out["theme"] = theme
    return out


class Catalogs:
    def __init__(self, database: Path):
        self.db = SQLiteConnectionFactory(database)
        self.lock = RLock()
        with self.db.managed() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS git_catalogs (
                    kind TEXT NOT NULL, url TEXT NOT NULL, commit_id TEXT,
                    entries TEXT NOT NULL DEFAULT '[]', error TEXT,
                    PRIMARY KEY(kind,url)
                );
                CREATE TABLE IF NOT EXISTS catalog_themes (
                    id TEXT PRIMARY KEY, catalog_url TEXT NOT NULL, commit_id TEXT NOT NULL,
                    entry TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS catalog_selected_theme (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    selected TEXT REFERENCES catalog_themes(id)
                );
            """)

    def list(self, kind: Kind) -> list[dict]:
        with self.db.managed() as db:
            return [dict(row) | {"entries": json.loads(row["entries"])} for row in db.execute(
                "SELECT url,commit_id,entries,error FROM git_catalogs WHERE kind=? ORDER BY url", (kind,),
            )]

    def refresh(self, kind: Kind, url: str, *, add=False) -> list[dict]:
        repository_url(url)
        with self.lock:
            if add:
                with self.db.managed() as db:
                    db.execute("INSERT OR IGNORE INTO git_catalogs(kind,url) VALUES (?,?)", (kind, url))
            elif not any(row["url"] == url for row in self.list(kind)):
                raise KeyError(url)
            try:
                with TemporaryDirectory(prefix="apbx-catalog-") as directory:
                    git = GitSnapshot(Path(directory), url, "HEAD")
                    manifest = contracts.object_fields(json.loads(git.blob("catalog.json", MAX_CATALOG)),
                                                       required={"schema", "entries"})
                    rows = manifest["entries"]
                    if manifest["schema"] != f"agent-pbx.{kind}-catalog/v1" or (
                        not isinstance(rows, list) or len(rows) > MAX_ENTRIES
                    ):
                        raise ValueError("Unknown catalog schema or too many entries.")
                    entries = [_entry(kind, row, git) for row in rows]
                    if len({row["id"] for row in entries}) != len(entries):
                        raise ValueError("Catalog contains duplicate entry IDs.")
                with self.db.managed() as db:
                    db.execute("UPDATE git_catalogs SET commit_id=?,entries=?,error=NULL WHERE kind=? AND url=?",
                               (git.commit, json.dumps(entries), kind, url))
            except (ValueError, PluginConflict) as exc:
                with self.db.managed() as db:
                    db.execute("UPDATE git_catalogs SET error=? WHERE kind=? AND url=?",
                               (str(exc)[:240], kind, url))
            return self.list(kind)

    def remove(self, kind: Kind, url: str) -> list[dict]:
        with self.lock, self.db.managed() as db:
            db.execute("DELETE FROM git_catalogs WHERE kind=? AND url=?", (kind, repository_url(url)))
        return self.list(kind)

    def entry(self, kind: Kind, url: str, commit: str, entry_id: str) -> dict:
        for row in self.list(kind):
            if row["url"] == url and row["commit_id"] == commit and not row["error"]:
                for entry in row["entries"]:
                    if entry["id"] == entry_id:
                        return entry
        raise PluginConflict("Refresh the catalog and review the current entry before installing.")

    def stage_plugin(self, service, url: str, commit: str, entry_id: str) -> dict:
        with self.lock:
            entry = self.entry("plugin", url, commit, entry_id)
            if not entry["compatible"]:
                raise PluginConflict("This package does not support the installed Agent PBX version.")
            source, wheel = entry["source"], entry["wheel"]
            with TemporaryDirectory(prefix="apbx-catalog-wheel-") as directory:
                root = Path(directory)
                git = GitSnapshot(root, source["url"], "refs/tags/" + source["tag"], expected=source["commit"])
                raw = git.blob(wheel["file"], MAX_WHEEL)
                if content_hash(raw) != wheel["sha256"]:
                    raise PluginConflict("Wheel bytes do not match the reviewed catalog.")
                filename = PurePosixPath(wheel["file"]).name
                receipt = inspect_wheel(raw, filename)
                if receipt.manifest["plugin_id"] != entry_id:
                    raise PluginConflict("The wheel has a different plugin identity.")
                package = root / filename
                package.write_bytes(raw)
                artifact = service.stage_wheel(package, {
                    "kind": "wheel", "origin": source["url"], "source_sha256": wheel["sha256"],
                    "executor_sha256": wheel["executor"], "dependency_sha256": wheel["dependencies"],
                    "commit": source["commit"],
                    "catalog": {"url": url, "commit": commit, "tag": source["tag"]},
                })
            return {
                "artifact": artifact,
                "capabilities": receipt.manifest["requested_capabilities"],
                "managed_capabilities": receipt.manifest.get("managed_agent", {}).get("capabilities", []),
                "version": receipt.version,
                "source": source,
                "wheel_sha256": receipt.wheel_sha256,
                "manifest": receipt.manifest,
            }

    def themes(self) -> dict:
        with self.db.managed() as db:
            selected = db.execute("SELECT selected FROM catalog_selected_theme WHERE singleton=1").fetchone()
            rows = db.execute("SELECT entry,catalog_url FROM catalog_themes ORDER BY id").fetchall()
            return {"active": selected[0] if selected else None,
                    "installed": [json.loads(row["entry"]) | {"catalog_url": row["catalog_url"]} for row in rows]}

    def install_theme(self, url: str, commit: str, entry_id: str) -> dict:
        with self.lock, self.db.managed() as db:
            entry = self.entry("theme", url, commit, entry_id)
            existing = db.execute("SELECT catalog_url,entry FROM catalog_themes WHERE id=?", (entry_id,)).fetchone()
            if existing and (existing["catalog_url"] != url or json.loads(existing["entry"]) != entry):
                raise PluginConflict("Uninstall the inactive theme before installing a different revision.")
            db.execute("INSERT OR IGNORE INTO catalog_themes VALUES (?,?,?,?)",
                       (entry_id, url, commit, json.dumps(entry)))
        return self.themes()

    def select_theme(self, entry_id: str | None) -> dict:
        with self.lock, self.db.managed() as db:
            if entry_id is not None and not db.execute("SELECT 1 FROM catalog_themes WHERE id=?", (entry_id,)).fetchone():
                raise KeyError(entry_id)
            db.execute("INSERT INTO catalog_selected_theme VALUES (1,?) ON CONFLICT(singleton) "
                       "DO UPDATE SET selected=excluded.selected", (entry_id,))
        return self.themes()

    def uninstall_theme(self, entry_id: str, expected: str) -> dict:
        with self.lock, self.db.managed() as db:
            if db.execute("SELECT 1 FROM catalog_selected_theme WHERE selected=?", (entry_id,)).fetchone():
                raise PluginConflict("Select a different theme before uninstalling the active theme.")
            row = db.execute("SELECT entry FROM catalog_themes WHERE id=?", (entry_id,)).fetchone()
            if row is None or json.loads(row["entry"])["sha256"] != expected:
                raise PluginConflict("The installed theme changed. Review uninstall again.")
            db.execute("DELETE FROM catalog_themes WHERE id=?", (entry_id,))
        return self.themes()
