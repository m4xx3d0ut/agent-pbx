from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid

import pytest
from textual.app import App, ComposeResult
from textual.events import Key, MouseScrollDown, MouseScrollUp

from agent_pbx.terminal.conformance import (
    run_dedicated_tmux_conformance,
    run_outer_tmux_conformance,
)
from agent_pbx.terminal.keys import FunctionKeyPassthroughMap, function_key_sequence
from agent_pbx.terminal.pty import PtyProcess
from agent_pbx.terminal.screen import VirtualTerminal
from agent_pbx.terminal.widget import (
    DEFAULT_CHILD_TERMINAL_HISTORY,
    DEFAULT_TERMINAL_MAX_PAINT_FPS,
    DEFAULT_TMUX_TERMINAL_HISTORY,
    EMBEDDED_SCROLL_MODE_CHILD,
    EMBEDDED_SCROLL_MODE_TMUX,
    PbxTerminalSurface,
    TerminalScrollRequested,
    normalize_terminal_max_paint_fps,
    terminal_key_bytes,
)
from agent_pbx.runtime_tmux import tmux_client_attach_command


@pytest.mark.parametrize("number", range(1, 13))
def test_shift_and_xterm_aliases_translate_to_unmodified_function_key(number: int) -> None:
    mapping = FunctionKeyPassthroughMap()
    semantic = mapping.translate([f"shift+f{number}"])
    alias = mapping.translate([f"f{number + 12}"])
    assert semantic is not None
    assert alias is not None
    assert semantic.child_key == f"f{number}"
    assert alias.sequence == semantic.sequence == function_key_sequence(number)


def test_plain_function_key_is_not_passthrough() -> None:
    assert FunctionKeyPassthroughMap().translate(["f2"]) is None


@pytest.mark.parametrize(
    ("key", "character", "expected"),
    [
        ("enter", None, b"\r"),
        ("escape", None, b"\x1b"),
        ("ctrl+c", None, b"\x03"),
        ("ctrl+j", None, b"\n"),
        ("shift+enter", None, b"\n"),
        ("alt+enter", None, b"\n"),
        ("ctrl+enter", None, b"\n"),
        ("home", None, b"\x1b[H"),
        ("end", None, b"\x1b[F"),
        ("ctrl_left", None, b"\x1b[1;5D"),
        ("ctrl+right", None, b"\x1b[1;5C"),
        ("ctrl+up", None, b"\x1b[1;5A"),
        ("ctrl+down", None, b"\x1b[1;5B"),
        ("ctrl+home", None, b"\x1b[1;5H"),
        ("ctrl+end", None, b"\x1b[1;5F"),
        ("ctrl+delete", None, b"\x1b[3;5~"),
        ("alt+x", None, b"\x1bx"),
        ("@", "@", b"@"),
        ("x", "λ", "λ".encode()),
    ],
)
def test_terminal_key_bytes_cover_control_and_unicode_input(
    key: str,
    character: str | None,
    expected: bytes,
) -> None:
    assert terminal_key_bytes(key, character) == expected


async def test_terminal_surface_routes_wheel_to_typed_tmux_scroll_request() -> None:
    requests: list[tuple[int, int]] = []

    class FakeProcess:
        alive = True

        def write(self, _data: bytes) -> None:
            raise AssertionError("tmux-owned wheel must not reach the child PTY")

        def close(self) -> None:
            self.alive = False

    class TerminalApp(App[None]):
        def compose(self) -> ComposeResult:
            yield PbxTerminalSurface(id="terminal")

        def on_terminal_scroll_requested(
            self,
            event: TerminalScrollRequested,
        ) -> None:
            requests.append((event.direction, event.ticks))

    app = TerminalApp()
    async with app.run_test() as pilot:
        surface = app.query_one("#terminal", PbxTerminalSurface)
        surface.process = FakeProcess()  # type: ignore[assignment]
        surface.target = "server:%7"
        surface.on_mouse_scroll_up(
            MouseScrollUp(surface, 0, 0, 0, -3, 0, False, False, False)
        )
        surface.on_mouse_scroll_down(
            MouseScrollDown(surface, 0, 0, 0, 2, 0, False, False, False)
        )
        await surface._on_key(Key("pageup", None))
        await surface._on_key(Key("shift+pageup", None))
        await pilot.pause()

    assert requests[:2] == [(-1, 3), (1, 2)]
    assert requests[2][0] == -1
    assert requests[2][1] >= 1
    assert requests[3][0] == -1
    assert requests[3][1] >= 1


