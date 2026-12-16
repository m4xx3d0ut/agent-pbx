import asyncio
import threading
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from textual import events
from textual.widgets import Static

from agent_pbx import api, terminal_delivery, tui
from agent_pbx.agent_messaging import AgentMessagingService, MessagingIdentity
from agent_pbx.api_routes.agent_messaging import register_messaging_issuer
from agent_pbx.config import ServerConfig
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.terminal import PbxTerminalSurface
from agent_pbx.tmux import TmuxPane


RECIPIENT = "visible-target"
SENDER = "visible-sender"
TOKEN = "test-controller-token"
SERVER = "http://127.0.0.1:17995"
WRITER_ROUTE = f"/v2/tmux/runtimes/{RECIPIENT}/writer/acquire"


class TestTUI(tui.AgentPBXTUI):
    __test__ = False

    async def on_mount(self):
        pass  # Prevent background polling and unrelated startup operations.


class FakePty:
    def __init__(self, argv, *, columns, rows, **_):
        self.argv = argv
        self.columns = columns
        self.rows = rows
        self.alive = True
        self.output = b"Visible fixture\r\n"
        self.writes = []

    def start(self):
        return self

    def close(self):
        self.alive = False

    def read_available(self, **_):
        chunk, self.output = self.output, b""
        return chunk

    def resize(self, columns, rows):
        self.columns, self.rows = columns, rows

    def write(self, data):
        self.writes.append(data)

    def write_once(self, data):
        self.write(data)
        return len(data)


@pytest.fixture
def private_runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_PBX_TUI_VISIBLE_IDLE_TERMINAL", "1")
    monkeypatch.setenv("AGENT_PBX_TUI_TMUX_SHOW", "1")
    monkeypatch.setenv("AGENT_PBX_TUI_EMBEDDED_TERMINAL_V2", "1")
    monkeypatch.setenv("AGENT_PBX_TUI_SETTINGS_FILE", str(tmp_path / "tui-settings.json"))
    monkeypatch.setattr("agent_pbx.terminal.widget.PtyProcess", FakePty)
    for key in ("TMUX", "TMUX_PANE"):
        monkeypatch.delenv(key, raising=False)

    async def inspect(mapping):
        assert mapping["socket_path"] in {
            str(tmp_path / "fixture.sock"), str(tmp_path / "replacement.sock"),
        }
        return {"safe": True, "state": "ready"}

    monkeypatch.setattr(api, "inspect_tmux_runtime_mapping_live", inspect)
    daemon = api.create_app(ServerConfig(db_path=tmp_path / "state.sqlite", token=TOKEN))
    store = daemon.state.store
    for agent in (SENDER, RECIPIENT):
        store.register_agent(AgentRegisterRequest(
            agent_id=agent, project="visible-fixture", agent_type="caller",
            metadata={"pbx_mode": "report", "cwd": str(tmp_path), "codex_session_id": agent},
        ))
    mapping = {
        "entity_id": RECIPIENT, "server_mode": "dedicated", "server_id": "fixture-tmux",
        "socket_path": str(tmp_path / "fixture.sock"), "session_name": "fixture-session",
        "window_id": "@1", "window_name": "fixture", "pane_id": "%7", "pane_pid": 120,
        "process_start_ticks": 400, "codex_session_id": RECIPIENT, "cwd": str(tmp_path),
        "state": "ready", "metadata": {"runtime_generation": "g1"},
    }
    store.upsert_tmux_runtime_mapping(**mapping)

    observation = {"state": "ready", "capture": "› ", "pid": 120}
    monkeypatch.setattr(
        terminal_delivery.tmux_support, "list_panes",
        lambda *_args, **_: [TmuxPane(
            pane_id="%7", session_name="fixture-session", window_id="@1", cwd=str(tmp_path),
            window_index="0", pane_index="0", active=True, current_command="codex",
            title=RECIPIENT, width=120, height=40, history_size=80,
        )],
    )
    monkeypatch.setattr(
        terminal_delivery.tmux_support, "pane_root_pid",
        lambda *_args, **_: observation["pid"],
    )
    monkeypatch.setattr(terminal_delivery, "process_start_ticks", lambda _: 400)
    monkeypatch.setattr(
        terminal_delivery.tmux_support, "capture_pane",
        lambda *_args, **_: observation["capture"],
    )
    sent = []

    def send_text(pane, message, *, socket_path, **_):
        assert (pane, socket_path) == (mapping["pane_id"], mapping["socket_path"])
        current = store.get_tmux_runtime_mapping(RECIPIENT)
        assert current["writer_lease_active"]
        assert current["writer_client_id"].startswith("idle-delivery:")
        sent.append(message)
        if observation.get("display") is not None:
            observation["display"].output = b"Delivered fixture\r\n"

    monkeypatch.setattr(terminal_delivery.tmux_support, "send_text", send_text)

    def open_queue():
        queue = AgentMessagingService(
            store, tmp_path / "queue.sqlite", orchestrator=SENDER, audience="visible-fixture",
        )
        queue.delivery.runtime_snapshot = lambda _: {
            "session_id": RECIPIENT,
            "state": observation["state"],
            "evidence": {"source": "codex_runtime"},
        }
        return queue

    return SimpleNamespace(
        daemon=daemon, store=store, observation=observation, sent=sent, mapping=mapping,
        open_queue=open_queue,
    )


async def show_target(app):
    app.selected_agent_id = RECIPIENT
    app.active_agent_tab = "latest-tab"
    mapping = await app.fetch_tmux_runtime_mapping(RECIPIENT)
    assert await app.attach_embedded_tmux_terminal(RECIPIENT, mapping), (
        app.tmux_runtime_mapping_error_by_agent.get(RECIPIENT),
        app.agent_selection_generation, app.embedded_terminal_selection_generation,
    )
    return app.query_one("#pbx-terminal-surface", PbxTerminalSurface)


