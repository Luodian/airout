"""Game mode: short latency that is lengthened only where it has to be."""

import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pytest

from airout import hooks, jitter, player
from airout.engine import DemoEngine
from airout.jitter import JitterBuffer, SharedBuffer
from airout.player import StreamOptions, apply_setting, saved_options

RATE = 44100


@pytest.fixture(autouse=True)
def own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(at=1000.0)
    monkeypatch.setattr(jitter, "perf_counter", lambda: now.at)
    return now


class Single:
    def __init__(self, **kw):
        self.buf = JitterBuffer(RATE, **kw)

    def read(self):
        return self.buf.read(352 * 4)


class Pair:
    def __init__(self, **kw):
        self.buf = SharedBuffer(RATE, readers=2, **kw)
        self.at = 100_000

    def read(self):
        self.buf.read("a", self.at, 352)
        data = self.buf.read("b", self.at, 352)
        self.at += 352
        return data


def drain_and_resume(side, clock, gap):
    """Play until the buffer is dry; the next audio comes ``gap`` seconds after the last."""
    chunk = np.zeros((441, 2), np.int16)
    for _ in range(40):
        side.buf.write(chunk)
        if side.read() is not None:
            break
    else:
        raise AssertionError("never started")
    while side.read() is not None:
        pass
    clock.at += gap
    side.buf.write(chunk)


@pytest.mark.parametrize("kind", [Single, Pair])
def test_a_pause_is_not_a_dropout(kind, clock):
    side = kind(target_ms=25)
    drain_and_resume(side, clock, 0.4)
    assert side.buf.underruns == 0
    drain_and_resume(side, clock, 0.03)
    assert side.buf.underruns == 1


@pytest.mark.parametrize("kind", [Single, Pair])
def test_the_cushion_grows_when_dropouts_come_close_together(kind, clock):
    side = kind(target_ms=25, grow_to_ms=40)
    drain_and_resume(side, clock, 0.03)
    assert side.buf.target_ms == 25  # one may happen
    clock.at += 300
    drain_and_resume(side, clock, 0.03)
    assert side.buf.target_ms == 25  # long ago
    drain_and_resume(side, clock, 0.03)
    assert side.buf.target_ms == 35
    drain_and_resume(side, clock, 0.4)
    assert side.buf.target_ms == 35  # a pause
    for _ in range(3):
        drain_and_resume(side, clock, 0.03)
    assert side.buf.target_ms == 40  # no further than allowed
    # and it is really kept: that much has to be there before it plays again
    chunk = np.zeros((44, 2), np.int16)
    while side.read() is None:
        side.buf.write(chunk)
    assert side.buf.fill_ms == pytest.approx(40 - 8, abs=1.1)


def test_without_game_mode_the_buffer_stays_as_set(clock):
    side = Single(target_ms=25)
    for _ in range(4):
        drain_and_resume(side, clock, 0.03)
    assert side.buf.underruns == 4 and side.buf.target_ms == 25


def test_each_mode_has_its_own_settings_and_remembers_them():
    options = StreamOptions(latency_ms=300, buffer_ms=40)
    apply_setting(("latency", 250), options)
    assert apply_setting(("game", None), options) is True
    assert (options.latency_ms, options.buffer_ms) == (50, 25)
    apply_setting(("latency", 80), options)
    again = saved_options()
    assert again.game and again.latency_ms == 80
    assert apply_setting(("game", False), again) is True
    assert again.latency_ms == 250
    assert apply_setting(("game", False), again) is False  # already off
    again = saved_options()
    assert not again.game and again.latency_ms == 250 and again.game_latency_ms == 80


def test_turning_it_on_again_starts_from_the_short_settings():
    options = StreamOptions()
    apply_setting(("game", True), options)
    options.latency_ms, options.buffer_ms = 150, 45  # raised by itself
    assert saved_options().latency_ms == 50  # not saved
    apply_setting(("game", None), options)
    assert options.latency_ms == player.DEFAULT_LATENCY_MS
    apply_setting(("game", None), options)
    assert (options.latency_ms, options.buffer_ms) == (50, 25)


@pytest.fixture
def watch(monkeypatch):
    now = SimpleNamespace(at=1000.0)
    monkeypatch.setattr(player, "time", SimpleNamespace(perf_counter=lambda: now.at))
    monkeypatch.setattr(hooks.stats, "resent_packets", 7)
    options = StreamOptions()
    player.set_game(options, True)
    said = []
    w = SimpleNamespace(
        options=options, said=said, now=now,
        buffer=SimpleNamespace(target_ms=options.buffer_ms),
    )
    w.session = SimpleNamespace(audio=SimpleNamespace(buffer=w.buffer))
    w.new = lambda: player._GameWatch(options, SimpleNamespace(message=said.append))

    def losses(gw, times, apart):
        """Whether it asks for a new stream after packets were lost that often."""
        for _ in range(times):
            now.at += apart
            hooks.stats.resent_packets += 2
            if gw.look(w.session):
                return True
        return False

    w.losses = losses
    return w