async def test_terminal_surface_child_scroll_mode_forwards_page_keys() -> None:
    written: list[bytes] = []

    class FakeProcess:
        alive = True

        def write(self, data: bytes) -> None:
            written.append(data)

        def close(self) -> None:
            self.alive = False

    class TerminalApp(App[None]):
        def compose(self) -> ComposeResult:
            yield PbxTerminalSurface(id="terminal")

    app = TerminalApp()
    async with app.run_test():
        surface = app.query_one("#terminal", PbxTerminalSurface)
        surface.process = FakeProcess()  # type: ignore[assignment]
        surface.target = "server:%7"
        surface.set_scroll_mode(EMBEDDED_SCROLL_MODE_CHILD)
        await surface._on_key(Key("pageup", None))
        await surface._on_key(Key("pagedown", None))

    assert written == [b"\x1b[5~", b"\x1b[6~"]


async def test_terminal_surface_child_mode_and_shift_wheel_forward_mouse_bytes() -> None:
    written: list[bytes] = []

    class FakeProcess:
        alive = True

        def write(self, data: bytes) -> None:
            written.append(data)

        def close(self) -> None:
            self.alive = False

    class TerminalApp(App[None]):
        def compose(self) -> ComposeResult:
            yield PbxTerminalSurface(id="terminal")

    app = TerminalApp()
    async with app.run_test():
        surface = app.query_one("#terminal", PbxTerminalSurface)
        surface.process = FakeProcess()  # type: ignore[assignment]
        surface.target = "server:%7"
        surface.set_scroll_mode(EMBEDDED_SCROLL_MODE_CHILD)
        surface.on_mouse_scroll_up(
            MouseScrollUp(surface, 0, 0, 0, -1, 0, False, False, False)
        )
        surface.set_scroll_mode("tmux")
        surface.on_mouse_scroll_down(
            MouseScrollDown(surface, 1, 2, 0, 1, 0, True, False, False)
        )

    assert written == [b"\x1b[<64;1;1M", b"\x1b[<69;2;3M"]


def test_pty_and_virtual_terminal_stream_and_resize() -> None:
    terminal = VirtualTerminal(40, 8)
    with PtyProcess(
        ["/bin/sh", "-c", "printf '\\033[31mhello\\033[0m\\nworld\\n'; sleep 0.1"],
        columns=40,
        rows=8,
    ) as process:
        terminal.feed(process.read_available(timeout=1.0))
        assert "hello" in "\n".join(terminal.snapshot().lines)
        process.resize(60, 12)
        terminal.resize(60, 12)
    assert terminal.snapshot().columns == 60
    assert terminal.snapshot().rows == 12


def test_pty_resize_notifies_child_process_group() -> None:
    with PtyProcess(
        [
            sys.executable,
            "-c",
            "import os, signal\n"
            "def resized(*_args):\n"
            "    size = os.get_terminal_size()\n"
            "    os.write(1, f'{size.lines} {size.columns}\\n'.encode())\n"
            "signal.signal(signal.SIGWINCH, resized)\n"
            "print('READY', flush=True)\n"
            "while True:\n"
            "    signal.pause()\n",
        ],
        columns=40,
        rows=8,
    ) as process:
        assert b"READY" in process.read_available(timeout=1.0)
        process.resize(60, 12)
        output = process.read_available(timeout=1.0)
    assert b"12 60" in output


def test_virtual_terminal_ignores_private_device_status_queries() -> None:
    terminal = VirtualTerminal(40, 8)
    terminal.feed(b"before\x1b[?996nafter")
    assert "beforeafter" in "\n".join(terminal.snapshot().lines)


