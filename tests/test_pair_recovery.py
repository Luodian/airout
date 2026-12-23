"""A stereo pair must not stay on one speaker once both can be used again."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from airout import player, receivers
from airout.player import StreamOptions
from airout.receivers import Receiver

A, B = "10.0.0.2", "10.0.0.3"


class World:
    """The two speakers, which of them are in reach, and what was tried."""

    def __init__(self):
        self.up = {A, B}
        self.pair_works = True
        self.tried = []
        self.messages = []
        self.commands = []
        self.finished = False

    def says(self, text):
        return any(text in message for message in self.messages)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    w = World()

    class Fake:
        error = None

        def __init__(self, receiver, *, latency_ms, left=None, right=None, conf=None, **_):
            self.speakers = [left, right] if left is not None else [conf]
            self.latency_ms = latency_ms
            self.audio = SimpleNamespace(buffer=None)
            self.streaming = False

        async def set_volume(self, level):
            return True

        async def run(self):
            addresses = {conf.address for conf in self.speakers}
            pair = len(addresses) == 2
            w.tried.append("pair" if pair else self.speakers[0].address)
            while addresses <= w.up and (w.pair_works or not pair):
                self.streaming = True
                await asyncio.sleep(0.01)
            raise OSError("not reachable")

    monkeypatch.setattr("airout.session.Session", Fake)
    monkeypatch.setattr("airout.session.PairSession", Fake)
    monkeypatch.setattr(player, "_local_output", lambda: None)

    async def answer_time(conf, tries=3, timeout=1.5):
        return 0.01 if conf.address in w.up else float("inf")

    async def wait(seconds, commands, options):
        await asyncio.sleep(0.01)

    monkeypatch.setattr(player, "_answer_time", answer_time)
    monkeypatch.setattr(player, "_wait", wait)
    monkeypatch.setattr(player, "PAIR_RETRY_S", 0.3)
    monkeypatch.setattr(player, "PAIR_POLL_S", 0.05)
    return w


def pair(members=(A, B)):
    confs = [SimpleNamespace(name=address, address=address) for address in members]
    return Receiver(
        "Pair", members[0], "HomePod", confs[0], speakers=len(confs), members=confs,
        aliases=list(members), partner_missing=len(confs) == 1,
    )


def play(world, receiver, script, options=None):
    """Run the streaming loop while ``script`` changes the world around it."""
    view = SimpleNamespace(
        header=lambda *a: None, started=lambda *a: None, draw=lambda *a: None,
        message=world.messages.append,
    )

    def commands():
        batch, world.commands = world.commands, []
        return batch

    async def until(condition):
        end = time.perf_counter() + 8  # not a count: short sleeps return early on Windows
        while time.perf_counter() < end:
            if condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"never happened; tried {world.tried}, said {world.messages}")

    async def go():
        options_ = options or StreamOptions(persistent=True)
        task = asyncio.create_task(player.stream_to(receiver, options_, view, commands))
        await script(until)
        world.commands.append(("quit",))
        assert await asyncio.wait_for(task, 5) == "quit"
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        await asyncio.sleep(0)
        assert all(t.done() for t in left)  # nothing keeps looking after the end

    asyncio.run(go())


def test_an_outage_of_the_network_does_not_cost_the_stereo(world):
    async def script(until):
        await until(lambda: world.tried == ["pair"])
        world.up = set()
        await until(lambda: len(world.tried) >= 7)  # many more than PAIR_TRIES
        world.up = {A, B}
        count = len(world.tried)
        await until(lambda: len(world.tried) > count)

    play(world, pair(), script)
    assert set(world.tried) == {"pair"}  # one speaker alone was never tried


def test_one_speaker_carries_on_alone_and_both_return_by_themselves(world):
    async def script(until):
        await until(lambda: world.tried == ["pair"])
        world.up = {B}
        await until(lambda: world.tried[-1] == B)  # the one that is there, not the first one
        world.up = {A, B}
        await until(lambda: world.tried[-1] == "pair")

    play(world, pair(), script)
    assert world.says("going back to stereo")


def test_a_pair_that_keeps_failing_is_tried_less_and_less_often(world):
    world.pair_works = False
    delays = []
    real = player._pair_back

    async def noted(receiver, delay):
        delays.append(delay)
        return await real(receiver, 0.02)

    player_pair_back, player._pair_back = player._pair_back, noted
    try:
        async def script(until):
            await until(lambda: len(delays) >= 4)

        play(world, pair(), script)
    finally:
        player._pair_back = player_pair_back
    assert delays[:4] == pytest.approx([0.3, 0.6, 1.2, 2.4])
    # after the first three attempts, only one at a time between stretches of sound
    assert world.tried[:3] == ["pair"] * 3
    assert "pair pair" not in " ".join(world.tried[3:])


def test_one_speaker_by_choice_stays_one_speaker(world):
    async def script(until):
        await until(lambda: len(world.tried) == 1)
        await asyncio.sleep(0.6)

    play(world, pair(), script, StreamOptions(persistent=True, stereo=False))
    assert world.tried == [A]


def test_a_partner_missed_by_the_scan_is_found_while_playing(world, monkeypatch):
    async def discover(timeout=3.0):
        return [pair((B, A))]

    monkeypatch.setattr(receivers, "discover", discover)
    receiver = pair((A,))

    async def script(until):
        await until(lambda: world.tried == [A])
        await until(lambda: world.tried[-1] == "pair")

    play(world, receiver, script)
    assert world.says("was not found")
    assert receiver.speakers == 2 and not receiver.partner_missing


@pytest.mark.parametrize("second_scan_finds_it", [True, False])
def test_a_scan_that_sees_half_a_pair_looks_again(monkeypatch, second_scan_finds_it):
    def conf(address, leads):
        service = SimpleNamespace(properties={"tsid": "T", "igl": leads, "gpn": "Pair"}, pairing=None)
        return SimpleNamespace(
            name=address, address=address, identifier=address, get_service=lambda protocol: service,
            device_info=SimpleNamespace(raw_model="AudioAccessory5,1"),
        )

    leader, other = conf(A, "1"), conf(B, "0")
    scans = []

    async def scan(loop, timeout):
        scans.append(timeout)
        return [leader, other] if len(scans) > 1 and second_scan_finds_it else [leader]

    monkeypatch.setattr(receivers.pyatv, "scan", scan)
    (found,) = asyncio.run(receivers.discover())
    assert len(scans) == 2
    assert found.speakers == (2 if second_scan_finds_it else 1)
    assert found.partner_missing is not second_scan_finds_it
