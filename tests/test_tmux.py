from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from agent_pbx import tmux


@pytest.fixture(autouse=True)
def isolate_tmux_binary_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host-managed tmux selection out of command-construction tests."""

    monkeypatch.delenv("AGENT_PBX_TMUX_BIN", raising=False)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("%7 123 2 1 1 0", tmux.TmuxPaneFrame(123, 2, 1, ("output", "› "))),
        ("%8 123 2 1 1 0", None),
        ("%7 123 2 1 0 0", None),
        ("%7 123 2 1 1 1", None),
    ],
)
def test_capture_pane_frame_checks_exact_live_cursor(monkeypatch, header, expected):
    def run(args, **kwargs):
        assert args[:3] == ["/trusted/tmux", "-S", "/trusted/socket"]
        assert args[3:7] == ["display-message", "-p", "-t", "%7"]
        assert args[-6:] == [";", "capture-pane", "-p", "-e", "-t", "%7"]
        assert kwargs["timeout"] == 2
        return subprocess.CompletedProcess(args, 0, f"{header}\noutput\n› \n")

    monkeypatch.setattr(subprocess, "run", run)
    assert tmux.capture_pane_frame(
        "%7", tmux_bin="/trusted/tmux", socket_path="/trusted/socket"
    ) == expected


@pytest.mark.parametrize("submit_fails", [False, True])
def test_managed_submit_addresses_the_pane_without_send_keys(monkeypatch, submit_fails):
    monkeypatch.setattr(tmux, "exit_pane_mode", lambda *_args, **_kw: False)
    calls, stages, buffers = [], [], {}

    def run(args, **kwargs):
        assert args[:3] == ["/trusted/tmux", "-S", "/trusted/socket"]
        verb = args[3]
        calls.append((verb, args[4:]))
        if verb == "load-buffer":
            buffers[args[5]] = kwargs["input"]
        if verb == "paste-buffer" and "-p" not in args and submit_fails:
            raise subprocess.CalledProcessError(1, args, stderr="can't find pane: %7")
        return subprocess.CompletedProcess(args, 0, "%7 0 0 0\n")

    monkeypatch.setattr(subprocess, "run", run)

    def send():
        return tmux.send_text(
            "%7", "harmless fixture", tmux_bin="/trusted/tmux",
            socket_path="/trusted/socket", submit_delay_seconds=0,
            on_delivery_stage=stages.append,
        )

    if submit_fails:
        with pytest.raises(tmux.TmuxDeliveryError) as failure:
            send()
        assert (failure.value.stage, failure.value.diagnostic, failure.value.exit_code) == (
            "submit_started", "pane_missing", 1,
        )
    else:
        assert send() is False
    pastes = [args for verb, args in calls if verb == "paste-buffer"]
    assert {verb for verb, _ in calls} == {"display-message", "load-buffer", "paste-buffer"} | (
        {"delete-buffer"} if submit_fails else set()
    )
    assert [buffers[args[args.index("-b") + 1]] for args in pastes] == ["harmless fixture", "\n"]
    assert ["-p" in args for args in pastes] == [True, False]
    assert all(args[-2:] == ["-t", "%7"] for args in pastes)
    assert stages == ["paste_started", "paste_accepted", "submit_started"] + (
        [] if submit_fails else ["submit_sent"]
    )


def test_tmux_parse_pane_line() -> None:
    pane = tmux.parse_pane_line(
        "agent-pbx\t0\t2\t%76\t1\tnode\tagent-pbx\t/home/me/agent-pbx\t142\t45\t2640\toperator-0"
    )

    assert pane is not None
    assert pane.target_label == "agent-pbx:0.2"
    assert pane.pane_id == "%76"
    assert pane.active is True
    assert pane.current_command == "node"
    assert pane.cwd == "/home/me/agent-pbx"
    assert pane.width == 142
    assert pane.height == 45
    assert pane.history_size == 2640
    assert pane.window_name == "operator-0"


def test_tmux_parse_pane_line_keeps_legacy_output_compatible() -> None:
    pane = tmux.parse_pane_line(
        "agent-pbx\t0\t2\t%76\t1\tnode\tagent-pbx\t/home/me/agent-pbx\t142\t45\t2640"
    )

    assert pane is not None
    assert pane.window_name == ""


def test_tmux_parse_pane_line_includes_terminal_and_attachment_state() -> None:
    pane = tmux.parse_pane_line(
        "operators\t2\t0\t%88\t1\tcodex\toperator-5\t/tmp/project\t160\t48\t900\toperator-5\t1\t0\t@42"
    )

    assert pane is not None
    assert pane.window_name == "operator-5"
    assert pane.alternate_on is True
    assert pane.session_attached == 0
    assert pane.window_id == "@42"


def test_tmux_choose_pane_for_agent_prefers_matching_codex_pane() -> None:
    agent = {
        "agent_id": "codex-main",
        "project": "agent-pbx",
        "metadata": {"cwd": "/home/me/agent-pbx"},
    }
    panes = [
        tmux.TmuxPane("s", "0", "0", "%1", False, "nvim", "nvim", "/home/me/agent-pbx", 80, 20, 100),
        tmux.TmuxPane("s", "0", "1", "%2", True, "node", "agent-pbx", "/home/me/agent-pbx", 80, 20, 100),
        tmux.TmuxPane("s", "1", "0", "%3", True, "node", "other", "/home/me/other", 80, 20, 100),
    ]

    assert tmux.choose_pane_for_agent(panes, agent) == panes[1]


def test_tmux_choose_pane_for_agent_returns_none_for_ties() -> None:
    agent = {
        "agent_id": "codex-main",
        "project": "agent-pbx",
        "metadata": {"cwd": "/home/me/agent-pbx"},
    }
    panes = [
        tmux.TmuxPane("s", "0", "1", "%1", True, "node", "agent-pbx", "/home/me/agent-pbx", 80, 20, 100),
        tmux.TmuxPane("s", "0", "2", "%2", False, "node", "agent-pbx", "/home/me/agent-pbx", 80, 20, 100),
    ]

    assert tmux.choose_pane_for_agent(panes, agent) is None


def test_tmux_pane_matches_agent_validates_cwd_or_project() -> None:
    agent = {
        "agent_id": "codex-main",
        "project": "agent-pbx",
        "metadata": {"cwd": "/home/me/agent-pbx"},
    }
    cwd_match = tmux.TmuxPane(
        "s", "0", "1", "%1", True, "node", "codex", "/home/me/agent-pbx", 80, 20, 100
    )
    project_match = tmux.TmuxPane(
        "s", "0", "2", "%2", True, "zsh", "agent-pbx", "/tmp", 80, 20, 100
    )
    stale = tmux.TmuxPane(
        "s", "0", "3", "%3", True, "zsh", "shell", "/home/me/other", 80, 20, 100
    )

    assert tmux.pane_matches_agent(cwd_match, agent) is True
    assert tmux.pane_matches_agent(project_match, agent) is True
    assert tmux.pane_matches_agent(stale, agent) is False


def test_tmux_choose_pane_uses_repo_hints_when_cwd_is_stale() -> None:
    agent = {
        "agent_id": "codex-k1s-workerbee-private",
        "project": "k1s-workerbee-private",
        "metadata": {
            "cwd": "/home/me/git/agent-pbx",
            "repo": "/home/me/git/k1s-wt/k1s-workerbee-private",
            "repos": ["/home/me/git/k1s-wt/k1s-private"],
        },
    }
    stale_cwd_pane = tmux.TmuxPane(
        "agent-pbx",
        "0",
        "0",
        "%1",
        False,
        "node",
        "agent-pbx",
        "/home/me/git/agent-pbx",
        80,
        20,
        100,
    )
    caller_pane = tmux.TmuxPane(
        "k1s",
        "1",
        "5",
        "%135",
        True,
        "node",
        "k1s-workerbee-private",
        "/home/me/git/k1s-wt/k1s-workerbee-private",
        80,
        20,
        100,
    )

    assert (
        tmux.choose_pane_for_agent([stale_cwd_pane, caller_pane], agent)
        == caller_pane
    )
    assert tmux.pane_matches_agent(caller_pane, agent) is True


def test_tmux_list_and_capture_use_expected_commands(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "list-panes":
            return subprocess.CompletedProcess(
                args,
                0,
                "s\t0\t1\t%1\t0\tnode\tagent\t/tmp/project\t80\t24\t200\tagent\n",
                "",
            )
        if args[1] == "capture-pane":
            return subprocess.CompletedProcess(args, 0, "line 1\nline 2\n", "")
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    panes = tmux.list_panes()
    captured = tmux.capture_pane("%1", lines=25)

    assert panes[0].pane_id == "%1"
    assert captured == "line 1\nline 2"
    assert calls[0][:3] == ["tmux", "list-panes", "-a"]
    assert calls[1] == ["tmux", "capture-pane", "-p", "-J", "-S", "-25", "-t", "%1"]


@pytest.mark.parametrize(
    ("sessions_status", "sessions_stdout", "sessions_stderr", "empty"),
    [
        (0, "", "", True),
        (1, "", "no server running on /run/test.sock\n", False),
        (0, "$0\n", "", False),
    ],
)
def test_tmux_no_current_target_requires_confirmed_empty_server(
    monkeypatch, sessions_status, sessions_stdout, sessions_stderr, empty
) -> None:
    prefix = ["tmux", "-S", "/run/test.sock"]
    calls = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[3] == "list-panes":
            raise subprocess.CalledProcessError(1, args, stderr="no current target\n")
        return subprocess.CompletedProcess(args, sessions_status, sessions_stdout, sessions_stderr)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    if empty:
        assert tmux.list_panes(socket_path="/run/test.sock") == []
    else:
        with pytest.raises(subprocess.CalledProcessError, match="list-panes"):
            tmux.list_panes(socket_path="/run/test.sock")
    assert calls == [
        [*prefix, "list-panes", "-a", "-F", tmux.TMUX_PANE_FORMAT],
        [*prefix, "list-sessions", "-F", "#{session_id}"],
    ]


def test_tmux_capture_zero_lines_uses_visible_pane(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "visible\n", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    captured = tmux.capture_pane("%1", lines=0)

    assert captured == "visible"
    assert calls == [["tmux", "capture-pane", "-p", "-J", "-S", "0", "-t", "%1"]]


def test_tmux_capture_options_use_expected_flags(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "alternate\n", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    captured = tmux.capture_pane(
        "%1",
        lines=0,
        join_wrapped=False,
        alternate_screen=True,
        copy_mode=True,
        preserve_trailing_spaces=True,
    )

    assert captured == "alternate"
    assert calls == [
        ["tmux", "capture-pane", "-p", "-a", "-M", "-N", "-S", "0", "-t", "%1"]
    ]


def test_tmux_launch_pane_injects_environment(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "has-session":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[1] == "new-session":
            return subprocess.CompletedProcess(args, 0, "%42\n", "")
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    pane_id = tmux.launch_pane(
        session_name="operators",
        window_name="operator-0",
        command="codex",
        cwd="/tmp/project",
        env={"AGENT_PBX_TOKEN": "secret", "AGENT_PBX_MCP_URL": "http://pbx/mcp"},
    )

    assert pane_id == "%42"
    assert calls[0] == ["tmux", "has-session", "-t", "=operators"]
    assert calls[1] == [
        "tmux",
        "new-session",
        "-d",
        "-P",
        "-F",
        "#{pane_id}",
        "-s",
        "operators",
        "-n",
        "operator-0",
        "-c",
        "/tmp/project",
        "-e",
        "AGENT_PBX_TOKEN=secret",
        "-e",
        "AGENT_PBX_MCP_URL=http://pbx/mcp",
        "codex",
    ]


def test_tmux_launch_pane_sets_initial_detached_geometry(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "has-session":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[1] == "new-session":
            return subprocess.CompletedProcess(args, 0, "%42\n", "")
        if args[1] == "display-message":
            return subprocess.CompletedProcess(args, 0, "0\n", "")
        if args[1] == "resize-window":
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.launch_pane(
        session_name="operators",
        window_name="operator-5",
        command="codex",
        width=160,
        height=48,
    ) == "%42"
    assert calls[1][-5:] == ["-x", "160", "-y", "48", "codex"]
    assert calls[-1] == [
        "tmux",
        "resize-window",
        "-t",
        "%42",
        "-x",
        "160",
        "-y",
        "48",
    ]


def test_tmux_launch_pane_resizes_existing_detached_session(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "has-session":
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[1] == "new-window":
            return subprocess.CompletedProcess(args, 0, "%43\n", "")
        if args[1] == "display-message":
            return subprocess.CompletedProcess(args, 0, "0\n", "")
        if args[1] == "resize-window":
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.launch_pane(
        session_name="operators",
        window_name="operator-6",
        command="codex",
        width=160,
        height=48,
    ) == "%43"
    assert calls[0] == ["tmux", "has-session", "-t", "=operators"]
    assert calls[1][calls[1].index("-t") + 1] == "=operators"
    assert calls[-1] == [
        "tmux",
        "resize-window",
        "-t",
        "%43",
        "-x",
        "160",
        "-y",
        "48",
    ]


def test_tmux_launch_pane_does_not_resize_attached_session(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "has-session":
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[1] == "new-window":
            return subprocess.CompletedProcess(args, 0, "%44\n", "")
        if args[1] == "display-message":
            return subprocess.CompletedProcess(args, 0, "1\n", "")
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.launch_pane(
        session_name="operators",
        window_name="operator-7",
        command="codex",
        width=160,
        height=48,
    ) == "%44"
    assert all(call[1] != "resize-window" for call in calls)


def test_tmux_pane_open_rollout_paths_follows_process_tree(tmp_path, monkeypatch) -> None:
    proc_root = tmp_path / "proc"
    codex_home = tmp_path / "codex"
    rollout = codex_home / "sessions" / "2026" / "10" / "02" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("{}\n", encoding="utf-8")
    unrelated = tmp_path / "other.jsonl"
    unrelated.write_text("{}\n", encoding="utf-8")
    for pid, parent in ((100, 1), (101, 100), (102, 9)):
        root = proc_root / str(pid)
        (root / "fd").mkdir(parents=True)
        (root / "status").write_text(f"Name:\ttest\nPPid:\t{parent}\n", encoding="utf-8")
    (proc_root / "101" / "fd" / "3").symlink_to(rollout)
    (proc_root / "101" / "fd" / "4").symlink_to(unrelated)
    pane_lookup: dict[str, object] = {}

    def fake_pane_root_pid(target: str, **kwargs: object) -> int:
        pane_lookup["target"] = target
        pane_lookup.update(kwargs)
        return 100

    monkeypatch.setattr(tmux, "pane_root_pid", fake_pane_root_pid)

    assert tmux.pane_open_rollout_paths(
        "%42",
        codex_home=codex_home,
        tmux_bin="/opt/pbx/tmux-3.7c",
        socket_path="/tmp/pbx.sock",
        proc_root=proc_root,
    ) == (Path(rollout),)
    assert pane_lookup == {
        "target": "%42",
        "tmux_bin": "/opt/pbx/tmux-3.7c",
        "socket_path": "/tmp/pbx.sock",
    }


def test_process_tree_has_codex_uses_descendant_executable_identity(tmp_path) -> None:
    proc_root = tmp_path / "proc"

    def add_process(pid: int, parent: int, name: str) -> None:
        root = proc_root / str(pid)
        root.mkdir(parents=True)
        (root / "status").write_text(
            f"Name:\t{name}\nPPid:\t{parent}\n",
            encoding="utf-8",
        )
        (root / "comm").write_text(f"{name}\n", encoding="utf-8")
        (root / "exe").symlink_to(f"/usr/bin/{name}")

    add_process(100, 1, "sh")
    add_process(101, 100, "node")
    add_process(102, 101, "codex")
    add_process(200, 1, "sh")
    add_process(201, 1, "codex-code-mode")
    add_process(202, 200, "my-codex-helper")

    assert tmux.process_tree_has_codex(100, proc_root=proc_root) is True
    assert tmux.process_tree_has_codex(200, proc_root=proc_root) is False


def test_tmux_kill_pane_uses_target(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    tmux.kill_pane("%42")

    assert calls == [["tmux", "kill-pane", "-t", "%42"]]


def test_tmux_respawn_pane_preserves_target_and_injects_environment(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    tmux.respawn_pane(
        "%42",
        command="codex resume session-1",
        cwd="/tmp/project",
        env={"AGENT_PBX_TOKEN": "secret"},
    )

    assert calls == [
        [
            "tmux",
            "respawn-pane",
            "-k",
            "-t",
            "%42",
            "-c",
            "/tmp/project",
            "-e",
            "AGENT_PBX_TOKEN=secret",
            "codex resume session-1",
        ]
    ]


def test_tmux_respawn_pane_rejects_invalid_environment_key(monkeypatch) -> None:
    monkeypatch.setattr(tmux.subprocess, "run", lambda *args, **kwargs: None)

    try:
        tmux.respawn_pane("%42", command="codex", env={"bad-key": "value"})
    except ValueError as exc:
        assert "invalid tmux environment key" in str(exc)
    else:
        raise AssertionError("invalid tmux environment key was accepted")


def test_tmux_respawn_passes_literal_codex_arguments(monkeypatch):
    calls = []
    monkeypatch.setattr(
        tmux.subprocess, "run",
        lambda argv, **kwargs: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    argv = ["/opt/Agent Tools/codex", "resume", "-c", 'mcp_servers.agent-pbx={enabled_tools=["pbx_scope_read"]}', "thread-1"]
    tmux.respawn_pane("%42", command=argv, tmux_bin="/opt/tmux", socket_path="/run/user/1000/managed")
    assert calls == [[
        "/opt/tmux", "-S", "/run/user/1000/managed",
        "respawn-pane", "-k", "-t", "%42", "--", *argv,
    ]]


@pytest.mark.parametrize("arguments", [
    ["/opt/Agent Tools/codex", "resume", "-c", 'model="example value"', "thread-1"],
    ["printf '%s\\n' 'retained shell command'; exit 7"],
])
def test_tmux_saved_launch_decodes_arguments_and_preserves_shell_command(monkeypatch, arguments):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if "display-message" in argv:
            output = shlex.join(arguments)
        else:
            assert argv == [
                "tmux", "-S", "/run/user/1000/managed",
                "show-options", "-A", "-v", "-t", "%42", "default-shell",
            ]
            output = "/bin/zsh"
        return subprocess.CompletedProcess(argv, 0, output + "\n", "")

    monkeypatch.setattr(tmux.subprocess, "run", run)
    expected = arguments if len(arguments) > 1 else ["/bin/zsh", "-c", arguments[0]]
    assert tmux.pane_start_argv("%42", socket_path="/run/user/1000/managed") == expected
    assert len(calls) == (1 if len(arguments) > 1 else 2)


def test_tmux_pane_is_live_checks_remain_on_exit_state(monkeypatch) -> None:
    outputs = iter(["0\n", "1\n"])

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, next(outputs), "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.pane_is_live("%42") is True
    assert tmux.pane_is_live("%42") is False


def test_tmux_pane_remain_on_exit_reads_effective_value(monkeypatch) -> None:
    outputs = iter(["off\n", "on\n"])

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, next(outputs), "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.pane_remain_on_exit("%42") is False
    assert tmux.pane_remain_on_exit("%42") is True


def test_tmux_set_pane_remain_on_exit_is_pane_local(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    tmux.set_pane_remain_on_exit("%42", True)
    tmux.set_pane_remain_on_exit("%42", False)

    assert calls == [
        ["tmux", "set-option", "-p", "-t", "%42", "remain-on-exit", "on"],
        ["tmux", "set-option", "-p", "-t", "%42", "remain-on-exit", "off"],
    ]


def test_tmux_pane_dead_status_parses_retained_exit_status(monkeypatch) -> None:
    outputs = iter(["7\n", "\n"])

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, next(outputs), "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.pane_dead_status("%42") == 7
    assert tmux.pane_dead_status("%42") is None


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux unavailable")
@pytest.mark.serial
def test_tmux_retains_failed_respawn_for_same_pane_rollback() -> None:
    tmux_executable = shutil.which("tmux") or "tmux"
    socket_dir = tempfile.TemporaryDirectory(prefix="apbx-respawn-", dir="/tmp")
    socket_path = Path(socket_dir.name) / "transaction.sock"
    wrapper = Path(socket_dir.name) / "tmux-transaction"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(tmux_executable)} -f /dev/null -S {shlex.quote(str(socket_path))} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    tmux_bin = str(wrapper)
    pane_id = ""
    try:
        launched = subprocess.run(
            [
                tmux_bin,
                "new-session",
                "-d",
                "-P",
                "-F",
                "#{pane_id}",
                "-s",
                "transaction",
                "sleep 30",
            ],
            capture_output=True,
            check=True,
            text=True,
        )
        pane_id = launched.stdout.strip()
        assert pane_id

        assert tmux.pane_remain_on_exit(pane_id, tmux_bin=tmux_bin) is False
        tmux.set_pane_remain_on_exit(pane_id, True, tmux_bin=tmux_bin)
        rollback = tmux.pane_start_argv(pane_id, tmux_bin=tmux_bin)
        assert Path(rollback[0]).is_absolute()
        assert rollback[1:] == ["-c", "sleep 30"]
        literal_args = ['space and quote "', "--literal"]
        program = (
            f"import sys; assert sys.argv[1:] == {literal_args!r}; "
            'print("resume failed"); raise SystemExit(7)'
        )
        tmux.respawn_pane(
            pane_id,
            command=[sys.executable, "-c", program, *literal_args],
            tmux_bin=tmux_bin,
        )
        for _ in range(20):
            if not tmux.pane_is_live(pane_id, tmux_bin=tmux_bin):
                break
            time.sleep(0.05)

        assert tmux.pane_exists(pane_id, tmux_bin=tmux_bin) is True
        assert tmux.pane_is_live(pane_id, tmux_bin=tmux_bin) is False
        dead_status = None
        # A loaded parallel suite can delay tmux publishing pane_dead_status
        # after pane_dead flips. Keep this bounded while avoiding a false race.
        for _ in range(100):
            dead_status = tmux.pane_dead_status(pane_id, tmux_bin=tmux_bin)
            if dead_status is not None:
                break
            time.sleep(0.05)
        assert dead_status == 7
        assert "resume failed" in tmux.capture_pane(
            pane_id,
            lines=10,
            tmux_bin=tmux_bin,
        )

        tmux.respawn_pane(pane_id, command=rollback, tmux_bin=tmux_bin)

        assert tmux.pane_exists(pane_id, tmux_bin=tmux_bin) is True
        assert tmux.pane_is_live(pane_id, tmux_bin=tmux_bin) is True
        assert (
            subprocess.run(
                [tmux_bin, "display-message", "-p", "-t", pane_id, "#{pane_id}"],
                capture_output=True,
                check=True,
                text=True,
            ).stdout.strip()
            == pane_id
        )
    finally:
        subprocess.run(
            [tmux_bin, "kill-server"],
            capture_output=True,
            text=True,
        )
        socket_dir.cleanup()


def test_tmux_pane_clipboard_environment_only_returns_desktop_allowlist(monkeypatch) -> None:
    monkeypatch.setattr(tmux, "_pane_pid", lambda *args, **kwargs: 123)
    monkeypatch.setattr(
        tmux.Path,
        "read_bytes",
        lambda _path: (
            b"DISPLAY=:1\0XDG_RUNTIME_DIR=/run/user/1000\0"
            b"AGENT_PBX_TOKEN=secret\0CODEX_HOME=/private\0"
            b"WAYLAND_DISPLAY=wayland-1\0"
        ),
    )

    assert tmux.pane_clipboard_environment("%42") == {
        "DISPLAY": ":1",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "WAYLAND_DISPLAY": "wayland-1",
    }


def test_tmux_clipboard_transport_requires_an_attached_ms_client(monkeypatch) -> None:
    monkeypatch.setattr(tmux, "_tmux_command_prefix", lambda *args, **kwargs: ["tmux"])
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1:] == ["show-options", "-gv", "set-clipboard"]:
            return subprocess.CompletedProcess(args, 0, "on\n", "")
        if args[1:] == ["display-message", "-p", "-t", "%42", "#{session_id}"]:
            return subprocess.CompletedProcess(args, 0, "$1\n", "")
        if args[1:] == ["list-clients", "-t", "$1", "-F", "#{client_activity} #{client_name}"]:
            return subprocess.CompletedProcess(args, 0, "12 /dev/pts/5\n", "")
        if args[1:] == ["show-messages", "-T", "-t", "/dev/pts/5"]:
            return subprocess.CompletedProcess(
                args,
                0,
                "terminal features:\nMs: (string) \\033]52;%p1%s;%p2%s\\007\n",
                "",
            )
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    transport = tmux.tmux_clipboard_transport("%42")

    assert transport.available is True
    assert transport.client_name == "/dev/pts/5"
    assert calls[-1][1:] == ["show-messages", "-T", "-t", "/dev/pts/5"]


def test_tmux_clipboard_transport_explains_missing_attached_client(monkeypatch) -> None:
    monkeypatch.setattr(tmux, "_tmux_command_prefix", lambda *args, **kwargs: ["tmux"])

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[1:] == ["show-options", "-gv", "set-clipboard"]:
            return subprocess.CompletedProcess(args, 0, "on\n", "")
        if args[1:] == ["display-message", "-p", "-t", "%42", "#{session_id}"]:
            return subprocess.CompletedProcess(args, 0, "$1\n", "")
        if args[1:] == ["list-clients", "-t", "$1", "-F", "#{client_activity} #{client_name}"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    transport = tmux.tmux_clipboard_transport("%42")

    assert transport.available is False
    assert "no attached client" in transport.reason


def test_tmux_pane_exists_checks_display_message(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "%42\n", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.pane_exists("%42") is True
    assert calls == [
        ["tmux", "display-message", "-p", "-t", "%42", "#{pane_id}"]
    ]


def test_tmux_pane_start_command_reads_format(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '"codex resume session-1"\n', "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.pane_start_command("%42") == '"codex resume session-1"'
    assert calls == [
        ["tmux", "display-message", "-p", "-t", "%42", "#{pane_start_command}"]
    ]


def test_tmux_copy_mode_scroll_enters_exact_runtime_and_scrolls_up(
    monkeypatch,
) -> None:
    calls: list[list[str]] = []
    mode_checks = iter(("0\n", "0\n"))

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        stdout = next(mode_checks) if "display-message" in args else ""
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.scroll_pane_copy_mode(
        "%42",
        -1,
        lines=15,
        socket_path="/tmp/pbx.sock",
    ) is True
    assert calls == [
        [
            "tmux",
            "-S",
            "/tmp/pbx.sock",
            "display-message",
            "-p",
            "-t",
            "%42",
            "#{pane_in_mode}",
        ],
        [
            "tmux",
            "-S",
            "/tmp/pbx.sock",
            "display-message",
            "-p",
            "-t",
            "%42",
            "#{pane_in_mode}",
        ],
        ["tmux", "-S", "/tmp/pbx.sock", "copy-mode", "-e", "-t", "%42"],
        [
            "tmux",
            "-S",
            "/tmp/pbx.sock",
            "send-keys",
            "-X",
            "-t",
            "%42",
            "-N",
            "15",
            "scroll-up",
        ],
    ]


def test_tmux_copy_mode_scroll_down_is_noop_outside_history(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "0\n", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.scroll_pane_copy_mode(
        "%42",
        1,
        socket_path="/tmp/pbx.sock",
    ) is False
    assert len(calls) == 1
    assert "display-message" in calls[0]


def test_tmux_exit_pane_mode_cancels_exact_runtime_mode(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        stdout = "1\n" if "display-message" in args else ""
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.exit_pane_mode(
        "%42",
        socket_path="/tmp/pbx.sock",
    ) is True
    assert calls == [
        [
            "tmux",
            "-S",
            "/tmp/pbx.sock",
            "display-message",
            "-p",
            "-t",
            "%42",
            "#{pane_in_mode}",
        ],
        [
            "tmux",
            "-S",
            "/tmp/pbx.sock",
            "send-keys",
            "-X",
            "-t",
            "%42",
            "cancel",
        ],
    ]


def test_tmux_exit_pane_mode_is_noop_when_application_owns_input(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "0\n", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    assert tmux.exit_pane_mode("%42") is False
    assert len(calls) == 1
    assert "display-message" in calls[0]


def test_tmux_copy_mode_scroll_rejects_relative_runtime_socket() -> None:
    with pytest.raises(ValueError, match="must be absolute"):
        tmux.scroll_pane_copy_mode("%42", -1, socket_path="relative.sock")


def test_tmux_quit_pane_sends_literal_quit_and_waits_for_codex(monkeypatch) -> None:
    sent: list[tuple[str, str, str | None]] = []
    waited: list[tuple[str, float, str | None]] = []

    def fake_send_literal_keys(
        target: str,
        text: str,
        **kwargs: object,
    ) -> None:
        sent.append((target, text, kwargs.get("socket_path")))

    def fake_wait_for_codex_exit(
        target: str,
        *,
        timeout_seconds: float = 0,
        **kwargs: object,
    ) -> bool:
        waited.append((target, timeout_seconds, kwargs.get("socket_path")))
        return True

    monkeypatch.setattr(tmux, "send_literal_keys", fake_send_literal_keys)
    monkeypatch.setattr(tmux, "wait_for_codex_exit", fake_wait_for_codex_exit)
    monkeypatch.setattr(tmux, "pane_current_command", lambda *_args, **_kwargs: "node")

    assert tmux.quit_pane(
        "%42",
        timeout_seconds=1.5,
        socket_path="/tmp/pbx.sock",
    ) is True
    assert sent == [("%42", "/quit", "/tmp/pbx.sock")]
    assert waited == [("%42", 1.5, "/tmp/pbx.sock")]


def test_tmux_quit_pane_does_not_type_into_an_idle_shell(monkeypatch) -> None:
    sent: list[str] = []

    monkeypatch.setattr(tmux, "pane_current_command", lambda *_args, **_kwargs: "zsh")
    monkeypatch.setattr(
        tmux,
        "send_literal_keys",
        lambda _target, text, **_kwargs: sent.append(text),
    )

    assert tmux.quit_pane("%42") is True
    assert sent == []


def test_tmux_wait_for_codex_exit_accepts_shell_rooted_pane(monkeypatch) -> None:
    commands = iter(("node", "node", "zsh"))
    sleeps: list[float] = []

    monkeypatch.setattr(
        tmux,
        "pane_current_command",
        lambda *_args, **_kwargs: next(commands),
    )
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert tmux.wait_for_codex_exit("%42", timeout_seconds=1.0) is True
    assert sleeps == [tmux.PANE_EXIT_POLL_SECONDS, tmux.PANE_EXIT_POLL_SECONDS]


def test_tmux_wait_for_codex_exit_accepts_closed_pane(monkeypatch) -> None:
    monkeypatch.setattr(tmux, "pane_current_command", lambda *_args, **_kwargs: None)

    assert tmux.wait_for_codex_exit("%42", timeout_seconds=1.0) is True


def test_tmux_wait_for_codex_exit_times_out_while_codex_remains(monkeypatch) -> None:
    clock = iter((0.0, 0.0, 0.2))

    monkeypatch.setattr(tmux, "pane_current_command", lambda *_args, **_kwargs: "node")
    monkeypatch.setattr(tmux.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(tmux.time, "sleep", lambda _seconds: None)

    assert tmux.wait_for_codex_exit("%42", timeout_seconds=0.1) is False


def test_tmux_send_text_pastes_exact_text_and_enters(monkeypatch) -> None:
    calls: list[list[str]] = []
    loaded_text: list[str] = []
    sleeps: list[float] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "load-buffer":
            loaded_text.append(str(kwargs.get("input")))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(tmux, "exit_pane_mode", lambda *_args, **_kwargs: False)

    assert tmux.send_text("%1", "/status") is False

    assert loaded_text == ["/status"]
    assert calls[0][0:3] == ["tmux", "load-buffer", "-b"]
    assert calls[0][-1] == "-"
    assert calls[1][0:5] == ["tmux", "paste-buffer", "-p", "-d", "-b"]
    assert calls[1][-2:] == ["-t", "%1"]
    assert calls[2] == ["tmux", "send-keys", "-t", "%1", "C-m"]
    assert sleeps == [tmux.DEFAULT_SUBMIT_DELAY_SECONDS]


def test_tmux_send_text_can_disable_bracketed_paste(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(tmux, "exit_pane_mode", lambda *_args, **_kwargs: True)
    monkeypatch.setenv("AGENT_PBX_TUI_TMUX_BRACKETED_PASTE", "0")

    assert tmux.send_text("%1", "hello") is True

    assert calls[1][0:4] == ["tmux", "paste-buffer", "-d", "-b"]


def test_tmux_send_literal_keys_types_and_submits(monkeypatch) -> None:
    calls: list[list[str]] = []
    sleeps: list[float] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: sleeps.append(seconds))

    tmux.send_literal_keys("%1", "/plan")

    assert calls == [
        ["tmux", "send-keys", "-t", "%1", "-l", "/plan"],
        ["tmux", "send-keys", "-t", "%1", "C-m"],
    ]
    assert sleeps == [tmux.DEFAULT_SUBMIT_DELAY_SECONDS]


def test_tmux_send_key_sends_named_key_without_submit(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)

    tmux.send_key("%1", "Escape")

    assert calls == [["tmux", "send-keys", "-t", "%1", "Escape"]]