async def request_writer(app, enable):
    return await app.set_visible_idle_writer(
        RECIPIENT, app.agent_selection_generation,
        app.embedded_terminal_mapping_identity, enable,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_writer,open_from_thread", [(False, False), (True, False), (False, True)])
async def test_plugin_f4_takes_exact_writer_only_when_available(private_runtime, foreign_writer, open_from_thread):
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    fixture = private_runtime
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            app.agents[RECIPIENT] = fixture.store.get_agent(RECIPIENT) | {"plugin_seat": {
                "state": "on", "display": {"name": "Fixture", "badge": "FIXTURE", "accent": "#559999"},
            }}
            surface = await show_target(app)
            assert surface.read_only_client
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            assert "F4 take input" in str(app.query_one("#tmux-status", Static).renderable)
            if foreign_writer:
                fixture.store.acquire_tmux_writer_lease(RECIPIENT, client_id="foreign", ttl_seconds=30)
            if open_from_thread:
                app.activate_agent_tab("thread-tab")
                await app.detach_embedded_tmux_terminal(release_lease=True)
                await pilot.pause()
            await pilot.press("f4")
            for worker in list(app.workers):
                if worker.name == "plugin-f4-input":
                    await asyncio.wait_for(worker.wait(), timeout=3)
            mapping = fixture.store.get_tmux_runtime_mapping(RECIPIENT)
            expected_writer = "foreign" if foreign_writer else app.tmux_terminal_client_id
            assert mapping["writer_client_id"] == expected_writer
            assert surface.read_only_client is foreign_writer
            assert surface.process.writes == []
            if not foreign_writer:
                await pilot.press("x")
                assert surface.process.writes == [b"x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts,width,expected", [(1, 0, False), (1, 80, True), (2, 80, True)])
async def test_native_attach_retries_layout_and_requires_nonzero_size(
    attempts, width, expected,
):
    app = TestTUI(server=SERVER, tmux_direct=True)
    callbacks = []

    def after_refresh(callback):
        callbacks.append(callback)
        if len(callbacks) == 2:
            callback()
        return True

    screen = SimpleNamespace(refresh=Mock(), call_after_refresh=after_refresh)
    surface = SimpleNamespace(screen=screen, size=SimpleNamespace(width=width, height=24))
    assert await app.wait_for_embedded_terminal_layout(surface, attempts=attempts) is expected
    assert len(callbacks) == attempts


@pytest.mark.asyncio
async def test_native_attach_allows_only_passive_view_while_layout_is_pending(private_runtime, monkeypatch):
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    monkeypatch.setattr(app, "wait_for_embedded_terminal_layout", AsyncMock(return_value=False))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=private_runtime.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert surface.read_only_client and not surface.write(b"x")
            assert not await request_writer(app, True)
            assert not private_runtime.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.asyncio
async def test_native_attach_accepts_exact_mapping_refresh_only(private_runtime):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            app.selected_agent_id = RECIPIENT
            app.active_agent_tab = "latest-tab"
            original = await app.fetch_tmux_runtime_mapping(RECIPIENT)
            refreshed = await app.fetch_tmux_runtime_mapping(RECIPIENT, force=True)
            assert refreshed is not original
            assert await app.attach_embedded_tmux_terminal(RECIPIENT, original)
            app.tmux_runtime_mapping_by_agent[RECIPIENT] = {
                **refreshed, "pane_pid": refreshed["pane_pid"] + 1,
            }
            assert not await app.attach_embedded_tmux_terminal(RECIPIENT, original)


def pending_attempt(queue, identity, message_id, reason):
    queue.deliver_due()
    result = queue.status(identity, message_id)
    assert result["state"] == "pending"
    assert result["reason"] == reason
    with queue._connect() as db:
        db.execute("UPDATE agent_messages SET next_attempt=0 WHERE id=?", (message_id,))


@pytest.mark.asyncio
async def test_visible_idle_message_delivery_and_writer_transitions(private_runtime):
    fixture = private_runtime
    queue = fixture.open_queue()
    identity = MessagingIdentity(SENDER, SENDER, "caller")
    message_id = str(uuid4())
    content = "Synthetic scoped message"
    requests = []

    async def record(request):
        requests.append((request.method, request.url.path))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon),
        base_url=SERVER, event_hooks={"request": [record]},
    ) as client:
        app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            assert app.visible_idle_terminal
            surface = await show_target(app)
            assert surface.read_only_client
            assert surface.process.argv[-4:] == (
                "attach-session", "-r", "-t", "=fixture-session:@1.%7",
            )
            assert "set-window-option" not in surface.process.argv
            assert "Visible fixture" in surface.render().plain
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert not any(path.endswith("/writer/acquire") for _, path in requests)

            observed = surface.process
            await pilot.pause()
            await surface._on_key(events.Key("left", None))
            assert app.handle_function_key_passthrough(
                events.Key("shift+f2", None), focused=surface,
            )
            assert not await app.send_keys_to_tmux(RECIPIENT, "must not send")
            assert not await app.send_escape_to_operator_scope(RECIPIENT)
            assert not await app.pop_runtime("out")
            assert not surface.write(b"\r")
            assert observed.writes == []

            # Normal message authorization and idempotency are still in force.
            with pytest.raises(ValueError, match="session"):
                queue.send(
                    MessagingIdentity(SENDER, "wrong-session", "caller"),
                    recipient_id=RECIPIENT, message=content, message_id=message_id,
                )
            queued = queue.send(
                identity, recipient_id=RECIPIENT, message=content, message_id=message_id,
            )
            assert queue.send(
                identity, recipient_id=RECIPIENT, message=content, message_id=message_id,
            ) == queued

            assert await request_writer(app, True)
            assert await request_writer(app, True)
            assert sum(path == WRITER_ROUTE for _, path in requests) == 1
            assert observed.alive is False
            assert not surface.read_only_client
            writer = surface.process
            await pilot.press("x")
            assert writer.writes == [b"x"]
            pending_attempt(queue, identity, message_id, "writer_lease_unavailable")
            assert fixture.sent == []

            released = await request_writer(app, False)
            assert released, (
                app.active_agent_tab, app.selected_agent_id,
                app.embedded_terminal_agent_id, app.agent_selection_generation,
                app.embedded_terminal_selection_generation, app.visible_idle_input is None,
                surface.attached, app.tmux_runtime_mapping_error_by_agent.get(RECIPIENT),
            )
            assert await request_writer(app, False)
            assert surface.read_only_client and not writer.alive
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]

            fixture.observation["state"] = "working"
            pending_attempt(queue, identity, message_id, "runtime_state_not_ready")
            fixture.observation.update(state="ready", capture="› a native draft")
            pending_attempt(queue, identity, message_id, "input_prompt_not_ready")
            assert fixture.sent == []

            fixture.observation["capture"] = "› "
            display = surface.process
            fixture.observation["display"] = display
            assert app.screen.has_class("embedded-terminal")
            reopened_queue = fixture.open_queue()
            reopened_queue.deliver_due()
            reopened_queue.deliver_due()
            assert reopened_queue.status(identity, message_id)["state"] == "delivered"
            assert reopened_queue._get(message_id)["body"] == ""
            assert len(fixture.sent) == 1 and content in fixture.sent[0]
            assert surface.process is display and display.alive and surface.read_only_client
            surface.poll_pty()
            assert "Delivered fixture" in surface.render().plain
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.asyncio
async def test_visible_idle_rebind_discards_old_writer_and_repaints(private_runtime):
    fixture = private_runtime
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        denied = await client.post(WRITER_ROUTE, json={"client_id": "unauthenticated"})
        assert denied.status_code == 401

        app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            old_identity = app.embedded_terminal_mapping_identity
            assert await request_writer(app, True)
            old_writer = surface.process
            fixture.store.upsert_tmux_runtime_mapping(**{
                **fixture.mapping, "pane_pid": 122, "process_start_ticks": 402,
                "metadata": {"runtime_generation": "g2"},
            })
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert not old_writer.alive
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            assert surface.read_only_client and surface.attached
            assert "Visible fixture" in surface.render().plain
            assert not surface.write(b"stale")
            assert not await app.set_visible_idle_writer(
                RECIPIENT, app.agent_selection_generation, old_identity, True,
            )
            assert await request_writer(app, True)
            assert surface.write(b"fresh")
            assert surface.process.writes == [b"fresh"]


