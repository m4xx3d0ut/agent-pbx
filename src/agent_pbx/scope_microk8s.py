"""Fixed MicroK8s read operations for the local scope provider."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from .scope_permissions import READS, TARGET

NAMESPACE = "openstack-db-recovery"
RELEASE = "horizon"
CLIENT_CONFIG = "/var/snap/microk8s/current/credentials/client.config"
CLUSTER_CA = Path("/var/snap/microk8s/current/certs/ca.crt")
MICROK8S = "/snap/bin/microk8s"


def _query(application: str, arguments: list[str]) -> Any:
    command = [
        MICROK8S,
        application,
        "--kubeconfig",
        CLIENT_CONFIG,
        "-n",
        NAMESPACE,
        *arguments,
    ]
    try:
        process = subprocess.run(
            command,
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=12,
            env={
                key: os.environ[key]
                for key in ("HOME", "PATH", "LANG")
                if key in os.environ
            },
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("host MicroK8s read timed out") from exc
    if process.returncode:
        if b"snap-confine" in process.stderr:
            raise RuntimeError("host MicroK8s context could not admit the Snap client")
        raise RuntimeError(
            f"host MicroK8s {application} read returned status {process.returncode}"
        )
    if len(process.stdout) > 8 * 1024 * 1024:
        raise RuntimeError("host MicroK8s read exceeded the result bound")
    return json.loads(process.stdout)


def _owner(item: dict, kind: str) -> str | None:
    return next(
        (
            reference.get("uid")
            for reference in item["metadata"].get("ownerReferences", ())
            if reference.get("kind") == kind and reference.get("controller") is True
        ),
        None,
    )


def _release() -> dict[str, Any]:
    rows = _query("helm3", ["list", "--filter", "^horizon$", "-o", "json"])
    matches = [
        row
        for row in rows
        if row.get("name") == RELEASE and row.get("namespace") == NAMESPACE
    ]
    if len(matches) != 1:
        raise ValueError("the exact Horizon release is unavailable")
    return {
        key: matches[0].get(key)
        for key in ("name", "namespace", "revision", "chart", "status")
    }


def _workloads() -> dict[str, Any]:
    deployment = _query("kubectl", ["get", "deployment", RELEASE, "-o", "json"])
    meta = deployment["metadata"]
    if (
        meta.get("name") != RELEASE
        or meta.get("namespace") != NAMESPACE
        or not meta.get("uid")
    ):
        raise ValueError("the exact Horizon workload is unavailable")
    sets = _query("kubectl", ["get", "replicasets", "-o", "json"])["items"]
    owners = {
        item["metadata"]["uid"]: item["metadata"]["name"]
        for item in sets
        if _owner(item, "Deployment") == meta["uid"]
    }
    pods = _query("kubectl", ["get", "pods", "-o", "json"])["items"]
    serving = []
    for pod in pods:
        owner = _owner(pod, "ReplicaSet")
        if owner not in owners or pod["metadata"].get("deletionTimestamp"):
            continue
        status = pod.get("status", {})
        if not any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in status.get("conditions", ())
        ):
            continue
        serving.append(
            {
                "name": pod["metadata"]["name"],
                "uid": pod["metadata"]["uid"],
                "owner": owners[owner],
                "owner_uid": owner,
                "containers": [
                    {key: container.get(key) for key in ("name", "ready", "imageID")}
                    for container in status.get("containerStatuses", ())
                ],
            }
        )
    if not serving:
        raise ValueError("no Ready pods owned by the Horizon workload")
    return {
        "deployment": {key: meta.get(key) for key in ("name", "uid", "generation")},
        "pods": sorted(serving, key=lambda row: row["name"]),
    }


def read_horizon(operation: str, *, cluster_identity: str) -> dict[str, Any]:
    if sha256(CLUSTER_CA.read_bytes()).hexdigest() != cluster_identity:
        raise ValueError("MicroK8s cluster CA changed; review the scope provider")
    result = {"target": TARGET, "observed_at": datetime.now(timezone.utc).isoformat()}
    try:
        readers = {"release": _release, "workloads": _workloads}
        for field in READS[operation]:
            result[field] = readers[field]()
    except (KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError("host MicroK8s returned unexpected metadata") from exc
    return result
