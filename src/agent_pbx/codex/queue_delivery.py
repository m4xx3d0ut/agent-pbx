"""Local, exact-thread delivery over the stock Codex App Server queue."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
from typing import Any
from uuid import UUID

from ..runtime_tmux import process_start_ticks
from .event_bridge import AppServerWebSocketClient

QUEUE_TARGET_ENV = "AGENT_PBX_MESSAGING_CODEX_QUEUE_TARGET"


class QueueUnavailable(RuntimeError):
    """Queue admission or readback cannot be established on this connection."""


class QueueBusy(QueueUnavailable):
    """The target already has an active turn."""


@dataclass(frozen=True)
class QueueTarget:
    entity_id: str
    thread_id: str
    runtime_sha256: str
    socket_path: Path

    @classmethod
    def from_config(cls, raw: str) -> QueueTarget:
        try:
            data = json.loads(raw)
            if (
                not isinstance(data, dict)
                or set(data)
                != {
                    "entity_id",
                    "thread_id",
                    "runtime_sha256",
                    "socket_path",
                }
                or not all(
                    isinstance(value, str) and value.strip() == value and value
                    for value in data.values()
                )
            ):
                raise ValueError
            thread_id = str(UUID(data["thread_id"]))
            runtime_sha256 = data["runtime_sha256"]
            if len(runtime_sha256) != 64 or any(
                char not in "0123456789abcdef" for char in runtime_sha256
            ):
                raise ValueError
            socket_path = Path(data["socket_path"])
            if not socket_path.is_absolute() or ".." in socket_path.parts:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Invalid exact managed Codex queue target in {QUEUE_TARGET_ENV}"
            ) from exc
        return cls(data["entity_id"], thread_id, runtime_sha256, socket_path)


@dataclass(frozen=True)
class QueueReceipt:
    queue_id: str | None = None
    turn_id: str | None = None


@dataclass(frozen=True)
class QueueConnection:
    client: Any
    generation: str
    revalidate: Callable[[], None]


def _socket_identity(path: Path) -> tuple[int, int]:
    parent = path.parent.lstat()
    endpoint = path.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.getuid()
        or stat.S_IMODE(parent.st_mode) != 0o700
        or not stat.S_ISSOCK(endpoint.st_mode)
        or endpoint.st_uid != os.getuid()
    ):
        raise QueueUnavailable(
            "Codex queue socket is outside the owner-private listener boundary"
        )
    return endpoint.st_dev, endpoint.st_ino


@asynccontextmanager
async def connect_exact_queue(path: Path) -> AsyncIterator[QueueConnection]:
    socket_identity = _socket_identity(path)
    client = AppServerWebSocketClient(
        path, client_title="Agent PBX managed message delivery"
    )
    try:
        await client.start()
        peer = client.websocket.transport.get_extra_info("socket")
        if peer is None or not hasattr(socket, "SO_PEERCRED"):
            raise QueueUnavailable("Codex queue peer identity is unavailable")
        pid, uid, _ = struct.unpack(
            "3i",
            peer.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            ),
        )
        ticks = process_start_ticks(pid)
        if uid != os.getuid() or ticks is None:
            raise QueueUnavailable(
                "Codex queue peer identity changed or is outside the local user boundary"
            )
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if not boot_id:
            raise QueueUnavailable("Codex queue host generation is unavailable")

        def revalidate() -> None:
            if (
                _socket_identity(path) != socket_identity
                or process_start_ticks(pid) != ticks
            ):
                raise QueueUnavailable("Codex queue listener was replaced")

        revalidate()
        generation = hashlib.sha256(
            json.dumps(
                (str(path), socket_identity, pid, ticks, boot_id), separators=(",", ":")
            ).encode()
        ).hexdigest()
        yield QueueConnection(client, generation, revalidate)
    finally:
        await client.close()


class CodexQueueDelivery:
    """Limit App Server access to readback and one explicit queue admission."""

    def __init__(
        self, target: QueueTarget, *, connect: Any = connect_exact_queue
    ) -> None:
        self.target = target
        self.connect = connect

    async def admit(
        self,
        *,
        cwd: str,
        message: str,
        claim: Callable[[str], str | None],
    ) -> QueueReceipt | None:
        async with self.connect(self.target.socket_path) as endpoint:
            thread = await self._read_exact_thread(endpoint, cwd)
            status = thread["status"]["type"]
            if status == "active":
                raise QueueBusy("The target Codex thread already has an active turn")
            if status != "idle" or thread.get("canAcceptDirectInput") is not True:
                raise QueueUnavailable(
                    "The target Codex thread is unavailable for direct queue input"
                )
            endpoint.revalidate()
            client_id = claim(endpoint.generation)
            if client_id is None:
                return None
            endpoint.revalidate()
            # The durable claim is the one permitted send across worker restarts.
            response = await endpoint.client.request(
                "thread/queue/add",
                {
                    "threadId": self.target.thread_id,
                    "clientUserMessageId": client_id,
                    "input": [{"type": "text", "text": message}],
                },
            )
            queued = response.get("queuedSubmission")
            if (
                not isinstance(queued, Mapping)
                or queued.get("clientUserMessageId") != client_id
                or not isinstance(queued.get("id"), str)
                or not queued["id"]
            ):
                raise QueueUnavailable(
                    "Codex queue response does not identify the reserved message"
                )
            return QueueReceipt(queue_id=queued["id"])

    async def reconcile(
        self,
        *,
        cwd: str,
        generation: str,
        client_id: str,
        queue_id: str | None,
    ) -> QueueReceipt:
        async with self.connect(self.target.socket_path) as endpoint:
            if endpoint.generation != generation:
                raise QueueUnavailable(
                    "Codex App Server generation changed after submission"
                )
            await self._read_exact_thread(endpoint, cwd)
            queued_ids = {
                row["id"]
                async for row in self._rows(endpoint, "thread/queue/list")
                if row.get("clientUserMessageId") == client_id and row.get("id")
            }
            if len(queued_ids) > 1 or (queue_id and queued_ids - {queue_id}):
                raise QueueUnavailable(
                    "Conflicting queue items for the reserved message"
                )
            if queued_ids:
                endpoint.revalidate()
                return QueueReceipt(queue_id=next(iter(queued_ids)))
            committed = {
                (row["turnId"], row["item"]["id"])
                async for row in self._rows(
                    endpoint, "thread/items/list", sortDirection="desc"
                )
                if isinstance(row.get("item"), Mapping)
                and row["item"].get("type") == "userMessage"
                and row["item"].get("clientId") == client_id
                and row["item"].get("id")
                and row.get("turnId")
            }
            endpoint.revalidate()
            if len(committed) > 1:
                raise QueueUnavailable(
                    "Conflicting committed items for the reserved message"
                )
            if committed:
                turn_id, _ = next(iter(committed))
                return QueueReceipt(queue_id=queue_id, turn_id=turn_id)
            return QueueReceipt()

    async def _read_exact_thread(
        self, endpoint: QueueConnection, cwd: str
    ) -> Mapping[str, Any]:
        payload = await endpoint.client.request(
            "thread/read",
            {"threadId": self.target.thread_id, "includeTurns": False},
        )
        thread = payload.get("thread")
        if (
            not isinstance(thread, Mapping)
            or thread.get("id") != self.target.thread_id
            or thread.get("cwd") != cwd
            or not isinstance(thread.get("status"), Mapping)
            or thread["status"].get("type") not in {"active", "idle"}
        ):
            raise QueueUnavailable(
                "Exact loaded Codex thread and workspace could not be verified"
            )
        return thread

    async def _rows(
        self,
        endpoint: QueueConnection,
        method: str,
        **options: Any,
    ) -> AsyncIterator[Mapping[str, Any]]:
        params = {"threadId": self.target.thread_id, "limit": 100, **options}
        for _ in range(4):
            response = await endpoint.client.request(method, params)
            rows = response.get("data")
            if not isinstance(rows, list) or not all(
                isinstance(item, Mapping) for item in rows
            ):
                raise QueueUnavailable("Codex queue readback did not return records")
            for row in rows:
                yield row
            cursor = response.get("nextCursor")
            if not cursor:
                break
            params["cursor"] = cursor