@pytest.mark.asyncio
async def test_visible_idle_foreign_writer_and_selection_drift(private_runtime):
    fixture = private_runtime
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            original = surface.process
            fixture.store.acquire_tmux_writer_lease(RECIPIENT, client_id="foreign", ttl_seconds=30)
            assert not await request_writer(app, True)
            assert surface.process is original and surface.read_only_client
            assert fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_client_id"] == "foreign"
            fixture.store.release_tmux_writer_lease(RECIPIENT, client_id="foreign")

            acquire = app.acquire_tmux_writer_lease

            async def stale_acquire(agent_id):
                leased = await acquire(agent_id)
                app.agent_selection_generation += 2  # ABA selection of the same agent.
                return leased

            app.acquire_tmux_writer_lease = stale_acquire
            assert not await request_writer(app, True)
            assert surface.process is original and surface.read_only_client
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.asyncio
async def test_visible_idle_expired_writer_cannot_inject_or_renew(private_runtime):
    fixture = private_runtime
    acquires = []

    async def record(request):
        if request.url.path == WRITER_ROUTE:
            acquires.append(request.url.path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon),
        base_url=SERVER, event_hooks={"request": [record]},
    ) as client:
        app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            assert await request_writer(app, True)
            writer = surface.process
            app.embedded_terminal_writer_monotonic_deadline = 0.0
            await pilot.press("x")
            surface.on_paste(events.Paste("expired"))
            assert not await app.send_key_to_tmux(RECIPIENT, "Enter")
            assert writer.writes == []
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert len(acquires) == 1
            assert not writer.alive and surface.read_only_client
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.parametrize("server,flag", [(SERVER, "0"), ("http://198.51.100.9:17995", "1")])
def test_visible_idle_requires_local_opt_in(private_runtime, monkeypatch, server, flag):
    monkeypatch.setenv("AGENT_PBX_TUI_VISIBLE_IDLE_TERMINAL", flag)
    assert not TestTUI(server=server, token=TOKEN, tmux_direct=True).visible_idle_terminal


PLAN_SELECTOR = (
    "Plan\n"
    "› 1. Yes, implement this plan\n"
    "  2. No, keep planning\n"
)


