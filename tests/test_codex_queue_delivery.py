from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from agent_pbx.agent_messaging import AgentMessagingService, MessagingIdentity
from agent_pbx.codex.queue_delivery import (
    CodexQueueDelivery,
    QueueConnection,
    QueueTarget,
)
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store


class FakeQueue:
    def __init__(self, thread, workspace):
        self.thread = thread
        self.workspace = workspace
        self.generation = "generation-1"
        self.status = "idle"
        self.on_read = lambda: None
        self.before_add = lambda: None
        self.adds = []
        self.queued = []
        self.committed = []
        self.lose_reply = False
        self.effect = True

    @asynccontextmanager
    async def connect(self, _path):
        yield QueueConnection(self, self.generation, lambda: None)

    async def request(self, method, params):
        assert params["threadId"] == self.thread
        if method == "thread/read":
            self.on_read()
            return {
                "thread": {
                    "id": self.thread,
                    "cwd": self.workspace,
                    "status": {"type": self.status},
                    "canAcceptDirectInput": True,
                }
            }
        if method == "thread/queue/add":
            self.before_add()
            self.adds.append(params)
            queue = {
                "id": "item-1",
                "clientUserMessageId": params["clientUserMessageId"],
            }
            if self.effect:
                self.queued.append(queue)
            if self.lose_reply:
                raise TimeoutError("reply lost")
            return {"queuedSubmission": queue}
        if method == "thread/queue/list":
            return {"data": self.queued}
        if method == "thread/items/list":
            return {"data": self.committed}
        raise AssertionError(method)

    def commit(self):
        queue = self.queued.pop()
        self.committed.append(
            {
                "turnId": "turn-1",
                "item": {
                    "type": "userMessage",
                    "id": "entry-1",
                    "clientId": queue["clientUserMessageId"],
                },
            }
        )


class Pilot:
    def __init__(self, root):
        self.store = Store(root / "runtime.sqlite")
        self.store.init()
        self.path = root / "messages.sqlite"
        self.thread = str(uuid4())
        self.sender = MessagingIdentity("sender", str(uuid4()), "caller")
        for agent, thread in (
            ("sender", self.sender.session_id),
            ("target", self.thread),
        ):
            self.store.register_agent(
                AgentRegisterRequest(
                    agent_id=agent,
                    project="pilot-fixture",
                    metadata={
                        "cwd": str(root),
                        "pbx_mode": "report",
                        "codex_session_id": thread,
                    },
                )
            )
        self.mapping = {
            "entity_id": "target",
            "server_mode": "dedicated",
            "server_id": "test-tmux",
            "socket_path": str(root / "managed.sock"),
            "cwd": str(root),
            "session_name": "pilot",
            "window_id": "@1",
            "window_name": "pilot",
            "pane_id": "%2",
            "pane_pid": 156,
            "process_start_ticks": 42,
            "codex_session_id": self.thread,
            "state": "ready",
            "metadata": {"runtime_generation": "tmux-1"},
        }
        self.store.upsert_tmux_runtime_mapping(**self.mapping)
        self.codex = FakeQueue(self.thread, str(root))
        baseline = AgentMessagingService(
            self.store, self.path, orchestrator="sender", audience="test"
        )
        pinned = baseline.delivery.resolve_managed_identity(
            self.store.get_agent("target")
        )
        config = QueueTarget(
            "target", self.thread, pinned.digest(), root / "socket" / "codex.sock"
        )
        self.adapter = CodexQueueDelivery(config, connect=self.codex.connect)
        self.reopen()

    def reopen(self, *, enabled=True):
        self.service = AgentMessagingService(
            self.store,
            self.path,
            orchestrator="sender",
            audience="test",
            codex_queue=self.adapter if enabled else None,
        )
        self.service.delivery.validate_managed_pane_identity = Mock()
        self.service.delivery.deliver = Mock(
            side_effect=AssertionError("unexpected terminal fallback")
        )

    def send(self):
        return self.service.send(
            self.sender,
            recipient_id="target",
            message="Review scope only",
            message_id=str(uuid4()),
        )["id"]

    def status(self, message):
        return self.service.status(self.sender, message)

    def poll(self):
        with self.service._connect() as conn:
            conn.execute("UPDATE agent_messages SET next_attempt=0")
        self.service.deliver_due()

    def rebind(self):
        self.store.upsert_tmux_runtime_mapping(
            **{
                **self.mapping,
                "pane_id": "%3",
                "metadata": {"runtime_generation": "tmux-2"},
            }
        )


@pytest.fixture
def pilot(tmp_path):
    return Pilot(tmp_path)