def test_virtual_terminal_scrolls_only_the_active_margin_region() -> None:
    terminal = VirtualTerminal(24, 6)
    terminal.feed(
        b"\x1b[1;1Hone"
        b"\x1b[2;1Htwo"
        b"\x1b[3;1H/status"
        b"\x1b[4;1H/statusline"
        b"\x1b[5;1H> /sta"
        b"\x1b[6;1Hfooter"
        b"\x1b[3;5r"
        b"\x1b[3S"
    )
    lines = terminal.snapshot().lines
    assert lines[0].startswith("one")
    assert lines[1].startswith("two")
    assert not lines[2].strip()
    assert not lines[3].strip()
    assert not lines[4].strip()
    assert lines[5].startswith("footer")


def test_virtual_terminal_scroll_down_preserves_rows_outside_margins() -> None:
    terminal = VirtualTerminal(24, 6)
    terminal.feed(
        b"\x1b[1;1Hone"
        b"\x1b[2;1Htwo"
        b"\x1b[3;1Hthree"
        b"\x1b[4;1Hfour"
        b"\x1b[5;1Hfive"
        b"\x1b[6;1Hfooter"
        b"\x1b[2;5r"
        b"\x1b[2T"
    )
    lines = terminal.snapshot().lines
    assert lines[0].startswith("one")
    assert not lines[1].strip()
    assert not lines[2].strip()
    assert lines[3].startswith("two")
    assert lines[4].startswith("three")
    assert lines[5].startswith("footer")


def test_terminal_surface_batches_contiguous_style_runs() -> None:
    surface = PbxTerminalSurface()
    surface.terminal = VirtualTerminal(40, 4)
    surface.terminal.feed(
        b"\x1b[1;1H\x1b[31mred-red-red\x1b[32mgreen-green\x1b[0m"
        b"\x1b[2;1Hplain text"
    )

    rendered = surface.render()

    assert rendered.plain.splitlines()[0].startswith("red-red-redgreen-green")
    assert rendered.plain.splitlines()[1].startswith("plain text")
    assert len(rendered.spans) < surface.terminal.columns


def test_terminal_surface_preserves_reverse_cursor_style() -> None:
    surface = PbxTerminalSurface()
    surface.terminal = VirtualTerminal(10, 2)
    surface.terminal.feed(b"abc")

    normal_key = surface._rich_style_key(
        surface.terminal.screen.buffer[0][surface.terminal.screen.cursor.x]
    )
    cursor_key = surface._rich_style_key(
        surface.terminal.screen.buffer[0][surface.terminal.screen.cursor.x],
        cursor=True,
    )

    assert normal_key[5] is False
    assert cursor_key[5] is True
    assert surface._rich_style(None) is surface._rich_style(None)


def test_terminal_surface_reuses_clean_rendered_rows() -> None:
    surface = PbxTerminalSurface()
    surface.terminal = VirtualTerminal(30, 4)
    surface.terminal.feed(b"\x1b[1;1Hfirst\x1b[2;1Hsecond")
    surface.render()
    cached = dict(surface._rendered_rows)

    surface.terminal.feed(b"\x1b[2;1Hchanged")
    rendered = surface.render()

    assert rendered.plain.splitlines()[0].startswith("first")
    assert rendered.plain.splitlines()[1].startswith("changed")
    assert surface._rendered_rows[0] is cached[0]
    assert surface._rendered_rows[1] is not cached[1]


def test_terminal_surface_reuses_dirty_row_when_final_cells_are_unchanged() -> None:
    surface = PbxTerminalSurface()
    surface.terminal = VirtualTerminal(30, 4)
    surface.terminal.feed(b"\x1b[1;1Hstable")
    surface.render()
    cached = surface._rendered_rows[0]

    surface.terminal.feed(b"\x1b[1;1Hstable")
    surface.render()

    assert surface._rendered_rows[0] is cached
    assert surface.performance_snapshot().rows_reused >= surface.terminal.rows


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, DEFAULT_TERMINAL_MAX_PAINT_FPS),
        ("bad", DEFAULT_TERMINAL_MAX_PAINT_FPS),
        (1, 5.0),
        (15, 15.0),
        (120, 60.0),
    ],
)
def test_terminal_paint_rate_is_bounded(value: object, expected: float) -> None:
    assert normalize_terminal_max_paint_fps(value) == expected


