import numpy as np
import pytest

from airout.capture import _downmix_matrix
from airout.player import StreamOptions, VolumeFollower, apply_setting
from airout.receivers import Receiver, pick
from airout.ui import bar, display_width, level_cells, pad


def rx(name, address, aliases=()):
    return Receiver(name=name, address=address, model="HomePod", conf=None, aliases=list(aliases))


RECEIVERS = [
    rx("Living Room", "10.0.0.5", aliases=["Living Room", "Living Room (2)", "10.0.0.5", "10.0.0.6"]),
    rx("Bedroom", "10.0.0.7"),
    rx("Bedroom TV", "10.0.0.8"),
]


def test_pick_by_exact_name_ignores_case():
    assert pick(RECEIVERS, "living room").name == "Living Room"
    assert pick(RECEIVERS, "Bedroom").address == "10.0.0.7"  # exact beats partial


def test_pick_by_address_or_pair_member():
    assert pick(RECEIVERS, "10.0.0.8").name == "Bedroom TV"
    assert pick(RECEIVERS, "Living Room (2)").name == "Living Room"
    assert pick(RECEIVERS, "10.0.0.6").name == "Living Room"


def test_pick_by_unique_part_of_name():
    assert pick(RECEIVERS, "living").name == "Living Room"
    with pytest.raises(LookupError, match="more than one"):
        pick(RECEIVERS, "bed")
    with pytest.raises(LookupError, match="no AirPlay speaker"):
        pick(RECEIVERS, "kitchen")


def test_downmix():
    assert _downmix_matrix(2) is None
    mono = np.array([[0.5]], dtype=np.float32) @ _downmix_matrix(1)
    assert mono.tolist() == [[0.5, 0.5]]
    # 5.1: front left, front right, centre, LFE, back left, back right
    frame = np.array([[1, 0, 0, 0, 0, 0], [0, 0, 1, 0, 0, 0], [0, 0, 0, 1, 0, 0]], dtype=np.float32)
    out = frame @ _downmix_matrix(6)
    assert out[0].tolist() == [1.0, 0.0]
    assert out[1] == pytest.approx([0.7071, 0.7071])  # centre goes to both sides
    assert out[2].tolist() == [0.0, 0.0]  # LFE is dropped


def test_meter():
    assert bar(level_cells(0.0, 10), 10) == "-" * 10
    assert bar(level_cells(1.0, 10), 10) == "#" * 10
    assert level_cells(0.06, 10) == 5  # about -24 dB, half of the 48 dB scale


def test_wide_characters_line_up():
    assert display_width("Bedroom") == 7
    assert display_width("\u4e3b\u5367") == 4  # two CJK characters, two columns each
    assert display_width(pad("\u4e3b\u5367", 11)) == display_width(pad("Living Room", 11))


class FakeOutput:
    def __init__(self):
        self.volume, self.muted, self.mute_held = 40.0, False, False

    def set_volume(self, level):
        self.volume = level


def test_speaker_follows_windows_volume_and_mute():
    local = FakeOutput()
    follower = VolumeFollower(local, fixed=None)
    assert follower.target() == 40.0
    follower.nudge(+5)  # the + key moves the Windows volume itself
    assert local.volume == 45.0 and follower.target() == 45.0
    local.muted = True  # the user mutes Windows: the speaker goes quiet too
    assert follower.target() == 0.0
    local.mute_held = True  # ...unless it is airout's own --mute-local
    assert follower.target() == 45.0


def test_windows_at_full_volume_does_not_mean_speaker_at_full_volume():
    local = FakeOutput()
    local.volume = 100.0  # typical for an HDMI monitor output
    follower = VolumeFollower(local, fixed=None, ceiling=50.0)
    assert follower.target() == 50.0
    local.volume = 40.0
    assert follower.target() == 20.0


def test_fixed_volume_ignores_windows():
    local = FakeOutput()
    follower = VolumeFollower(local, fixed=25.0)
    local.muted = True
    assert follower.target() == 25.0
    follower.nudge(-30)
    assert follower.target() == 0.0 and local.volume == 40.0


def test_volume_goes_over_the_audio_connection_and_never_hangs():
    # The remote-control channel waits for the speaker to report a change and
    # times out when the level is already right; that must not be used, and a
    # volume request that hangs must not hold the stream up.
    import asyncio

    from pyatv.const import Protocol

    from airout import session as session_module
    from airout.session import Session

    class Direct:
        def __init__(self):
            self.levels = []

        async def set_volume(self, level):
            self.levels.append(level)

    class Hanging:
        async def set_volume(self, level):
            await asyncio.sleep(60)

    class Audio:
        def __init__(self, raop):
            self.raop = raop

        def get(self, protocol):
            return self.raop if protocol == Protocol.RAOP else None

        async def set_volume(self, level):
            raise AssertionError("the remote-control channel was used")

    class Atv:
        def __init__(self, raop):
            self.audio = Audio(raop)

    async def scenario():
        session = Session(rx("Living Room", "10.0.0.5"), latency_ms=300, buffer_ms=30, volume=None)
        assert await session.set_volume(40) is False  # not connected yet
        direct = Direct()
        session._atv = Atv(direct)
        assert await session.set_volume(140) is True
        assert direct.levels == [100.0]
        session._atv = Atv(Hanging())
        assert await session.set_volume(40) is False

    session_module.VOLUME_TIMEOUT = 0.05
    try:
        asyncio.run(scenario())
    finally:
        session_module.VOLUME_TIMEOUT = 3.0


def test_pair_member_on_the_better_network_path_goes_first():
    from airout.player import _faster_first

    inf = float("inf")
    assert _faster_first(["a", "b"], [0.286, 0.040]) == ["b", "a"]  # clearly faster
    assert _faster_first(["a", "b"], [0.040, 0.286]) == ["a", "b"]
    assert _faster_first(["a", "b"], [0.012, 0.008]) == ["a", "b"]  # too close to matter
    assert _faster_first(["a", "b"], [inf, 0.200]) == ["b", "a"]  # first one does not answer
    assert _faster_first(["a", "b"], [inf, inf]) == ["a", "b"]