@pytest.mark.parametrize("foreign_pane", ["%99", "%7"])
@pytest.mark.asyncio
async def test_native_plan_ignores_wrong_pane_and_socket(private_runtime, monkeypatch, foreign_pane):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    foreign_socket = fixture.mapping["socket_path"] + ".foreign"
    capture = Mock(side_effect=lambda pane, *, socket_path, **_: (
        PLAN_SELECTOR if (pane, socket_path) == (foreign_pane, foreign_socket) else "No picker"
    ))
    inject = Mock()
    monkeypatch.setattr(tui.tmux_support, "capture_pane", capture)
    monkeypatch.setattr(tui.tmux_support, "send_key", inject)
    monkeypatch.setattr(tui.tmux_support, "send_text", inject)
    legacy = AsyncMock(return_value=foreign_pane)
    monkeypatch.setattr(app, "resolve_native_plan_selection_pane_id", legacy)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            await show_target(app)
            assert await request_writer(app, True)
            app.tmux_visible_capture_key = f"foreign-agent:{foreign_pane}"
            assert not await app.send_native_plan_selection(
                RECIPIENT, tui.PlanSelection(1, "No send"), allow_tmux_pane_fallback=True,
            )
            capture.assert_called_once_with(
                "%7", socket_path=fixture.mapping["socket_path"], tmux_bin="tmux",
            )
            assert not await app.send_native_plan_selection(
                "foreign-agent", tui.PlanSelection(1), allow_tmux_pane_fallback=True,
            )
            legacy.assert_not_called()
            inject.assert_not_called()


@pytest.mark.parametrize("rebind_at", ["never", "capture", "key"])
@pytest.mark.asyncio
async def test_native_plan_keeps_exact_writer_for_key_and_note(
    private_runtime, monkeypatch, rebind_at,
):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    socket_path = fixture.mapping["socket_path"]
    def rebind():
        fixture.store.upsert_tmux_runtime_mapping(**{
            **fixture.mapping,
            "socket_path": str(fixture.store.path.parent / "replacement.sock"),
            "metadata": {"runtime_generation": "g2"},
        })

    def captured(*_args, **_kwargs):
        if rebind_at == "capture":
            rebind()
        return PLAN_SELECTOR

    capture = Mock(side_effect=captured)
    send_text = Mock()
    monkeypatch.setattr(tui.tmux_support, "capture_pane", capture)
    monkeypatch.setattr(tui.tmux_support, "send_text", send_text)
    monkeypatch.setattr(tui, "PLAN_MODE_FOLLOWUP_DELAY_SECONDS", 0)
    monkeypatch.setattr(tui, "SLASH_COMMAND_FOLLOWUP_DELAY_SECONDS", 0)
    monkeypatch.setattr(app, "load_tmux_capture", AsyncMock())
    monkeypatch.setattr(app, "record_tmux_joplin_interaction", AsyncMock())

    def send_key(*_args, **_kwargs):
        if rebind_at == "key":
            rebind()

    send = Mock(side_effect=send_key)
    monkeypatch.setattr(tui.tmux_support, "send_key", send)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            await show_target(app)
            assert await request_writer(app, True)
            sent = await app.send_native_plan_selection(RECIPIENT, tui.PlanSelection(1, "Scope"))
            if rebind_at == "capture":
                assert not sent
                send.assert_not_called()
                send_text.assert_not_called()
                return
            assert sent
            send.assert_called_once_with("%7", "1", socket_path=socket_path, tmux_bin="tmux")
            if rebind_at == "key":
                send_text.assert_not_called()
            else:
                send_text.assert_called_once_with(
                    "%7", "Plan selection note for option 1:\nScope",
                    socket_path=socket_path, tmux_bin="tmux",
                )


@pytest.mark.asyncio
async def test_visible_idle_native_copy_does_not_enter_legacy_picker(private_runtime, monkeypatch):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    discover = AsyncMock()
    inject = Mock()
    picker = AsyncMock()
    monkeypatch.setattr(app, "resolve_tmux_send_pane", discover)
    monkeypatch.setattr(tui.tmux_support, "send_literal_keys", inject)
    monkeypatch.setattr(app, "dismiss_codex_copy_selector", picker)
    monkeypatch.setattr(app, "await_codex_copy_candidate", picker)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            await show_target(app)
            assert await request_writer(app, True)
            app.joplin_copy_mode = tui.JOPLIN_COPY_MODE_COPY_FIRST
            assert await app.copy_tmux_response_text(RECIPIENT, allow_transcript=False) is None
            discover.assert_not_called()
            inject.assert_not_called()
            picker.assert_not_called()


def watch_takeovers(app, monkeypatch):
    workers = []
    start_worker = app.run_async_worker

    def track(factory, **kwargs):
        worker = start_worker(factory, **kwargs)
        if kwargs.get("group") == "visible-idle-first-input":
            workers.append(worker)
        return worker

    monkeypatch.setattr(app, "run_async_worker", track)
    return workers


@pytest.mark.asyncio
async def test_plugin_welcome_is_an_explicit_unsubmitted_native_draft(private_runtime, monkeypatch):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    seat = {
        "agent_id": RECIPIENT, "namespace": "fixture", "state": "on",
        "artifact": "a" * 64, "codex_session_id": RECIPIENT,
        "display": {"name": "Fixture", "badge": "FIXTURE", "accent": "#559999"},
        "help": {"summary": "Read the fixture status.", "examples": [{"prompt": "Show status", "description": "Inspect"}]},
    }
    monkeypatch.setattr(app, "open_agent_latest", AsyncMock(return_value=True))
    monkeypatch.setattr(app, "slash_command_entries", lambda: [
        SimpleNamespace(title="/fixture status", help="Open the fixture's status"),
    ])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            app.agents[RECIPIENT] = fixture.store.get_agent(RECIPIENT) | {"plugin_seat": seat}
            app.plugin_seats = [seat]
            surface = await show_target(app)
            initial = surface.process
            await app.open_plugin_help(RECIPIENT)
            assert not workers and not initial.writes
            assert await pilot.click("#plugin-help-codex")
            for _ in range(20):
                if workers:
                    break
                await pilot.pause(0.05)
            assert len(workers) == 1
            await asyncio.wait_for(workers[0].wait(), timeout=5)
            [draft] = surface.process.writes
            assert draft.startswith(b"\x1b[200~") and draft.endswith(b"\x1b[201~")
            assert b"/fixture status" in draft and b"Show status" in draft
            assert b"\r" not in draft and b"\n" not in draft and not initial.writes