def test_terminal_history_follows_scrollback_owner() -> None:
    tmux_surface = PbxTerminalSurface(scroll_mode=EMBEDDED_SCROLL_MODE_TMUX)
    child_surface = PbxTerminalSurface(scroll_mode=EMBEDDED_SCROLL_MODE_CHILD)
    explicit_surface = PbxTerminalSurface(
        scroll_mode=EMBEDDED_SCROLL_MODE_TMUX,
        history=777,
    )

    assert tmux_surface.history == DEFAULT_TMUX_TERMINAL_HISTORY
    assert child_surface.history == DEFAULT_CHILD_TERMINAL_HISTORY
    assert explicit_surface.history == 777

    tmux_surface.set_scroll_mode(EMBEDDED_SCROLL_MODE_CHILD)
    assert tmux_surface.history == DEFAULT_CHILD_TERMINAL_HISTORY


def test_terminal_surface_coalesces_burst_paints_and_flushes_final_frame() -> None:
    surface = PbxTerminalSurface(max_paint_fps=10)
    refreshes: list[float] = []
    surface.refresh = lambda *args, **kwargs: refreshes.append(1.0)  # type: ignore[method-assign]

    surface._request_terminal_paint(now=1.0)
    surface._request_terminal_paint(now=1.02)
    surface._request_terminal_paint(now=1.05)

    assert len(refreshes) == 1
    assert surface._flush_pending_terminal_paint(now=1.09) is False
    assert surface._flush_pending_terminal_paint(now=1.10) is True
    assert len(refreshes) == 2
    snapshot = surface.performance_snapshot()
    assert snapshot.paint_requests == 3
    assert snapshot.paint_suppressed == 2


def test_terminal_surface_reports_poll_feed_paint_and_render_metrics() -> None:
    chunks = [b"\x1b[1;1Hfirst\x1b[2;1Hsecond", b""]

    class FakeProcess:
        alive = True
        columns = 80
        rows = 24

        def read_available(self, **_kwargs: object) -> bytes:
            return chunks.pop(0)

        def resize(self, columns: int, rows: int) -> None:
            self.columns = columns
            self.rows = rows

    surface = PbxTerminalSurface()
    surface.process = FakeProcess()  # type: ignore[assignment]
    surface.target = "diagnostic:%1"
    surface.reset_performance_metrics()

    surface.poll_pty()
    surface.render()
    surface.render()
    snapshot = surface.performance_snapshot()

    assert snapshot.poll_count == 1
    assert snapshot.polls_with_output == 1
    assert snapshot.pty_bytes == len(b"\x1b[1;1Hfirst\x1b[2;1Hsecond")
    assert snapshot.feed_batches == 1
    assert snapshot.paint_requests == 1
    assert snapshot.paint_suppressed == 0
    assert snapshot.render_calls == 2
    assert snapshot.rows_rendered >= surface.terminal.rows
    assert snapshot.rows_reused >= surface.terminal.rows
    assert snapshot.read_seconds >= 0
    assert snapshot.feed_seconds >= 0
    assert snapshot.render_seconds >= 0


def test_terminal_surface_transition_covers_stale_frame_and_blocks_input() -> None:
    written: list[bytes] = []

    class FakeProcess:
        alive = True

        def write(self, data: bytes) -> None:
            written.append(data)

    surface = PbxTerminalSurface()
    surface.terminal = VirtualTerminal(30, 4)
    surface.terminal.feed(b"stale agent frame")
    surface.process = FakeProcess()  # type: ignore[assignment]
    surface.target = "server:%7"

    surface.begin_transition("Switching native terminal to agent-b...")

    assert surface.transitioning is True
    assert "Switching native terminal to agent-b" in surface.render().plain
    assert "stale agent frame" not in surface.render().plain
    assert surface.write(b"unsafe") is False
    assert written == []

    surface.end_transition()
    assert surface.transitioning is False
    assert "stale agent frame" in surface.render().plain


