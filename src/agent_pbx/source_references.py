"""Owner-local verified checkouts of public Agent PBX source and wiki."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .wiki_publish import WIKI_DEFAULT_REPOSITORY_URL, WIKI_STAGE_API_VERSION


SOURCE = WIKI_DEFAULT_REPOSITORY_URL + ".git"
WIKI = WIKI_DEFAULT_REPOSITORY_URL + ".wiki.git"
RECEIPT = "references.json"
RELEASE = re.compile(r"v[0-9]+(?:\.[0-9]+){2}(?:[a-zA-Z0-9.-]*)")
COMMIT = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class References:
    release: str
    source_commit: str
    wiki_commit: str
    wiki_match: str
    wiki_manifest_sha256: str | None


def _git(path: Path, *arguments: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="https")
    try:
        process = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false",
             "-c", "credential.helper=", "-c", "core.fsmonitor=false", "-C", str(path), *arguments],
            env=env, capture_output=True, text=True, timeout=90, check=True,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("The public Git operation timed out.") from error
    except subprocess.CalledProcessError as error:
        raise ValueError(f"The public Git operation {arguments[0]} was refused or failed.") from error
    return process.stdout.strip()


def _clone(root: Path, name: str, origin: str, commit: str, tag: str | None = None) -> None:
    target = root / name
    _git(root, "clone", "--quiet", "--no-checkout", "--", origin, str(target))
    if tag and _git(target, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}") != commit:
        raise ValueError("The official release tag differs from the reviewed source commit.")
    if _git(target, "rev-parse", "--verify", f"{commit}^{{commit}}") != commit:
        raise ValueError(f"The reviewed {name} object is unavailable.")
    _git(target, "checkout", "--quiet", "--detach", commit)


def _wiki_digest(root: Path, release: str, manifest: Path | None) -> str | None:
    if manifest is None:
        return None
    data = manifest.read_bytes()
    record = json.loads(data)
    if (record.get("api_version"), record.get("repository_url"), record.get("revision")) != (
        WIKI_STAGE_API_VERSION, WIKI_DEFAULT_REPOSITORY_URL, release,
    ):
        raise ValueError("The wiki stage manifest does not match the official release.")
    checksums = record.get("checksums")
    if not isinstance(checksums, dict) or not checksums:
        raise ValueError("The wiki stage has no page inventory.")
    for name, expected in checksums.items():
        if not re.fullmatch(r"[\w.-]+\.md", name) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError("The wiki stage contains an invalid page fingerprint.")
        page = root / name
        if page.is_symlink() or not page.is_file() or sha256(page.read_bytes()).hexdigest() != expected:
            raise ValueError(f"The wiki checkout differs on reviewed page {name}.")
    return sha256(data).hexdigest()


def _require_clean(root: Path, refs: References) -> None:
    for name, origin, commit in (("source", SOURCE, refs.source_commit), ("wiki", WIKI, refs.wiki_commit)):
        checkout = root / name
        if checkout.is_symlink() or _git(checkout, "remote", "get-url", "origin") != origin:
            raise ValueError(f"The {name} checkout origin changed.")
        if _git(checkout, "rev-parse", "HEAD") != commit or _git(checkout, "status", "--porcelain"):
            raise ValueError(f"The {name} checkout commit or worktree changed.")


def read(root: Path) -> References:
    if any(path.is_symlink() for path in (root, root / RECEIPT, root / "wiki-stage.json")):
        raise ValueError("Use a real local reference directory.")
    refs = References(**json.loads((root / RECEIPT).read_text(encoding="utf-8")))
    _require_clean(root, refs)
    if refs.wiki_manifest_sha256:
        if _wiki_digest(root / "wiki", refs.release, root / "wiki-stage.json") != refs.wiki_manifest_sha256:
            raise ValueError("The stored wiki stage fingerprint changed.")
    return refs


def initialize(root: Path, release: str, source_commit: str, wiki_commit: str, manifest: Path | None = None) -> References:
    if not RELEASE.fullmatch(release) or not COMMIT.fullmatch(source_commit) or not COMMIT.fullmatch(wiki_commit):
        raise ValueError("Supply the reviewed release tag and two full lowercase Git commit IDs.")
    root = root.absolute()
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.exists() or root.is_symlink():
        prior = read(root)
        if (prior.release, prior.source_commit, prior.wiki_commit) == (release, source_commit, wiki_commit):
            if manifest is None or sha256(manifest.read_bytes()).hexdigest() == prior.wiki_manifest_sha256:
                return prior
        raise ValueError("The destination already contains different source or wiki references.")
    with tempfile.TemporaryDirectory(prefix=".apbx-references-", dir=root.parent) as scratch:
        staged = Path(scratch) / "snapshot"
        staged.mkdir(mode=0o700)
        _clone(staged, "source", SOURCE, source_commit, release)
        _clone(staged, "wiki", WIKI, wiki_commit)
        frozen = None
        if manifest is not None:
            frozen = staged / "wiki-stage.json"
            frozen.write_bytes(manifest.read_bytes())
        digest = _wiki_digest(staged / "wiki", release, frozen)
        refs = References(release, source_commit, wiki_commit, "release-matched" if digest else "supplemental", digest)
        _require_clean(staged, refs)
        (staged / RECEIPT).write_text(json.dumps(asdict(refs), indent=2) + "\n", encoding="utf-8")
        staged.rename(root)
    return refs


def add_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser("references", help="Initialize or verify version-pinned source and wiki checkouts.")
    modes = command.add_subparsers(dest="references_command", required=True)
    for mode in ("init", "status"):
        parser = modes.add_parser(mode)
        parser.add_argument("--directory", type=Path, required=True)
        if mode == "init":
            parser.add_argument("--release", required=True)
            parser.add_argument("--source-commit", required=True)
            parser.add_argument("--wiki-commit", required=True)
            parser.add_argument("--wiki-stage-manifest", type=Path)


def run(args: argparse.Namespace) -> int:
    if args.references_command == "status":
        refs = read(args.directory)
    else:
        refs = initialize(args.directory, args.release, args.source_commit, args.wiki_commit, args.wiki_stage_manifest)
    print(json.dumps(asdict(refs), indent=2))
    return 0
