from concurrent.futures import ThreadPoolExecutor
from subprocess import CalledProcessError
from threading import Barrier

import pytest

from agent_pbx import tmux


def test_two_fallback_sends_keep_payload_with_its_recipient(monkeypatch):
    loaded = Barrier(2, timeout=5)
    buffers = {}
    received = {}
    entered = set()

    def run(argv, *, input=None, **kwargs):
        op = argv[3]
        if op == "load-buffer":
            buffers[argv[argv.index("-b") + 1]] = input
            loaded.wait()
        elif op == "paste-buffer":
            received[argv[argv.index("-t") + 1]] = buffers.pop(argv[argv.index("-b") + 1])
        elif op == "send-keys":
            entered.add(argv[argv.index("-t") + 1])
        else:
            raise AssertionError(argv)

    monkeypatch.setattr(tmux, "exit_pane_mode", lambda *args, **kwargs: False)
    monkeypatch.setattr(tmux.subprocess, "run", run)
    messages = {"%12": "first exact text", "%13": "second exact text"}
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [
            workers.submit(tmux.send_text, pane, message, socket_path="/tmp/fixture",
                           submit_delay_seconds=0)
            for pane, message in messages.items()
        ]
        for job in futures:
            assert job.result(timeout=6) is False
    assert received == messages
    assert entered == set(messages)
    assert buffers == {}


def test_fallback_failed_paste_deletes_only_its_buffer(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "paste-buffer":
            raise CalledProcessError(1, argv)

    monkeypatch.setattr(tmux, "exit_pane_mode", lambda *args, **kwargs: False)
    monkeypatch.setattr(tmux.subprocess, "run", run)
    with pytest.raises(CalledProcessError):
        tmux.send_text("%12", "private message", submit_delay_seconds=0)
    load, paste, cleanup = calls
    buf = load[load.index("-b") + 1]
    assert paste[paste.index("-b") + 1] == buf
    assert cleanup == [load[0], "delete-buffer", "-b", buf]