async def test_terminal_surface_streams_input_and_resizes() -> None:
    class TerminalApp(App[None]):
        def compose(self) -> ComposeResult:
            yield PbxTerminalSurface(id="terminal", poll_interval=0.01)

    app = TerminalApp()
    async with app.run_test() as pilot:
        surface = app.query_one("#terminal", PbxTerminalSurface)
        surface.attach(
            [
                "/bin/sh",
                "-c",
                "printf 'READY\\n'; IFS= read -r line; printf 'GOT:%s\\n' \"$line\"; sleep .1",
            ],
            target="test-shell",
        )
        await pilot.pause(0.1)
        assert "READY" in surface.render().plain
        assert surface.write(b"hello\r") is True
        await pilot.pause(0.15)
        assert "GOT:hello" in surface.render().plain
        await pilot.resize_terminal(100, 30)
        await pilot.pause()
        assert surface.terminal.columns == surface.size.width
        assert surface.terminal.rows == surface.size.height
        assert surface.process is not None
        surface.terminal.resize(20, 5)
        surface.process.resize(20, 5)
        surface.poll_pty()
        assert surface.terminal.columns == surface.size.width
        assert surface.terminal.rows == surface.size.height
        assert surface.process.columns == surface.size.width
        assert surface.process.rows == surface.size.height


async def test_terminal_surface_uses_renderer_term_instead_of_outer_term() -> None:
    class TerminalApp(App[None]):
        def compose(self) -> ComposeResult:
            yield PbxTerminalSurface(id="terminal", poll_interval=0.01)

    app = TerminalApp()
    async with app.run_test() as pilot:
        surface = app.query_one("#terminal", PbxTerminalSurface)
        surface.attach(
            ["/bin/sh", "-c", "printf '%s' \"$TERM\"; sleep .1"],
            target="test-shell",
            env={**os.environ, "TERM": "screen-256color"},
        )
        await pilot.pause(0.1)
        assert "xterm-256color" in surface.render().plain


