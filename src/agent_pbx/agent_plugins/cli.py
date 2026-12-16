from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import subprocess
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from .contracts import ContractError, decode
from .packages import inspect_wheel, read_wheel


def register_parser(subcommands) -> None:
    packages = subcommands.add_parser("plugins", help="Review local agent plugin packages.")
    agents = subcommands.add_parser("plugin-agents", help="Configure daemon-scheduled Plugin instances.")
    for parser in (packages, agents):
        parser.add_argument("--server", default="http://127.0.0.1:8765")
    package = packages.add_subparsers(dest="plugin_action", required=True)
    instance = agents.add_subparsers(dest="plugin_action", required=True)
    stage = package.add_parser("install")
    stage.add_argument("--source", required=True)
    stage.add_argument("--origin", required=True)
    stage.add_argument("--reviewed-source-sha256")
    stage.add_argument("--executor-sha256", required=True)
    stage.add_argument("--dependency-sha256", required=True)
    package.add_parser("inspect").add_argument("plugin", nargs="?")
    package.add_parser("doctor")
    qualify = package.add_parser("qualify-runner", help="Qualify the stock runner with private host probes.")
    qualify.add_argument("--receipt", type=Path, required=True)
    qualify.add_argument("--scratch", type=Path, required=True)
    for operation in ("activate", "rollback"):
        command = package.add_parser(operation)
        command.add_argument("plugin")
        command.add_argument("--digest", required=True)
        command.add_argument("--expected")
        command.add_argument("--review-capability", action="append", default=[])
    instance.add_parser("list")
    configure = instance.add_parser("create")
    configure.add_argument("--id", required=True)
    configure.add_argument("--plugin", required=True)
    configure.add_argument("--project", required=True)
    configure.add_argument("--config", type=Path, required=True)
    grant = instance.add_parser("grant")
    grant.add_argument("id")
    grant.add_argument("--project", required=True)
    grant.add_argument("--digest", required=True)
    grant.add_argument("--provider", action="append", default=[])
    for action in ("pause", "resume", "history", "run-now"):
        command = instance.add_parser(action)
        command.add_argument("id")
        if action == "run-now":
            command.add_argument("--request-id")
    schedule = instance.add_parser("schedule")
    schedule.add_argument("id")
    schedule.add_argument("--cron", required=True)
    schedule.add_argument("--timezone", default="UTC")
    schedule.add_argument("--preview", action="store_true")


def _request(args: argparse.Namespace) -> tuple[str, str, dict | None]:
    action = args.plugin_action
    if args.command == "plugins":
        if action == "install":
            if not args.source.endswith(".whl") or args.source.startswith("git+"):
                if not args.reviewed_source_sha256:
                    raise ContractError("source staging requires a reviewed exact source SHA-256")
                return "POST", "/v1/plugins/stage-source", {
                    "source": args.source, "origin": args.origin,
                    "reviewed_source_sha256": args.reviewed_source_sha256,
                    "executor_sha256": args.executor_sha256,
                    "dependency_sha256": args.dependency_sha256,
                }
            path = Path(args.source).expanduser()
            raw = read_wheel(path)
            inspect_wheel(raw, path.name)
            return "POST", "/v1/plugins/stage", {
                "filename": path.name, "wheel": base64.b64encode(raw).decode(),
                "provenance": {
                    "kind": "wheel", "origin": args.origin, "source_sha256": hashlib.sha256(raw).hexdigest(),
                    "executor_sha256": args.executor_sha256, "dependency_sha256": args.dependency_sha256,
                },
            }
        if action in ("activate", "rollback"):
            return "POST", "/v1/plugins/activate", {
                "plugin_id": args.plugin, "artifact": args.digest, "expected": args.expected,
                "reviewed_capabilities": args.review_capability,
            }
        return "GET", "/v1/plugins/health" if action == "doctor" else "/v1/plugins", None
    root = "/v1/plugin-agents"
    if action == "list":
        return "GET", root, None
    instance = f"{root}/{quote(args.id, safe='')}"
    if action == "create":
        with args.config.open("rb") as handle:
            config = decode(handle.read(16_385), maximum=16_384)
        return "POST", root, {
            "instance_id": args.id, "plugin_id": args.plugin,
            "project": args.project, "config": config,
        }
    if action == "grant":
        return "POST", instance + "/grant", {
            "project": args.project, "artifact": args.digest, "providers": args.provider,
        }
    if action == "schedule":
        body = {"expression": args.cron, "timezone": args.timezone}
        return (
            ("POST", root + "/schedule-preview", body) if args.preview
            else ("PUT", instance + "/schedule", body)
        )
    if action == "run-now":
        return "POST", instance + "/runs", {"request_id": args.request_id or uuid.uuid4().hex}
    if action == "history":
        return "GET", instance + "/runs", None
    return "POST", instance + "/pause", {"paused": action == "pause"}


def run_cli(args: argparse.Namespace) -> int:
    if args.command == "plugins" and args.plugin_action == "qualify-runner":
        from .stock_runner import ProbeQualificationError, StockLinuxRunner

        try:
            if args.scratch.exists() or args.receipt.exists():
                raise ValueError("qualification requires fresh paths")
            proof = StockLinuxRunner(args.scratch, args.receipt).qualify_host()
        except ProbeQualificationError as exc:
            print(json.dumps(exc.diagnostic), file=sys.stderr)
            return 1
        except (OSError, ValueError, subprocess.SubprocessError):
            error = ProbeQualificationError(
                probe="isolation", stage="configuration", reason="operation_failed",
                last_marker="none", capture_outcome="not_observed", launcher_witness="not_observed", cleanup="not_started",
            )
            print(json.dumps(error.diagnostic), file=sys.stderr)
            return 1
        print(json.dumps(proof, indent=2))
        return 0
    try:
        target = urlsplit(args.server)
        if (
            target.scheme not in ("http", "https") or not ipaddress.ip_address(target.hostname).is_loopback
            or target.username is not None or target.path not in ("", "/")
            or target.query or target.fragment
        ):
            raise ContractError("plugin management requires a direct loopback daemon URL")
        method, endpoint, body = _request(args)
        token = os.getenv("AGENT_PBX_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with httpx.Client(base_url=args.server, headers=headers, trust_env=False, timeout=15) as client:
            result = client.request(method, endpoint, json=body)
            if result.is_error:
                print(f"Plugin control request refused with HTTP {result.status_code}.", file=sys.stderr)
                return 1
            payload = result.json()
            if args.command == "plugins" and args.plugin_action == "inspect" and args.plugin:
                payload = [item for item in payload if item["plugin_id"] == args.plugin]
        print(json.dumps(payload, indent=2))
        return 0
    except (OSError, ValueError, TypeError, httpx.HTTPError) as exc:
        # Only local validation diagnostics are included. Connection errors
        # and arbitrary responses can carry host or credential material.
        detail = str(exc) if isinstance(exc, ContractError) else "plugin operation unavailable"
        print(detail, file=sys.stderr)
        return 1