@pytest.mark.parametrize("first", ["key", "priority-key", "paste"])
@pytest.mark.asyncio
async def test_revision2_orders_first_key_and_paste_once(private_runtime, monkeypatch, first):
    fixture = private_runtime
    started = asyncio.Event()
    let_acquire_return = asyncio.Event()
    requests = []

    async def gate_acquire(request):
        if request.url.path == WRITER_ROUTE:
            requests.append(request.url.path)
            started.set()
            await let_acquire_return.wait()

    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon),
        base_url=SERVER, event_hooks={"request": [gate_acquire]},
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            first_client = surface.process
            await pilot.press("left", "pageup")
            assert not requests and not workers

            app.query_one("#agents").focus()
            await pilot.pause()
            await pilot.click("#pbx-terminal-surface", offset=(3, 3))
            assert app.focused is surface
            key = "p" if first == "priority-key" else "a"
            if first != "paste":
                await pilot.press(key)
            else:
                surface.on_paste(events.Paste("β\nsecond"))
            await asyncio.wait_for(started.wait(), 3)
            try:
                if first != "paste":
                    surface.on_paste(events.Paste("β\nsecond"))
                else:
                    await pilot.press("a")
                await pilot.press("enter", "b")
                assert "Control key was not sent" in app.visible_idle_input_notice
                assert not first_client.writes
            finally:
                let_acquire_return.set()

            await asyncio.wait_for(workers[0].wait(), 5)
            paste = b"\x1b[200~" + "β\nsecond".encode() + b"\x1b[201~"
            expected = key.encode() + paste if first != "paste" else paste + b"a"
            assert len(requests) == len(workers) == 1
            assert surface.process.writes == [expected + b"b"]
            assert app.visible_idle_input is None and app.visible_idle_draft_possible


@pytest.mark.parametrize("drift", ["busy", "new_process", "changed_session", "focus", "oversize", "escape_paste"])
@pytest.mark.asyncio
async def test_revision2_never_replays_unsent_input(private_runtime, monkeypatch, drift):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    acquired = asyncio.Event()
    proceed = asyncio.Event()

    async def gate(request):
        if request.url.path == WRITER_ROUTE:
            acquired.set()
            await proceed.wait()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon),
        base_url=SERVER, event_hooks={"request": [gate]},
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            await pilot.pause()
            assert app.focused is surface
            readonly = surface.process
            if drift == "oversize":
                surface.on_paste(events.Paste("p" * (tui.VISIBLE_IDLE_INPUT_LIMIT + 1)))
            elif drift == "escape_paste":
                surface.on_paste(events.Paste("bad\x1b[201~submit"))
            else:
                await surface._on_key(events.Key("a", "a"))
                await asyncio.wait_for(acquired.wait(), 3)
                if drift == "busy":
                    fixture.daemon.state.codex_runtime.observe_protocol(
                        RECIPIENT, thread_id=RECIPIENT, method="turn/started",
                    )
                elif drift == "new_process":
                    fixture.store.upsert_tmux_runtime_mapping(**{
                        **fixture.mapping, "pane_pid": 122, "process_start_ticks": 402,
                        "metadata": {"runtime_generation": "g2"},
                    })
                elif drift == "changed_session":
                    fixture.store.merge_agent_metadata(RECIPIENT, {"codex_session_id": "other"})
                elif drift == "focus":
                    app.query_one("#agents").focus()
                    await pilot.pause()
                    assert app.focused is not surface
                proceed.set()
            await asyncio.wait_for(workers[0].wait(), 5)
            assert app.visible_idle_input is None
            assert "Input unsent" in app.visible_idle_input_notice
            assert not readonly.writes and not surface.process.writes
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            assert not app.visible_idle_draft_possible


@pytest.mark.asyncio
async def test_revision2_concurrent_message_writer_wins_without_local_replay(private_runtime, monkeypatch):
    fixture = private_runtime
    queue = fixture.open_queue()
    sender = MessagingIdentity(SENDER, SENDER, "caller")
    message_id = str(uuid4())
    queue.send(sender, recipient_id=RECIPIENT, message_id=message_id, message="One inbound message")
    inside_write = threading.Event()
    finish_write = threading.Event()
    send_text = tui.tmux_support.send_text

    def slow_send(*args, **kwargs):
        inside_write.set()
        assert finish_write.wait(5)
        return send_text(*args, **kwargs)

    monkeypatch.setattr(tui.tmux_support, "send_text", slow_send)
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            delivery = asyncio.create_task(asyncio.to_thread(queue.deliver_due))
            try:
                assert await asyncio.to_thread(inside_write.wait, 3)
                await surface._on_key(events.Key("a", "a"))
                await asyncio.wait_for(workers[0].wait(), 4)
                assert "Input unsent" in app.visible_idle_input_notice
                assert surface.read_only_client and surface.process.writes == []
            finally:
                finish_write.set()
                await delivery
            queue.deliver_due()
            assert queue.status(sender, message_id)["state"] == "delivered"
            assert len(fixture.sent) == 1
            assert surface.process.writes == []