async def test_hidden_terminal_surface_retains_last_live_geometry() -> None:
    class TerminalApp(App[None]):
        CSS = """
        #terminal {
            display: block;
            width: 1fr;
            height: 1fr;
        }
        Screen.hidden #terminal {
            display: none;
        }
        """

        def compose(self) -> ComposeResult:
            yield PbxTerminalSurface(id="terminal", poll_interval=0.01)

    app = TerminalApp()
    async with app.run_test(size=(120, 32)) as pilot:
        surface = app.query_one("#terminal", PbxTerminalSurface)
        surface.attach(["/bin/sh", "-c", "sleep 30"], target="test-shell")
        await pilot.pause(0.1)
        assert surface.process is not None
        live_geometry = (surface.process.columns, surface.process.rows)
        assert live_geometry == (surface.size.width, surface.size.height)

        app.screen.add_class("hidden")
        app.refresh(layout=True)
        await pilot.pause(0.1)
        assert surface.size.width == 0
        assert surface.size.height == 0

        surface.poll_pty()
        assert (surface.process.columns, surface.process.rows) == live_geometry


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux unavailable")
def test_normal_tmux_client_conformance_on_dedicated_server() -> None:
    result = run_dedicated_tmux_conformance()
    assert result.ok
    assert result.pty_bytes > 0


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux unavailable")
def test_disposable_client_restart_keeps_runtime_session_alive() -> None:
    tmux = shutil.which("tmux") or "tmux"
    socket = f"agent-pbx-client-restart-{uuid.uuid4().hex[:10]}"
    prefix = [tmux, "-L", socket, "-f", "/dev/null"]
    subprocess.run(
        [*prefix, "new-session", "-d", "-s", "runtime"],
        check=True,
        capture_output=True,
    )
    first: PtyProcess | None = None
    second: PtyProcess | None = None
    env = dict(os.environ)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env.setdefault("TERM", "xterm-256color")
    try:
        runtime_identity = subprocess.run(
            [
                *prefix,
                "display-message",
                "-p",
                "-t",
                "runtime:0.0",
                "#{pane_pid}:#{pane_start_command}",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        first = PtyProcess(
            [*prefix, "attach-session", "-t", "runtime"], env=env
        ).start()
        first.read_available(timeout=0.25)
        first.close()
        first = None
        assert subprocess.run(
            [*prefix, "has-session", "-t", "runtime"], capture_output=True
        ).returncode == 0
        assert (
            subprocess.run(
                [
                    *prefix,
                    "display-message",
                    "-p",
                    "-t",
                    "runtime:0.0",
                    "#{pane_pid}:#{pane_start_command}",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            == runtime_identity
        )
        second = PtyProcess(
            [*prefix, "attach-session", "-t", "runtime"], env=env
        ).start()
        output = second.read_available(timeout=0.25)
        assert second.alive, output.decode("utf-8", errors="replace")
        assert (
            subprocess.run(
                [
                    *prefix,
                    "display-message",
                    "-p",
                    "-t",
                    "runtime:0.0",
                    "#{pane_pid}:#{pane_start_command}",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            == runtime_identity
        )
    finally:
        if first is not None:
            first.close()
        if second is not None:
            second.close()
        subprocess.run([*prefix, "kill-server"], capture_output=True)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux unavailable")
def test_mapped_tmux_client_attaches_to_exact_window_and_pane() -> None:
    tmux = shutil.which("tmux") or "tmux"
    socket_path = f"/tmp/agent-pbx-target-{uuid.uuid4().hex[:10]}.sock"
    prefix = [tmux, "-S", socket_path, "-f", "/dev/null"]
    process: PtyProcess | None = None
    try:
        subprocess.run(
            [*prefix, "new-session", "-d", "-s", "runtime", "sleep 30"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                *prefix,
                "new-window",
                "-d",
                "-t",
                "runtime:",
                "-n",
                "wanted",
                "sleep 30",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [*prefix, "split-window", "-d", "-t", "runtime:wanted", "sleep 30"],
            check=True,
            capture_output=True,
        )
        selected = subprocess.run(
            [
                *prefix,
                "list-panes",
                "-t",
                "runtime:wanted",
                "-F",
                "#{window_id}\t#{pane_id}",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip().splitlines()[-1].split("\t")
        window_id, pane_id = selected
        env = dict(os.environ)
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        env["TERM"] = "xterm-256color"
        process = PtyProcess(
            tmux_client_attach_command(
                {
                    "socket_path": socket_path,
                    "session_name": "runtime",
                    "window_id": window_id,
                    "pane_id": pane_id,
                    "tmux_bin": tmux,
                }
            ),
            env=env,
            columns=111,
            rows=37,
        ).start()
        for _ in range(20):
            client = subprocess.run(
                [*prefix, "list-clients", "-F", "#{window_id}\t#{pane_id}"],
                capture_output=True,
                text=True,
            ).stdout.strip()
            if client:
                break
            time.sleep(0.05)
        assert process.alive
        assert client == f"{window_id}\t{pane_id}"
        process.resize(93, 29)
        resized = ""
        for _ in range(20):
            resized = subprocess.run(
                [
                    *prefix,
                    "list-clients",
                    "-F",
                    "#{client_width}x#{client_height}",
                ],
                capture_output=True,
                text=True,
            ).stdout.strip()
            if resized == "93x29":
                break
            time.sleep(0.05)
        assert resized == "93x29"
    finally:
        if process is not None:
            process.close()
        subprocess.run([*prefix, "kill-server"], capture_output=True)


@pytest.mark.skipif(
    not __import__("os").getenv("AGENT_PBX_TEST_OUTER_TMUX"),
    reason="outer tmux mutation requires explicit test opt-in",
)
@pytest.mark.serial
def test_normal_tmux_client_conformance_on_outer_server() -> None:
    assert run_outer_tmux_conformance().ok