def test_queue_commit_preserves_exact_human_writer(pilot):
    pilot.store.acquire_tmux_writer_lease(
        "target", client_id="human-draft", ttl_seconds=90
    )
    message = pilot.send()

    def check_pending_claim():
        assert pilot.status(message)["status_label"] == "Delivery uncertain"
        assert pilot.service._get(message)["body"] == ""

    pilot.codex.before_add = check_pending_claim
    pilot.poll()
    assert pilot.status(message)["state"] == "queued"
    assert pilot.codex.adds[0]["clientUserMessageId"] != message
    assert (
        pilot.store.get_tmux_runtime_mapping("target")["writer_client_id"]
        == "human-draft"
    )
    pilot.codex.commit()
    pilot.poll()
    assert pilot.status(message)["status_label"] == "Committed in Codex"
    assert len(pilot.codex.adds) == 1
    assert (
        pilot.store.get_tmux_runtime_mapping("target")["writer_client_id"]
        == "human-draft"
    )


def test_lost_reply_reconciles_after_worker_restart(pilot):
    pilot.codex.lose_reply = True
    message = pilot.send()
    pilot.poll()
    assert pilot.status(message)["state"] == "ambiguous"
    pilot.reopen()
    pilot.poll()
    assert pilot.status(message)["state"] == "queued"
    pilot.codex.commit()
    pilot.poll()
    assert pilot.status(message)["state"] == "delivered"
    assert len(pilot.codex.adds) == 1


def test_missing_receipt_never_replays_or_changes_transport(pilot):
    pilot.codex.lose_reply = True
    pilot.codex.effect = False
    message = pilot.send()
    pilot.poll()
    pilot.reopen()
    pilot.poll()
    assert pilot.status(message)["status_label"] == "Delivery uncertain"
    pilot.reopen(enabled=False)
    pilot.poll()
    assert pilot.status(message)["state"] == "ambiguous"
    assert len(pilot.codex.adds) == 1
    pilot.service.delivery.deliver.assert_not_called()


def test_busy_defers_without_claiming_until_idle(pilot):
    pilot.codex.status = "active"
    message = pilot.send()
    pilot.poll()
    assert pilot.status(message)["reason"] == "codex_queue_target_busy"
    assert not pilot.codex.adds
    pilot.codex.status = "idle"
    pilot.poll()
    assert pilot.status(message)["state"] == "queued"
    assert len(pilot.codex.adds) == 1


@pytest.mark.parametrize("change", ["mapping", "sender"])
def test_authorization_and_live_mapping_rechecked_after_app_server_read(pilot, change):
    message = pilot.send()
    if change == "mapping":
        pilot.codex.on_read = pilot.rebind
    else:
        pilot.codex.on_read = lambda: pilot.store.merge_agent_metadata(
            "sender", {"codex_session_id": str(uuid4())}
        )
    pilot.poll()
    assert pilot.service._get(message)["state"] == "blocked"
    assert not pilot.codex.adds


@pytest.mark.parametrize("change", ["mapping", "server"])
def test_claim_cannot_be_retargeted_after_restart(pilot, change):
    pilot.codex.lose_reply = True
    message = pilot.send()
    pilot.poll()
    if change == "mapping":
        pilot.rebind()
    else:
        pilot.codex.generation = "generation-replaced"
    pilot.reopen()
    pilot.poll()
    assert pilot.status(message)["state"] == "ambiguous"
    assert len(pilot.codex.adds) == 1


def test_conflicting_queue_ids_are_ambiguous(pilot):
    message = pilot.send()
    pilot.poll()
    pilot.codex.queued.append({**pilot.codex.queued[0], "id": "other-item"})
    pilot.poll()
    assert pilot.status(message)["state"] == "ambiguous"
    assert len(pilot.codex.adds) == 1


def test_two_workers_can_reserve_only_one_external_send(pilot):
    message = pilot.send()
    row = pilot.service._get(message)
    service = pilot.service
    pilot.reopen()
    with ThreadPoolExecutor(max_workers=2) as workers:
        claims = [
            workers.submit(owner._claim_codex_queue, row, "runtime", "generation")
            for owner in (service, pilot.service)
        ]
        results = [claim.result() for claim in claims]
    assert sum(result is not None for result in results) == 1
    with pilot.service._connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM agent_message_codex_queue").fetchone()[0]
            == 1
        )


def test_target_config_requires_exact_thread_digest_and_local_absolute_path():
    config = (
        '{"entity_id":"target","thread_id":"00000000-0000-4000-8000-000000000001",'
        '"runtime_sha256":"' + "a" * 64 + '","socket_path":"/private/control.sock"}'
    )
    assert QueueTarget.from_config(config).socket_path == Path("/private/control.sock")
    for invalid in (
        config.replace("/private/control.sock", "ws://127.0.0.1:1234"),
        config.replace("a" * 64, "wrong"),
        config.replace("00000000-0000-4000-8000-000000000001", "some-thread"),
    ):
        with pytest.raises(
            ValueError, match="Invalid exact managed Codex queue target"
        ):
            QueueTarget.from_config(invalid)