@pytest.mark.asyncio
async def test_draft_stays_in_exact_pane_across_navigation_and_message_delivery(
    private_runtime, monkeypatch,
):
    fixture = private_runtime
    queue = fixture.open_queue()
    sender = MessagingIdentity(SENDER, SENDER, "caller")
    message_id = str(uuid4())
    queue.send(sender, recipient_id=RECIPIENT, message_id=message_id, message="One inbound message")
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            await pilot.pause()
            assert app.focused is surface
            await surface._on_key(events.Key("a", "a"))
            await asyncio.wait_for(workers[0].wait(), 5)
            writer = surface.process
            assert writer.writes == [b"a"]
            fixture.observation["capture"] = "› a"
            app.activate_agent_tab("thread-tab")
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert surface.process is writer and app.visible_idle_draft_possible
            assert not surface.write(b"hidden")
            app.activate_agent_tab("latest-tab")
            mapping = await app.fetch_tmux_runtime_mapping(RECIPIENT, force=True)
            assert await app.attach_embedded_tmux_terminal(RECIPIENT, mapping)
            assert surface.process is writer
            await app.select_agent(SENDER)
            assert app.selected_agent_id == SENDER
            assert not writer.alive
            parked = app.parked_visible_idle_drafts[RECIPIENT]
            assert await app.resolve_tmux_send_pane(RECIPIENT, status=None) is None
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert app.parked_visible_idle_drafts[RECIPIENT].expires_at > parked.expires_at
            fixture.observation["capture"] = "› "
            pending_attempt(queue, sender, message_id, "writer_lease_unavailable")
            fixture.observation["capture"] = "› a"

            await app.select_agent(RECIPIENT)
            resumed = surface.process
            assert app.focused is surface
            assert resumed.argv == writer.argv
            assert resumed.writes == [] and app.visible_idle_draft_possible
            assert RECIPIENT not in app.parked_visible_idle_drafts
            await surface._on_key(events.Key("ctrl+j", None))
            await surface._on_key(events.Key("b", "b"))
            await surface._on_key(events.Key("enter", None))
            assert writer.writes == [b"a"]
            assert resumed.writes == [b"\n", b"b", b"\r"]
            fixture.daemon.state.codex_runtime.observe_protocol(
                RECIPIENT, thread_id=RECIPIENT, method="turn/completed",
                params={"turn": {"status": "completed"}},
            )
            fixture.observation["capture"] = "› "
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert app.visible_idle_draft_possible and surface.process is resumed
            pending_attempt(queue, sender, message_id, "writer_lease_unavailable")
            assert not fixture.sent

            assert await request_writer(app, False)
            assert surface.read_only_client and not resumed.alive
            queue.deliver_due()
            queue.deliver_due()
            assert queue.status(sender, message_id)["state"] == "delivered"
            assert len(fixture.sent) == 1


@pytest.mark.asyncio
async def test_switch_releases_only_fresh_verified_empty_composer(private_runtime, monkeypatch):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert await request_writer(app, True)
            writer = surface.process
            assert surface.write(b"draft")
            frame = Mock(return_value=terminal_delivery.tmux_support.TmuxPaneFrame(
                fixture.mapping["pane_pid"], 2, 0, ("› ", "continued draft"),
            ))
            monkeypatch.setattr(terminal_delivery.tmux_support, "capture_pane_frame", frame)
            await app.select_agent(SENDER)
            assert app.selected_agent_id == SENDER
            assert RECIPIENT in app.parked_visible_idle_drafts
            assert not writer.alive
            frame.assert_not_called()

            await app.select_agent(RECIPIENT)
            await app.select_agent(SENDER)
            frame.assert_called_once()
            assert app.selected_agent_id == SENDER
            assert RECIPIENT in app.parked_visible_idle_drafts
            assert fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]

            await app.select_agent(RECIPIENT)
            assert surface.write(b"\r")
            surface.total_pty_bytes += 1
            frame.return_value = terminal_delivery.tmux_support.TmuxPaneFrame(
                fixture.mapping["pane_pid"], 2, 0, ("› ",),
            )
            app.activate_agent_tab("thread-tab")
            await app.select_agent(SENDER)
            assert app.selected_agent_id == SENDER
            assert not app.visible_idle_draft_possible
            assert RECIPIENT not in app.parked_visible_idle_drafts
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.asyncio
async def test_two_parked_drafts_resume_only_the_selected_writer(private_runtime):
    fixture = private_runtime
    fixture.store.upsert_tmux_runtime_mapping(**{
        **fixture.mapping, "entity_id": SENDER, "codex_session_id": SENDER,
        "window_id": "@2", "pane_id": "%8", "pane_pid": 121,
        "session_name": "second-fixture-session",
    })
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert await request_writer(app, True)
            first = surface.process
            assert surface.write(b"first\nline")
            await app.select_agent(SENDER)
            assert await app.set_visible_idle_writer(
                SENDER, app.agent_selection_generation,
                app.embedded_terminal_mapping_identity, True,
            )
            second = surface.process
            assert surface.write(b"second\nline")
            await app.select_agent(RECIPIENT)
            assert set(app.parked_visible_idle_drafts) == {SENDER}
            assert surface.process.argv == first.argv and surface.process.argv != second.argv
            assert surface.process.writes == []
            assert surface.write(b"a\r")
            await app.select_agent(SENDER)
            assert set(app.parked_visible_idle_drafts) == {RECIPIENT}
            assert surface.process.argv == second.argv
            assert surface.process.writes == []
            assert surface.write(b"b\r")
            assert not first.alive and not second.alive
            assert first.writes == [b"first\nline"] and second.writes == [b"second\nline"]
        for entity in (RECIPIENT, SENDER):
            assert not fixture.store.get_tmux_runtime_mapping(entity)["writer_lease_active"]


