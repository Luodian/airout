"""Only one airout may stream at a time; starting it again brings up the one that runs."""

import os
import signal
import subprocess
import sys
import threading
import time
import uuid

import pytest

from airout import single
from airout.engine import DemoEngine
from airout.player import StreamOptions

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows objects")


@pytest.fixture(autouse=True)
def own_names(tmp_path, monkeypatch):
    """Stay clear of an airout that is really running on this PC."""
    monkeypatch.setattr(single, "_PREFIX", f"Local\\airout-test-{uuid.uuid4().hex}-")
    monkeypatch.setenv("APPDATA", str(tmp_path))


def test_the_second_one_is_told_who_is_running():
    for kind in (single.WINDOW, single.TERMINAL):
        first = single.claim(kind)
        assert first is not None
        started = time.perf_counter()
        assert single.claim(single.WINDOW) is None
        assert single.claim(single.TERMINAL) is None
        assert time.perf_counter() - started < 1  # somebody is there: no point in waiting
        assert single.holder() == kind
        first.release()
        assert single.holder() is None


def test_a_running_window_is_asked_to_show_itself_once_per_start():
    assert single.show_window() is False  # nobody there
    window = single.claim(single.WINDOW)
    assert window.asked_to_show() is False
    assert single.show_window() is True
    assert window.asked_to_show() is True
    assert window.asked_to_show() is False
    window.release()


def test_a_window_that_is_closing_is_waited_for():
    window = single.claim(single.WINDOW)
    window.closing()
    assert single.show_window() is False  # it cannot be shown any more
    assert single.claim(single.WINDOW, wait=0.2) is None  # but is not out of the way yet
    threading.Timer(0.3, window.release).start()
    after = single.claim(single.WINDOW, wait=5)
    assert after is not None
    after.release()


def test_a_killed_airout_leaves_nothing_behind():
    code = (
        "import os, sys, time; from airout import single; single._PREFIX = sys.argv[1];"
        "c = single.claim('window'); print(os.getpid(), c is not None, flush=True); time.sleep(30)"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", code, single._PREFIX], stdout=subprocess.PIPE, text=True
    )
    # In a virtual environment python.exe only starts the real one: that has to go.
    pid, held = other.stdout.readline().split()
    try:
        assert held == "True"
        assert single.claim(single.TERMINAL) is None
    finally:
        os.kill(int(pid), signal.SIGTERM)  # on Windows: ended on the spot, no clean-up
        other.wait(10)
    mine = single.claim(single.TERMINAL, wait=2)
    assert mine is not None
    mine.release()


def test_commands_that_stream_refuse_and_the_others_do_not(monkeypatch, capsys):
    from airout import cli

    ran = []

    async def command(args):
        ran.append(args.command)
        return 0

    monkeypatch.setattr(cli, "_cmd_stream", command)
    monkeypatch.setattr(cli, "_cmd_list", command)
    window = single.claim(single.WINDOW)
    assert cli.main(["stream", "x"]) == 1
    assert "already running as a window" in capsys.readouterr().out
    assert cli.main(["list"]) == 0
    window.release()
    assert cli.main(["stream", "x"]) == 0
    assert ran == ["list", "stream"]
    assert single.holder() is None  # let go of when the command is done


def test_starting_the_window_again_brings_the_first_one_up(monkeypatch):
    tk = pytest.importorskip("tkinter")
    from airout import gui

    def never(*args, **kwargs):
        raise AssertionError("a second window was opened")

    try:
        app = gui.App(DemoEngine(StreamOptions()), minimized=True)
    except tk.TclError:
        pytest.skip("no display")
    app.claim = single.claim(single.WINDOW)

    def turn(seconds):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            app.root.update()
            time.sleep(0.01)

    try:
        monkeypatch.setattr(gui, "_run", never)
        assert app.root.state() == "iconic"
        assert gui.run(engage=True, minimized=True) == 0  # at sign-in: leave it alone
        turn(0.8)
        assert app.root.state() == "iconic"
        assert gui.run() == 0
        turn(0.8)
        assert app.root.state() == "normal"
    finally:
        claim = app.claim
        app.close()
        assert single.holder() is None  # can no longer be asked to show itself ...
        assert single.claim(single.WINDOW, wait=0) is None  # ... and is still in the way
        claim.release()
