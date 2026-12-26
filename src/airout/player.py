"""The streaming loop that every front end shares.

A front end supplies two things:

* a *view* with ``header``, ``started``, ``message`` and ``draw`` methods, and
* a ``commands`` callable that returns what the user asked for since the last
  call, as tuples: ``("quit",)``, ``("stop",)``, ``("volume_step", 5)``,
  ``("volume", 40)``, ``("latency", 250)``, ``("latency_step", -50)``,
  ``("buffer", 40)``, ``("max_volume", 60)``, ``("mute", True)``,
  ``("stereo", True)``, ``("swap", True)``, ``("game", True)`` (``None``
  toggles those four) and ``("source", "text")``.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Tuple

from airout import config, hooks

DEFAULT_LATENCY_MS = 300
DEFAULT_BUFFER_MS = 30
DEFAULT_MAX_VOLUME = 50
MIN_LATENCY_MS, MAX_LATENCY_MS = 50, 2000
MIN_BUFFER_MS, MAX_BUFFER_MS = 10, 200
LATENCY_STEP_MS = 50
VOLUME_STEP = 5
MAX_RECONNECTS = 5

# Game mode: a second pair of latency settings, as short as they go, which are
# lengthened by themselves where the PC or the network cannot keep up.
GAME_LATENCY_MS = 50
GAME_BUFFER_MS = 25
GAME_MAX_LATENCY_MS = 200  # as far as it goes by itself; beyond, use the normal settings
GAME_MAX_BUFFER_MS = 60
GAME_SETTLE_S = 5.0  # a new stream may ask for packets again while it starts
GAME_LOSS_S = 30.0  # packets lost in this many ...
GAME_LOSS_TIMES = 3  # ... different seconds within that time call for more latency
PAIR_TRIES = 3  # failures in a row before one speaker of a pair has to do
PAIR_RETRY_S = 60.0  # then how long until both are tried again; doubles each time that fails
PAIR_RETRY_MAX_S = 1800.0
PAIR_POLL_S = 15.0

Command = Tuple


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass
class StreamOptions:
    latency_ms: int = DEFAULT_LATENCY_MS
    buffer_ms: float = DEFAULT_BUFFER_MS
    volume: Optional[float] = None  # None = follow the Windows volume
    max_volume: float = DEFAULT_MAX_VOLUME  # speaker level at Windows 100 %
    mute_local: bool = False
    stereo: bool = True  # a stereo pair plays left on one speaker, right on the other
    swap: bool = False  # ... the other way round
    # In game mode latency_ms and buffer_ms are the ones in effect, which may
    # have been raised meanwhile; these are what they start from ...
    game: bool = False
    game_latency_ms: int = GAME_LATENCY_MS
    game_buffer_ms: float = GAME_BUFFER_MS
    normal: Optional[Tuple[int, float]] = None  # ... and what to go back to afterwards
    source: Optional[str] = None
    duration: Optional[float] = None
    persistent: bool = False  # keep reconnecting for as long as it takes


def set_game(options: StreamOptions, on: bool) -> None:
    """Change between the normal latency settings and those for games."""
    if on == options.game:
        return
    options.game = on
    if on:
        options.normal = (options.latency_ms, options.buffer_ms)
        options.latency_ms, options.buffer_ms = options.game_latency_ms, options.game_buffer_ms
    elif options.normal is not None:
        options.latency_ms, options.buffer_ms = options.normal


def saved_options() -> StreamOptions:
    """Options as they were last left, with anything unusable replaced."""
    saved = config.load()
    options = StreamOptions()

    def number(key: str, low: float, high: float, default: float) -> float:
        try:
            value = float(saved.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if low <= value <= high else default

    options.latency_ms = int(
        number("latency_ms", MIN_LATENCY_MS, MAX_LATENCY_MS, DEFAULT_LATENCY_MS)
    )
    options.buffer_ms = number("buffer_ms", MIN_BUFFER_MS, MAX_BUFFER_MS, DEFAULT_BUFFER_MS)
    options.max_volume = number("max_volume", 1, 100, DEFAULT_MAX_VOLUME)
    options.mute_local = saved.get("mute_local") is True
    options.stereo = saved.get("stereo") is not False
    options.swap = saved.get("swap") is True
    options.game_latency_ms = int(
        number("game_latency_ms", MIN_LATENCY_MS, MAX_LATENCY_MS, GAME_LATENCY_MS)
    )
    options.game_buffer_ms = number("game_buffer_ms", MIN_BUFFER_MS, MAX_BUFFER_MS, GAME_BUFFER_MS)
    set_game(options, saved.get("game") is True)
    return options


_REMEMBERED = {
    "latency": "latency_ms",
    "latency_step": "latency_ms",
    "buffer": "buffer_ms",
    "max_volume": "max_volume",
    "mute": "mute_local",
    "stereo": "stereo",
    "swap": "swap",
    "game": "game",
}


def _needs_restart(options: StreamOptions) -> tuple:
    """The options a running stream cannot take on as it goes."""
    return (
        options.latency_ms, options.buffer_ms, options.source,
        options.stereo, options.swap, options.game,
    )


def apply_setting(command: Command, options: StreamOptions) -> bool:
    """Carry out a command that changes an option, and remember the new value.

    Returns True if a running stream has to restart for it to take effect.
    """
    name = command[0]
    value = command[1] if len(command) > 1 else None
    before = _needs_restart(options)
    if name == "latency":
        options.latency_ms = int(_clamp(value, MIN_LATENCY_MS, MAX_LATENCY_MS))
    elif name == "latency_step":
        options.latency_ms = int(
            _clamp(options.latency_ms + value, MIN_LATENCY_MS, MAX_LATENCY_MS)
        )
    elif name == "buffer":
        options.buffer_ms = float(_clamp(value, MIN_BUFFER_MS, MAX_BUFFER_MS))
    elif name == "max_volume":
        options.max_volume = float(_clamp(value, 1, 100))
    elif name == "mute":
        options.mute_local = (not options.mute_local) if value is None else bool(value)
    elif name == "stereo":
        options.stereo = (not options.stereo) if value is None else bool(value)
    elif name == "swap":
        options.swap = (not options.swap) if value is None else bool(value)
    elif name == "game":
        set_game(options, (not options.game) if value is None else bool(value))
    elif name == "source":
        options.source = value or None
    else:
        return False
    if name in _REMEMBERED:
        key = _REMEMBERED[name]
        value = getattr(options, key)
        if options.game and key in ("latency_ms", "buffer_ms"):
            key = f"game_{key}"  # each mode remembers its own
            setattr(options, key, value)
        config.save(**{key: value})
    return before != _needs_restart(options)


def pair_sides(receiver, options: StreamOptions) -> Optional[tuple]:
    """(left, right) speakers of a stereo pair that is to play in stereo, else None.

    A pair does not say which of its speakers is the left one. The order of
    their names is at least the same every time; ``swap`` turns it round.
    """
    members = list(getattr(receiver, "members", None) or ())
    if not options.stereo or len(members) != 2:
        return None
    left, right = sorted(members, key=lambda conf: (str(conf.name), str(conf.address)))
    return (right, left) if options.swap else (left, right)


class VolumeFollower:
    """Decides what the speaker volume should be.

    By default the speaker follows the Windows volume: the volume keys, the
    taskbar slider and the mute button all act on the AirPlay speaker. With a
    fixed level (``--volume``) Windows is ignored.

    Windows at 100 % maps to ``ceiling``, not to the speaker's own 100 %.
    Outputs such as HDMI monitors routinely sit at 100 % in Windows, and a
    HomePod at full volume is far louder than anyone means it to be.
    """

    def __init__(self, local, fixed: Optional[float], ceiling: float = 100.0) -> None:
        self.local = local
        self.fixed = fixed
        self.ceiling = ceiling
        self.sent: Optional[float] = None  # last level the speaker accepted

    def target(self) -> Optional[float]:
        """Level the speaker should be at; None = leave it alone."""
        if self.fixed is not None:
            return self.fixed
        if self.local is None:  # no local output device to follow
            return None
        # A mute airout applied itself (--mute-local) silences only the PC.
        if self.local.muted and not self.local.mute_held:
            return 0.0
        return self.local.volume * self.ceiling / 100.0

    def set(self, level: float) -> None:
        """Move the volume control (the fixed level, or the Windows volume) to level."""
        level = _clamp(level, 0.0, 100.0)
        if self.fixed is not None:
            self.fixed = level
        elif self.local is not None:
            self.local.set_volume(level)

    def nudge(self, delta: float) -> None:
        if self.fixed is not None:
            self.set(self.fixed + delta)
        elif self.local is not None:
            self.set(self.local.volume + delta)

    @property
    def pc_muted(self) -> bool:
        return self.local is not None and self.local.muted


class _GameWatch:
    """Lengthens the latency settings of game mode where they turn out too short.

    There are two separate things to run out of. The local buffer covers a PC
    that is busy; it widens by itself, in the gap that a dropout makes anyway
    (see jitter.py), and here that is only noted. The speaker's buffer covers
    the network. A speaker does not report a dropout, but it does ask for
    packets that got lost, and with little latency there is hardly time to
    send them again. One such moment may pass unheard; several in half a
    minute mean that it takes more latency, which needs a new stream.

    Nothing of this is saved: a bad evening should not make every later one
    slower. The next start begins with the short settings again.
    """

    def __init__(self, options: StreamOptions, view) -> None:
        self._options = options
        self._say = getattr(view, "remark", None) or view.message
        self._from: Optional[float] = None
        self._resent = 0
        self._losses: list = []  # when packets got lost

    def look(self, session) -> bool:
        """Call every now and then; True if the stream should start again."""
        options = self._options
        now = time.perf_counter()
        buffer = session.audio.buffer
        if buffer is not None and buffer.target_ms > options.buffer_ms:
            options.buffer_ms = buffer.target_ms
            self._say(f"game mode: dropouts on this PC; buffer up to {options.buffer_ms:.0f} ms")
        resent = hooks.stats.resent_packets
        if self._from is None:
            self._from = now + GAME_SETTLE_S
            self._resent = resent  # the count goes on from earlier streams
        if now < self._from:
            self._resent = resent
            return False
        if resent > self._resent:
            self._resent = resent
            if not self._losses or now - self._losses[-1] >= 1.0:
                self._losses.append(now)
        self._losses = [at for at in self._losses if now - at < GAME_LOSS_S]
        if len(self._losses) < GAME_LOSS_TIMES or options.latency_ms >= GAME_MAX_LATENCY_MS:
            return False
        options.latency_ms = min(GAME_MAX_LATENCY_MS, options.latency_ms + LATENCY_STEP_MS)
        self._say(f"game mode: the network loses packets; latency up to {options.latency_ms} ms")
        return True


async def _drive(
    session,
    task: asyncio.Task,
    follower: VolumeFollower,
    options: StreamOptions,
    view,
    commands: Callable[[], Iterable[Command]],
    deadline: Optional[float],
    pair_ready: Optional[asyncio.Task] = None,
) -> str:
    """Watch one session: carry out commands, sync volume, redraw.

    Returns what ended the session: quit, stop, device, restart, pair (the
    task ``pair_ready`` is done: both speakers can be used again), error or
    ended.
    """
    wanted = set()
    announced = False
    last_draw = 0.0
    last_look = time.perf_counter()
    watch = _GameWatch(options, view) if options.game else None
    try:
        while not task.done() and not wanted:
            await asyncio.wait({task}, timeout=0.1)
            if deadline is not None and time.perf_counter() >= deadline:
                wanted.add("quit")
            if pair_ready is not None and pair_ready.done():
                wanted.add("pair")
            if session.streaming and not announced:
                announced = True
                # Only now, so the PC is not left silent while a connection is still being made.
                if options.mute_local and follower.local is not None:
                    follower.local.set_mute(True)
                view.started(session)
            for command in commands():
                name = command[0]
                if name in ("quit", "stop"):
                    wanted.add(name)
                elif name == "volume_step":
                    follower.nudge(command[1])
                elif name == "volume":
                    follower.set(command[1])
                elif name == "look":
                    last_look = 0.0  # the output device was just switched: do not wait to notice
                else:
                    if name == "mute" and follower.local is not None:
                        muted = command[1] if len(command) > 1 else None
                        muted = (not follower.local.muted) if muted is None else bool(muted)
                        follower.local.set_mute(muted)
                        command = ("mute", muted)
                    if apply_setting(command, options):
                        wanted.add("restart")
                    follower.ceiling = options.max_volume
            if watch is not None and session.streaming and not wanted and watch.look(session):
                wanted.add("restart")
            want = follower.target() if session.streaming else None
            if want is not None and (follower.sent is None or abs(want - follower.sent) >= 0.5):
                if await session.set_volume(want):
                    follower.sent = want
            now = time.perf_counter()
            if now - last_draw >= 0.25:
                last_draw = now
                view.draw(session, follower)
            if now - last_look >= 1.0:
                last_look = now
                if _output_moved(follower, options):
                    wanted.add("device")
    finally:
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as ex:  # connection refused, dropped, ...
            session.error = ex
            if not wanted:
                wanted.add("error")
    for action in ("quit", "stop", "device", "restart", "pair", "error"):
        if action in wanted:
            return action
    return "ended"


def _output_moved(follower: VolumeFollower, options: StreamOptions) -> bool:
    """True if Windows now plays on another device than the one being captured.

    Capture is tied to one output device. If the user (or Windows, when a
    device appears) makes another one the default, the stream would carry
    silence from then on while everything looks fine.
    """
    if options.source is not None:  # a device was asked for by name: stay on it
        return False
    captured = getattr(follower.local, "device_id", None)
    if captured is None:
        return False
    from airout.localout import default_output_id

    current = default_output_id()
    return current is not None and current != captured


def _local_output():
    from airout.localout import LocalOutput, release_stale_mute

    try:
        release_stale_mute()
        return LocalOutput()
    except Exception:  # no default output device, or its volume is not reachable
        return None


async def _answer_time(conf, tries: int = 3, timeout: float = 1.5) -> float:
    """Median time, in seconds, a speaker takes to accept a connection (inf: it does not)."""
    from pyatv.const import Protocol

    try:
        service = conf.get_service(Protocol.RAOP) or conf.get_service(Protocol.AirPlay)
        address, port = str(conf.address), service.port
    except Exception:
        return float("inf")
    times = []
    for _ in range(tries):
        started = time.perf_counter()
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout)
        except Exception:
            times.append(float("inf"))
            continue
        times.append(time.perf_counter() - started)
        writer.close()
    return sorted(times)[len(times) // 2]


async def _answers(conf) -> bool:
    """True if a speaker can be reached right now."""
    for _ in range(2):  # one lost packet says nothing
        if await _answer_time(conf, tries=1) != float("inf"):
            return True
    return False


async def _pair_back(receiver, delay: float) -> list:
    """Wait until both speakers of a pair can be used (again); returns the two.

    Runs beside a stream that has to make do with one of them. Not before
    ``delay`` seconds, because changing over interrupts the sound.
    """
    from airout.receivers import discover

    await asyncio.sleep(delay)
    while True:
        try:
            members = list(receiver.members)
            if receiver.partner_missing:  # never seen so far: look for it
                for found in await discover():
                    if receiver.address in found.aliases and len(found.members) == 2:
                        members = list(found.members)
            if len(members) == 2 and all(await asyncio.gather(*map(_answers, members))):
                return members
        except Exception:
            pass  # no network at the moment
        await asyncio.sleep(PAIR_RETRY_S if receiver.partner_missing else PAIR_POLL_S)


def _faster_first(candidates: list, times: list) -> list:
    """Move a pair member to the front if it answers clearly faster than the first choice.

    Either speaker of a pair takes the stream, but the two can sit on very
    different Wi-Fi: one a few milliseconds away, the other hundreds. Audio
    with a short buffer only survives on the good path.
    """
    best = min(range(len(candidates)), key=times.__getitem__)
    if best == 0 or times[best] == float("inf"):
        return candidates
    if times[best] * 2 < times[0] and times[0] - times[best] > 0.03:
        return [candidates[best]] + [c for i, c in enumerate(candidates) if i != best]
    return candidates


async def _wait(
    seconds: float, commands: Callable[[], Iterable[Command]], options: StreamOptions
) -> Optional[str]:
    """Pause before reconnecting, still listening. Returns quit or stop if asked to."""
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        for command in commands():
            if command[0] in ("quit", "stop"):
                return command[0]
            apply_setting(command, options)
        await asyncio.sleep(0.1)
    return None


async def stream_to(
    receiver, options: StreamOptions, view, commands: Callable[[], Iterable[Command]]
) -> str:
    """Stream to one receiver until the user stops. Returns quit, stop or failed."""
    from airout.session import PairSession, Session
    from airout.winperf import RealtimeHints

    local = _local_output()
    follower = VolumeFollower(local, options.volume, options.max_volume)
    view.header(receiver, follower)
    config.save(speaker=receiver.name)

    # A stereo pair is reached through its leader, and which speaker that is
    # cannot always be told from the scan. Start with the best guess (the one
    # that worked last time, if the scan was undecided) and move on if it fails.
    candidates = receiver.candidates
    if not receiver.leader_known:
        worked = config.load().get("address")
        candidates.sort(key=lambda conf: str(conf.address) != worked)
    if len(candidates) > 1:
        times = await asyncio.gather(*(_answer_time(conf) for conf in candidates))
        ordered = _faster_first(candidates, list(times))
        if ordered[0] is not candidates[0]:
            slow, fast = times[0], min(times)
            was = "no answer" if slow == float("inf") else f"{slow * 1000:.0f} ms"
            view.message(
                f"pair member {ordered[0].address} answers faster "
                f"({fast * 1000:.0f} ms, the other: {was}); streaming through it"
            )
        candidates = ordered
    which = 0
    pair_failures = 0  # in a row; after a few, one speaker has to do ...
    pair_ready: Optional[asyncio.Task] = None  # ... until this finds both again
    pair_retry = PAIR_RETRY_S
    if receiver.partner_missing and options.stereo:
        view.message(
            "the other speaker of this stereo pair was not found; "
            "playing through one, and looking for the other meanwhile"
        )

    failures = 0
    deadline = time.perf_counter() + options.duration if options.duration else None
    try:
        with RealtimeHints():
            while True:
                # Start at the right level so the first sound is not a surprise.
                follower.sent = follower.target()
                grow_to_ms = GAME_MAX_BUFFER_MS if options.game else 0.0
                sides = pair_sides(receiver, options) if pair_failures < PAIR_TRIES else None
                waiting = sides is None and options.stereo and (
                    receiver.partner_missing or pair_sides(receiver, options) is not None
                )
                if waiting and pair_ready is None:
                    pair_ready = asyncio.create_task(_pair_back(receiver, pair_retry))
                elif not waiting and pair_ready is not None:
                    pair_ready.cancel()
                    pair_ready = None
                if sides is not None:
                    session = PairSession(
                        receiver,
                        left=sides[0],
                        right=sides[1],
                        latency_ms=options.latency_ms,
                        buffer_ms=options.buffer_ms,
                        volume=follower.sent,
                        source=options.source,
                        grow_to_ms=grow_to_ms,
                    )
                else:
                    session = Session(
                        receiver,
                        latency_ms=options.latency_ms,
                        buffer_ms=options.buffer_ms,
                        volume=follower.sent,
                        source=options.source,
                        grow_to_ms=grow_to_ms,
                        conf=candidates[which],
                    )
                started = time.perf_counter()
                task = asyncio.create_task(session.run())
                action = await _drive(
                    session, task, follower, options, view, commands, deadline, pair_ready
                )
                lasted = time.perf_counter() - started
                if sides is None and lasted > 10 and len(candidates) > 1 \
                        and session.audio.buffer is not None:
                    config.save(address=str(candidates[which].address))
                if sides is not None and lasted > 30:
                    pair_failures = 0
                    pair_retry = PAIR_RETRY_S
                elif action == "restart":
                    pair_failures = 0  # settings changed: both speakers get another chance

                if action in ("quit", "stop"):
                    return action
                if action == "device":
                    held = local is not None and local.mute_held
                    if local is not None:
                        local.restore()  # un-mute the device that is being left
                    local = follower.local = _local_output()
                    if held and options.mute_local and local is not None:
                        local.set_mute(True)  # no burst of sound on the new one meanwhile
                    view.message("Windows now plays on another output device; following it")
                    continue
                if action == "pair":
                    receiver.members = pair_ready.result()
                    receiver.speakers = 2
                    receiver.partner_missing = False
                    candidates = receiver.candidates
                    which = 0
                    pair_ready = None
                    pair_failures = PAIR_TRIES - 1  # one attempt: the sound is waiting
                    pair_retry = min(PAIR_RETRY_MAX_S, pair_retry * 2)  # should it fail
                    failures = 0
                    view.message("both speakers of the pair can be reached; going back to stereo")
                    continue
                if action == "restart":
                    view.message(
                        f"restarting: latency {options.latency_ms} ms, "
                        f"buffer {options.buffer_ms:.0f} ms"
                    )
                    continue

                # The stream ended on its own: report and reconnect.
                if lasted > 30:
                    failures = 0
                failures += 1
                error = session.error
                reason = "stream ended" if error is None else (str(error) or type(error).__name__)
                if failures > MAX_RECONNECTS and not options.persistent:
                    view.message(f"error: {reason}; gave up after {MAX_RECONNECTS} attempts")
                    return "failed"
                if local is not None:
                    local.restore()  # no stream, so the PC gets its own sound back meanwhile
                if sides is None:
                    which = (which + 1) % len(candidates)
                else:
                    up = await asyncio.gather(*(_answers(conf) for conf in candidates))
                    # With neither in reach it is the network that is gone (a
                    # restarted router, a PC back from sleep), not the pair
                    # that does not work: both are wanted when it returns.
                    if any(up):
                        pair_failures += 1
                    if pair_failures >= PAIR_TRIES:
                        which = up.index(True)
                        view.message(
                            "could not keep both speakers of the pair playing; going on "
                            "with one, and back to both as soon as that works"
                        )
                single = sides is None or pair_failures >= PAIR_TRIES
                via = f" via {candidates[which].address}" if single and len(candidates) > 1 else ""
                delay = min(30, 2 ** min(failures, 5)) if options.persistent else 2
                count = failures if options.persistent else f"{failures}/{MAX_RECONNECTS}"
                view.message(f"{reason}; reconnecting{via} in {delay} s (attempt {count})...")
                asked = await _wait(delay, commands, options)
                if asked:
                    return asked
    finally:
        if pair_ready is not None:
            pair_ready.cancel()
        if local is not None:
            local.restore()