@pytest.mark.asyncio
async def test_fast_selection_change_keeps_draft_parked_during_attach(private_runtime, monkeypatch):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert await request_writer(app, True)
            assert surface.write(b"draft")
            await app.select_agent(SENDER)
            started, wait, switching = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def delay_layout(_surface):
                started.set()
                await wait.wait()
                return True

            detach = app.detach_embedded_tmux_terminal

            async def observe_detach(**kwargs):
                if started.is_set():
                    switching.set()
                await detach(**kwargs)

            with monkeypatch.context() as patched:
                patched.setattr(app, "wait_for_embedded_terminal_layout", delay_layout)
                patched.setattr(app, "detach_embedded_tmux_terminal", observe_detach)
                resume = asyncio.create_task(app.select_agent(RECIPIENT))
                away = None
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    away = asyncio.create_task(app.select_agent(SENDER))
                    await asyncio.wait_for(switching.wait(), 5)
                finally:
                    wait.set()
                    await asyncio.gather(resume, *([away] if away is not None else []))
            assert app.selected_agent_id == SENDER
            assert not surface.attached and not surface.write(b"wrong target")
            assert RECIPIENT in app.parked_visible_idle_drafts
            assert fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            await app.select_agent(RECIPIENT)
            assert surface.process.writes == []
            assert surface.write(b"continue")


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["foreign_writer", "changed_identity"])
async def test_parked_draft_cannot_write_after_losing_custody(private_runtime, monkeypatch, loss):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert await request_writer(app, True)
            assert surface.write(b"original")
            await app.select_agent(SENDER)
            if loss == "foreign_writer":
                fixture.store.release_tmux_writer_lease(
                    RECIPIENT, client_id=app.tmux_terminal_client_id,
                )
                fixture.store.acquire_tmux_writer_lease(
                    RECIPIENT, client_id="other-client", ttl_seconds=30,
                )
            else:
                fixture.store.upsert_tmux_runtime_mapping(**{
                    **fixture.mapping, "metadata": {"runtime_generation": "g2"},
                })
            acquire = AsyncMock(wraps=app.acquire_visible_terminal_writer)
            monkeypatch.setattr(app, "acquire_visible_terminal_writer", acquire)
            await app.renew_embedded_tmux_writer_lease_if_active()
            await app.select_agent(RECIPIENT)
            assert surface.read_only_client
            assert RECIPIENT in app.parked_visible_idle_drafts
            await surface._on_key(events.Key("z", "z"))
            await surface._on_key(events.Key("enter", None))
            assert surface.process.writes == []
            assert app.visible_idle_input is None
            acquire.assert_not_called()
        if loss == "foreign_writer":
            assert fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_client_id"] == "other-client"


@pytest.mark.asyncio
async def test_interruption_notice_preserves_palette_and_clears_on_empty(private_runtime, monkeypatch):
    fixture = private_runtime
    queue = fixture.open_queue()
    register_messaging_issuer(fixture.daemon, queue)
    command = Mock(return_value=None)
    monkeypatch.setattr(queue.delivery, "latest_message_interruption", command)
    frame = Mock(return_value=terminal_delivery.tmux_support.TmuxPaneFrame(
        120, 2, 0, ("› [Pasted Content 1416 chars]",),
    ))
    monkeypatch.setattr(terminal_delivery.tmux_support, "capture_pane_frame", frame)
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            banner = app.query_one("#tmux-interrupted-delivery", Static)
            await app.refresh_tmux_interruption(RECIPIENT)
            assert not banner.display
            command.assert_called_once_with(RECIPIENT)
            frame.assert_not_called()

            command.return_value = "interrupted-command"
            await app.refresh_tmux_interruption(RECIPIENT, lookup=True)
            assert banner.display and surface.read_only_client
            assert surface.process.writes == []
            assert await request_writer(app, True)
            assert surface.process.writes == []

            frame.return_value = terminal_delivery.tmux_support.TmuxPaneFrame(
                120, 2, 0, ("› ",),
            )
            await app.refresh_tmux_interruption(RECIPIENT)
            assert not banner.display


@pytest.mark.asyncio
async def test_read_only_pane_observation_does_not_require_or_mark_writer(private_runtime):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert surface.read_only_client
            pane = await app.resolve_tmux_observation_pane(RECIPIENT, status=None)
            assert pane.pane_id == fixture.mapping["pane_id"]
            assert not app.visible_idle_draft_possible
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            assert await app.resolve_tmux_send_pane(RECIPIENT, status=None) is None
            assert await request_writer(app, True)
            assert await app.resolve_tmux_observation_pane(RECIPIENT, status=None) == pane
            assert not app.visible_idle_draft_possible


@pytest.mark.asyncio
async def test_revision2_clean_navigation_releases_without_reacquisition(private_runtime):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert await request_writer(app, True)
            writer = surface.process
            app.activate_agent_tab("thread-tab")
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert not writer.alive and not app.visible_idle_draft_possible
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            departed_generation = app.agent_selection_generation
            app.activate_agent_tab("latest-tab")
            await show_target(app)
            returned_reader = surface.process
            await app.detach_terminal_after_latest_exit(departed_generation)
            assert surface.process is returned_reader and surface.attached
            assert surface.read_only_client
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.asyncio
async def test_revision2_partial_write_is_not_retried(private_runtime, monkeypatch):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    writes = []

    def partial_write(process, data):
        writes.append(data)
        process.writes.append(data[:1])
        return 1

    monkeypatch.setattr(FakePty, "write_once", partial_write)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            await pilot.pause()
            surface.on_paste(events.Paste("partial"))
            await asyncio.wait_for(workers[0].wait(), 5)
            assert len(writes) == 1
            assert "Input may be incomplete" in app.visible_idle_input_notice
            assert app.visible_idle_input is None and app.visible_idle_draft_possible
            await app.renew_embedded_tmux_writer_lease_if_active()
            assert len(writes) == 1