def test_latency_is_raised_when_the_network_keeps_losing_packets(watch):
    gw = watch.new()
    assert not gw.look(watch.session)
    assert not watch.losses(gw, 4, 1.1)  # still settling
    watch.now.at += 60
    assert not watch.losses(gw, 5, 20)  # now and then: nothing to hear
    watch.now.at += 60
    assert not watch.losses(gw, 5, 0.1)  # one short moment
    assert watch.losses(gw, 2, 3)
    assert watch.options.latency_ms == 100 and "100 ms" in watch.said[-1]


def test_latency_is_not_raised_without_end(watch):
    raised = 0
    for _ in range(6):
        gw = watch.new()
        gw.look(watch.session)
        watch.now.at += 10
        raised += watch.losses(gw, 5, 2)
    assert watch.options.latency_ms == player.GAME_MAX_LATENCY_MS and raised == 3


def test_a_buffer_that_grew_is_noted_without_a_restart(watch):
    gw = watch.new()
    watch.buffer.target_ms = 35.0
    assert gw.look(watch.session) is False
    assert watch.options.buffer_ms == 35 and len(watch.said) == 1
    gw.look(watch.session)
    assert len(watch.said) == 1


def test_a_lossy_network_restarts_the_stream_with_more_latency(monkeypatch):
    """The whole streaming loop, with sessions that lose packets while latency is short."""
    monkeypatch.setattr(player, "GAME_SETTLE_S", 0.0)
    monkeypatch.setattr(player, "GAME_LOSS_TIMES", 1)
    monkeypatch.setattr(player, "_local_output", lambda: None)
    started = []

    class Fake:
        error, streaming = None, True

        def __init__(self, receiver, *, latency_ms, buffer_ms, grow_to_ms, **_):
            self.latency_ms = latency_ms
            self.audio = SimpleNamespace(buffer=SimpleNamespace(target_ms=buffer_ms))
            started.append((latency_ms, buffer_ms, grow_to_ms))

        async def set_volume(self, level):
            return True

        async def run(self):
            while True:
                await asyncio.sleep(0.02)
                if self.latency_ms < 100:
                    hooks.stats.resent_packets += 1

    monkeypatch.setattr("airout.session.Session", Fake)
    conf = SimpleNamespace(name="x", address="10.0.0.2")
    from airout.receivers import Receiver

    options = StreamOptions(duration=1.5)
    player.set_game(options, True)
    said = []
    view = SimpleNamespace(
        header=lambda *a: None, started=lambda *a: None, draw=lambda *a: None, message=said.append
    )
    receiver = Receiver("x", "10.0.0.2", "HomePod", conf, members=[conf], aliases=["10.0.0.2"])
    assert asyncio.run(player.stream_to(receiver, options, view, lambda: [])) == "quit"
    assert started == [(50, 25, 60), (100, 25, 60)]


def test_game_switch_in_the_window():
    tk = pytest.importorskip("tkinter")
    from airout import gui

    try:
        app = gui.App(DemoEngine(StreamOptions()))
    except tk.TclError:
        pytest.skip("no display")

    def turn():
        end = time.perf_counter() + 0.6
        while time.perf_counter() < end:
            app.root.update()
            time.sleep(0.02)

    try:
        app._key(SimpleNamespace(keysym="g", char="g"))
        turn()
        assert app.game.cget("text").startswith("[x]")
        assert app.readouts["latency"].cget("text") == "50 ms"
        app.options.latency_ms = 100
        turn()
        assert "raised from 50 + 25 ms" in app.game_note.cget("text")
        app._send("game", None)
        turn()
        assert app.game.cget("text").startswith("[ ]")
        assert app.readouts["latency"].cget("text") == "300 ms"
    finally:
        app.close()


def test_game_flag_on_the_command_line():
    from airout import cli

    parse = cli._parser().parse_args
    options = cli._stream_options(parse(["stream", "x", "--game"]))
    assert options.game and options.latency_ms == 50
    assert not saved_options().game  # for this run only
    options = cli._stream_options(parse(["stream", "x", "--game", "--latency", "70"]))
    assert options.latency_ms == 70 and options.buffer_ms == 25
