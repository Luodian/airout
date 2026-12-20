"""The parts front ends share, and the window itself against made-up data."""

import asyncio
import time

import pytest

from airout import player
from airout.engine import DemoEngine
from airout.player import StreamOptions, apply_setting


@pytest.fixture(autouse=True)
def own_config(tmp_path, monkeypatch):
    """Settings are remembered on disk; keep the tests out of the real file."""
    monkeypatch.setenv("APPDATA", str(tmp_path))


def test_settings_are_clamped_and_say_when_a_restart_is_needed():
    options = StreamOptions()
    assert apply_setting(("latency", 20), options) is True
    assert options.latency_ms == player.MIN_LATENCY_MS
    assert apply_setting(("latency_step", 50), options) is True
    assert options.latency_ms == player.MIN_LATENCY_MS + 50
    assert apply_setting(("latency", options.latency_ms), options) is False  # unchanged
    assert apply_setting(("buffer", 500), options) is True
    assert options.buffer_ms == player.MAX_BUFFER_MS
    assert apply_setting(("max_volume", 70), options) is False  # takes effect live
    assert options.max_volume == 70
    assert apply_setting(("mute", None), options) is False
    assert options.mute_local is True
    assert apply_setting(("volume", 10), options) is False  # not an option


def test_settings_are_remembered():
    options = StreamOptions()
    apply_setting(("latency", 250), options)
    apply_setting(("max_volume", 35), options)
    apply_setting(("mute", True), options)
    again = player.saved_options()
    assert (again.latency_ms, again.max_volume, again.mute_local) == (250, 35, True)
    assert again.buffer_ms == player.DEFAULT_BUFFER_MS  # never set, so the default


class FakeLocal:
    def __init__(self):
        self.volume, self.muted, self.mute_held = 40.0, False, False

    def set_volume(self, level):
        self.volume = level

    def set_mute(self, muted):
        self.muted = self.mute_held = muted


class FakeSession:
    streaming = True
    latency_ms = 300
    error = None

    def __init__(self):
        self.volumes = []

    async def set_volume(self, level):
        self.volumes.append(level)
        return True


class NullView:
    def started(self, session):
        pass

    def draw(self, session, follower):
        pass


def _drive(batches, options=None):
    """Run the streaming loop over a session that never ends by itself."""
    options = options or StreamOptions()
    follower = player.VolumeFollower(FakeLocal(), None, options.max_volume)
    session = FakeSession()
    batches = list(batches)

    async def go():
        task = asyncio.create_task(asyncio.sleep(60))
        return await player._drive(
            session, task, follower, options, NullView(),
            lambda: batches.pop(0) if batches else [("quit",)], None,
        )

    return asyncio.run(go()), session, follower, options


def test_loop_carries_out_commands():
    result, session, follower, options = _drive(
        [[("volume", 80)], [("max_volume", 25)], [("mute", None)], [("stop",)]]
    )
    assert result == "stop"
    assert follower.local.volume == 80
    assert session.volumes[-1] == pytest.approx(20.0)  # 80 % of a ceiling of 25
    assert follower.local.muted and options.mute_local


def test_quit_wins_over_restart():
    result, *_ = _drive([[("latency", 200), ("quit",)]])
    assert result == "quit"
    result, _, _, options = _drive([[("latency", 200)]])
    assert result == "restart" and options.latency_ms == 200


def test_loop_notices_when_windows_plays_somewhere_else(monkeypatch):
    # The captured device is no longer the default one: the stream must be
    # rebuilt on the new device instead of carrying silence.
    monkeypatch.setattr("airout.localout.default_output_id", lambda: "headphones")
    monkeypatch.setattr(FakeLocal, "device_id", "monitor", raising=False)
    result, *_ = _drive([[]] * 40)
    assert result == "device"

    # Not when a device was asked for by name.
    result, *_ = _drive([[]] * 15, StreamOptions(source="monitor"))
    assert result == "quit"


def test_window_runs_against_the_demo_engine():
    tk = pytest.importorskip("tkinter")
    from airout import gui

    try:
        app = gui.App(DemoEngine(StreamOptions()), engage=True)
    except tk.TclError:
        pytest.skip("no display")
    try:
        deadline = time.perf_counter() + 5
        while app._phase != "live" and time.perf_counter() < deadline:
            app.root.update()
            time.sleep(0.02)
        assert app._phase == "live"
        assert app.engine_target.name == "Living Room"
        app._dial("latency", 250, True)
        app._dial("max_volume", 40, True)
        app._send("volume", 50)
        for _ in range(30):
            app.root.update()
            time.sleep(0.02)
        assert app.readouts["latency"].cget("text") == "250 ms"
        assert "speaker at 20 %" in app.notes["volume"].cget("text")
        assert "DISENGAGE" in app.switch.cget("text")

        # The PC's own outputs: one is where Windows plays, and a click moves it.
        def shown():
            return {
                labels[1].cget("text"): (labels[0].cget("text"), labels[2].cget("text"))
                for labels in app._out_rows.values()
            }

        assert len(shown()) == 3
        assert shown()["Speakers (Demo Audio)"] == (">", "-> AIRPLAY   also audible here")
        app._toggle_mute()
        app._pick_output("Headphones (Demo USB)")
        for _ in range(30):
            app.root.update()
            time.sleep(0.02)
        assert shown()["Headphones (Demo USB)"] == (">", "-> AIRPLAY   muted here")
        assert shown()["Speakers (Demo Audio)"] == (" ", "")
        assert "[x]" in app.mute.cget("text")
        app._next_output()  # the O key
        for _ in range(30):
            app.root.update()
            time.sleep(0.02)
        assert shown()["Monitor (Demo HDMI)"][0] == ">"
        app.toggle()
        for _ in range(30):
            app.root.update()
            time.sleep(0.02)
        assert app._phase == "idle" and "ENGAGE" in app.switch.cget("text")
    finally:
        app.close()