@pytest.mark.asyncio
async def test_revision2_lost_draft_readback_cannot_reacquire_or_release(private_runtime, monkeypatch):
    fixture = private_runtime
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon), base_url=SERVER,
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)):
            surface = await show_target(app)
            assert await request_writer(app, True)
            writer = surface.process
            assert surface.write(b"a")
            read = app.fetch_tmux_runtime_mapping
            unavailable = AsyncMock(return_value=None)
            acquire = AsyncMock(wraps=app.acquire_visible_terminal_writer)
            monkeypatch.setattr(app, "acquire_visible_terminal_writer", acquire)
            monkeypatch.setattr(app, "fetch_tmux_runtime_mapping", unavailable)
            await app.renew_embedded_tmux_writer_lease_if_active()
            acquire.assert_not_called()
            assert app.visible_idle_writer_unverified and app.visible_idle_draft_possible
            assert surface.process is writer and writer.alive
            assert not surface.write(b"refused")
            assert fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
            generation = app.agent_selection_generation
            identity = app.embedded_terminal_mapping_identity
            banner = app.query_one("#tmux-writer-warning", Static)
            assert banner.display
            await app.apply_palette_tmux_writer(RECIPIENT, generation, identity, True)
            assert banner.display
            acquire.assert_not_called()
            monkeypatch.setattr(app, "fetch_tmux_runtime_mapping", read)
            await app.apply_palette_tmux_writer(RECIPIENT, generation, identity, True)
            acquire.assert_called_once_with(RECIPIENT)
            assert app.visible_idle_draft_possible and not app.visible_idle_writer_unverified
            assert not banner.display and surface.process is writer and writer.alive
            assert writer.writes == [b"a"]


@pytest.mark.parametrize("phase", ["acquire", "readiness"])
@pytest.mark.asyncio
async def test_takeover_absolute_cutoff_discards_input_and_settles_writer(
    private_runtime, monkeypatch, phase,
):
    fixture = private_runtime
    waiting = asyncio.Event()
    proceed = asyncio.Event()
    expired = asyncio.Event()
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    report = app.report_visible_idle_input
    prove_readiness = app.visible_idle_runtime_is_input_ready

    def mark_expiry(notice):
        report(notice)
        if "Writer takeover expired" in notice:
            expired.set()

    async def gate_acquire(request):
        if phase == "acquire" and request.url.path == WRITER_ROUTE:
            waiting.set()
            await proceed.wait()

    async def gate_readiness(*args):
        if phase == "readiness":
            waiting.set()
            await proceed.wait()
        return await prove_readiness(*args)

    monkeypatch.setattr(app, "report_visible_idle_input", mark_expiry)
    monkeypatch.setattr(app, "visible_idle_runtime_is_input_ready", gate_readiness)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon),
        base_url=SERVER, event_hooks={"request": [gate_acquire]},
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            await pilot.pause()
            await surface._on_key(events.Key("a", "a"))
            batch = app.visible_idle_input
            assert batch is not None
            deadline = batch.deadline
            try:
                await asyncio.wait_for(waiting.wait(), 4)
                held_client = surface.process
                assert fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"] == (
                    phase == "readiness"
                )
                surface.on_paste(events.Paste("queued later"))
                assert batch.deadline == deadline
                await asyncio.wait_for(expired.wait(), 4)
                assert batch.expired and not batch.data
                assert "Input unsent" in app.visible_idle_input_notice
                await surface._on_key(events.Key("b", "b"))
                assert not batch.data and len(workers) == 1
                assert not surface.write(b"direct after expiry")
                assert held_client.writes == []
            finally:
                if phase == "readiness":
                    # Returning the exact visible writer to read-only must
                    # succeed even if the renderer cannot run a refresh yet.
                    monkeypatch.setattr(
                        app, "wait_for_embedded_terminal_layout", AsyncMock(return_value=False),
                    )
                proceed.set()
            await asyncio.wait_for(workers[0].wait(), 5)
            assert app.visible_idle_input is None and batch.expiry_timer.cancelled()
            assert "Writer takeover expired" in app.visible_idle_input_notice
            assert surface.read_only_client and surface.process.writes == []
            assert held_client.writes == []
            assert not app.visible_idle_draft_possible
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]


@pytest.mark.asyncio
async def test_takeover_refuses_observed_ready_to_ready_turn(private_runtime, monkeypatch):
    fixture = private_runtime
    runtime = fixture.daemon.state.codex_runtime
    initial = runtime.observe_protocol(
        RECIPIENT, thread_id=RECIPIENT, method="thread/status/changed",
        params={"status": {"type": "idle"}},
    )
    assert initial["state"] == "ready"
    app = TestTUI(server=SERVER, token=TOKEN, tmux_direct=True)
    workers = watch_takeovers(app, monkeypatch)
    before = asyncio.Event()
    proceed = asyncio.Event()

    async def gate_acquire(request):
        if request.url.path == WRITER_ROUTE:
            before.set()
            await proceed.wait()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.daemon),
        base_url=SERVER, event_hooks={"request": [gate_acquire]},
    ) as client:
        app.api_client = lambda: client
        async with app.run_test(size=(144, 46)) as pilot:
            surface = await show_target(app)
            await pilot.pause()
            await surface._on_key(events.Key("a", "a"))
            try:
                await asyncio.wait_for(before.wait(), 4)
                runtime.observe_protocol(RECIPIENT, thread_id=RECIPIENT, method="turn/started")
                after = runtime.observe_protocol(
                    RECIPIENT, thread_id=RECIPIENT, method="thread/status/changed",
                    params={"status": {"type": "idle"}},
                )
                assert initial["session_id"] == after["session_id"] and after["state"] == "ready"
                assert initial["evidence"]["observed_at"] < after["evidence"]["observed_at"]
                assert fixture.observation["capture"] == "› "
            finally:
                proceed.set()
            await asyncio.wait_for(workers[0].wait(), 5)
            assert "runtime observation changed" in app.visible_idle_input_notice
            assert app.visible_idle_input is None
            assert surface.read_only_client and surface.process.writes == []
            assert not fixture.store.get_tmux_runtime_mapping(RECIPIENT)["writer_lease_active"]
