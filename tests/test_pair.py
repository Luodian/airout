"""A stereo pair driven as two speakers: who gets which channel, and what each is sent."""

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from airout import player
from airout.player import StreamOptions, apply_setting, pair_sides
from airout.receivers import Receiver
from airout.session import PairAudio


@pytest.fixture(autouse=True)
def own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))


def conf(name, address):
    return SimpleNamespace(name=name, address=address)


def pair():
    one, two = conf("Living Room", "10.0.0.2"), conf("Living Room (2)", "10.0.0.3")
    # the scan lists the leader first, and which speaker leads changes
    return Receiver("Living Room", "10.0.0.3", "HomePod", two, speakers=2, members=[two, one]), one, two


def test_left_and_right_do_not_depend_on_which_speaker_leads():
    rx, one, two = pair()
    assert pair_sides(rx, StreamOptions()) == (one, two)
    rx.members.reverse()
    assert pair_sides(rx, StreamOptions()) == (one, two)
    assert pair_sides(rx, StreamOptions(swap=True)) == (two, one)


def test_only_a_pair_that_is_wanted_in_stereo_is_split():
    rx, one, two = pair()
    assert pair_sides(rx, StreamOptions(stereo=False)) is None
    single = Receiver("Kitchen", "10.0.0.9", "HomePod", conf("Kitchen", "10.0.0.9"))
    assert pair_sides(single, StreamOptions()) is None


def test_switching_stereo_or_sides_restarts_the_stream_and_is_remembered():
    options = StreamOptions()
    assert apply_setting(("swap", None), options) is True and options.swap is True
    assert apply_setting(("swap", True), options) is False  # unchanged
    assert apply_setting(("stereo", None), options) is True and options.stereo is False
    again = player.saved_options()
    assert (again.stereo, again.swap) == (False, True)


class FakeCapture:
    def __init__(self, write, rate, source):
        self.write = write

    def start(self):
        pass

    def stop(self):
        pass


def test_each_speaker_is_sent_its_own_channel_of_the_same_instant(monkeypatch):
    monkeypatch.setattr("airout.session.LoopbackCapture", FakeCapture)
    audio = PairAudio(buffer_ms=10.0, source=None)
    left = audio.inputs[0].open(44100, 2, 2)
    assert audio.capture is None  # one speaker alone does not start the capture
    right = audio.inputs[1].open(44100, 2, 2)
    assert audio.capture is not None

    # the two streams start at different moments, on the same timeline
    left.bind(SimpleNamespace(head_ts=1_000_000))
    right.bind(SimpleNamespace(head_ts=1_000_000))
    n = 2000
    frames = np.column_stack((np.arange(n), -np.arange(n))).astype(np.int16)
    audio.capture.write(frames)

    async def both():
        return await left.readframes(352), await right.readframes(352)

    sent_left, sent_right = (np.frombuffer(b, dtype=">i2").reshape(-1, 2) for b in asyncio.run(both()))
    # silence first (nothing is played until both have asked), then:
    sent_left, sent_right = (np.frombuffer(b, dtype=">i2").reshape(-1, 2) for b in asyncio.run(both()))
    assert (sent_left[:, 0] == sent_left[:, 1]).all()  # its channel, on both of its inputs
    assert (sent_right[:, 0] == sent_right[:, 1]).all()
    assert (sent_left[:, 0] == -sent_right[:, 0]).all()  # the same frames of the recording
    assert sent_left[0, 0] > 0 and sent_right[0, 0] < 0  # left got left, right got right

    asyncio.run(left.close())
    assert audio.capture is None  # one speaker gone: the session is over
