"""Discovery and streaming on a thread of their own, for a window to drive.

The window's thread only ever calls :meth:`Engine.send` (a command goes into a
queue) and :meth:`Engine.snapshot` (numbers are read). Everything that waits on
the network or streams audio happens on the engine thread, so the packet
pacing never has to share an event loop with drawing. The one thing done on
the caller's thread is listing and switching the PC's output devices: those
are slow calls into Windows that the pacing should not wait for either.

``DemoEngine`` has the same surface and makes everything up; it is what
``airout gui --demo`` and the interface tests run against.
"""

from __future__ import annotations

import asyncio
import math
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np

from airout import hooks
from airout.localout import Output
from airout.player import StreamOptions, apply_setting, set_game, stream_to
from airout.receivers import Receiver

SCAN_TIMEOUT = 3.0


@dataclass
class Snapshot:
    """What a front end needs to draw one frame."""

    phase: str = "idle"  # idle, scanning, connecting or live
    receivers: List[Receiver] = field(default_factory=list)
    target: Optional[Receiver] = None
    sources: List[str] = field(default_factory=list)
    outputs: List[Output] = field(default_factory=list)  # the PC's own output devices
    elapsed: float = 0.0
    capturing: str = ""  # the device being captured
    volume: Optional[float] = None  # Windows volume, 0-100
    speaker_volume: Optional[float] = None
    pc_muted: bool = False
    fill_ms: float = 0.0
    underruns: int = 0
    slips: int = 0
    resent: int = 0
    peak: float = 0.0
    wave: Optional[np.ndarray] = None  # newest packet as int16 (n, 2); None = silence
    log: List[str] = field(default_factory=list)  # lines since the last snapshot


class Engine:
    def __init__(self, options: StreamOptions) -> None:
        self.options = options
        self._inbox: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._log: "queue.SimpleQueue[str]" = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, name="airout-engine", daemon=True)
        self._phase = "idle"
        self._receivers: List[Receiver] = []
        self._sources: List[str] = []
        self._target: Optional[Receiver] = None
        self._next_target: Optional[Receiver] = None
        self._session = None
        self._started: Optional[float] = None
        self._volume: Optional[float] = None
        self._speaker_volume: Optional[float] = None
        self._pc_muted = False
        self._blocks_seen = -1
        self._outputs: List[Output] = []
        self._outputs_at = 0.0

    # --- called from the window's thread ------------------------------------

    def start(self) -> None:
        self._thread.start()

    def send(self, *command) -> None:
        """Queue a command: scan, engage <receiver>, stop, quit, output <id>, or a setting."""
        if command and command[0] == "output":
            self._switch_output(command[1])
        else:
            self._inbox.put(command)

    def _switch_output(self, device_id: str) -> None:
        """Make Windows play on another device. A running stream notices and follows."""
        from airout.localout import set_default_output

        name = next((out.name for out in self._outputs if out.id == device_id), "another device")
        try:
            set_default_output(device_id)
        except Exception as ex:
            self._say(f"error: could not switch the PC output: {ex}")
        else:
            self._say(f"pc output -> {name}")
            self._inbox.put(("look",))  # a running stream should follow at once
        self._outputs_at = 0.0  # look again right away

    def _outputs_now(self) -> List[Output]:
        now = time.perf_counter()
        if now - self._outputs_at >= 1.0:
            self._outputs_at = now
            try:
                from airout.localout import list_outputs

                self._outputs = list_outputs()
            except Exception:
                pass  # keep the last list
        return self._outputs

    def close(self, timeout: float = 6.0) -> None:
        """Stop streaming, put the PC's mute back, end the thread."""
        self.send("quit")
        if self._thread.is_alive():
            self._thread.join(timeout)

    def snapshot(self) -> Snapshot:
        snap = Snapshot(
            phase=self._phase,
            receivers=self._receivers,
            target=self._target,
            sources=self._sources,
            outputs=self._outputs_now(),
            volume=self._volume,
            speaker_volume=self._speaker_volume,
            pc_muted=self._pc_muted,
            resent=hooks.stats.resent_packets,
        )
        session = self._session
        if session is not None:
            capture, buffer = session.audio.capture, session.audio.buffer
            if capture is not None and buffer is not None and capture.source is not None:
                snap.capturing = capture.source.name
                snap.fill_ms = buffer.fill_ms
                snap.underruns = buffer.underruns
                snap.slips = buffer.slips
                snap.peak, capture.peak = capture.peak, 0.0
                # No new packet since the last look means Windows is silent.
                if capture.blocks != self._blocks_seen:
                    self._blocks_seen = capture.blocks
                    snap.wave = capture.last
        if self._started is not None:
            snap.elapsed = time.perf_counter() - self._started
        while True:
            try:
                snap.log.append(self._log.get_nowait())
            except queue.Empty:
                break
        return snap

    # --- the view that the streaming loop reports to (engine thread) --------

    def header(self, receiver, follower) -> None:
        self._say(f"target {receiver.name} @ {receiver.address}")

    def started(self, session) -> None:
        src = session.audio.capture.source
        if self._started is None:
            self._started = time.perf_counter()
        self._say(
            f"link up: {src.name} {src.sample_rate} Hz -> 44100 Hz, "
            f"speaker buffer {session.latency_ms} ms"
        )
        note = getattr(session, "note", "")
        if note:
            self._say(note)

    def message(self, text: str) -> None:
        self._phase = "connecting"  # every message from the loop precedes a new attempt
        self._say(text)

    def remark(self, text: str) -> None:
        self._say(text)  # the stream goes on

    def draw(self, session, follower) -> None:
        self._session = session
        self._phase = "live" if session.streaming else "connecting"
        self._volume = follower.local.volume if follower.local is not None else None
        self._speaker_volume = follower.sent
        self._pc_muted = follower.pc_muted

    # --- engine thread ------------------------------------------------------

    def _say(self, text: str) -> None:
        self._log.put(str(text))

    def _run(self) -> None:
        from airout.winperf import PreciseEventLoop

        try:
            import comtypes

            comtypes.CoInitialize()  # the Windows volume is reached through COM
        except Exception:
            pass
        try:
            with asyncio.Runner(loop_factory=PreciseEventLoop) as runner:
                runner.run(self._main())
        except Exception as ex:
            self._say(f"error: engine stopped: {ex!r}")
        self._phase = "idle"

    async def _main(self) -> None:
        while True:
            try:
                command = self._inbox.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.05)
                continue
            name = command[0]
            if name == "quit":
                return
            if name == "scan":
                await self._scan()
            elif name == "engage":
                receiver = command[1]
                while receiver is not None:
                    if await self._stream(receiver) == "quit":
                        return
                    receiver, self._next_target = self._next_target, None
            else:
                apply_setting(command, self.options)

    async def _scan(self) -> None:
        from airout.capture import list_sources
        from airout.receivers import discover

        self._phase = "scanning"
        self._say("scanning for AirPlay receivers...")
        try:
            self._receivers = await discover(SCAN_TIMEOUT)
            self._sources = [src.name for src in list_sources()]
        except Exception as ex:
            self._say(f"error: scan failed: {ex}")
        else:
            found = len(self._receivers)
            self._say(f"scan done: {found} receiver{'' if found == 1 else 's'} in range")
        self._phase = "idle"

    async def _stream(self, receiver: Receiver) -> str:
        self._target = receiver
        self._phase = "connecting"
        self._blocks_seen = -1
        try:
            result = await stream_to(receiver, self.options, self, self._commands)
        except Exception as ex:
            self._say(f"error: {ex}")
            result = "failed"
        self._session = None
        self._started = None
        self._speaker_volume = None
        self._phase = "idle"
        self._say("link down" if result != "failed" else "link lost")
        return result

    def _commands(self) -> List[tuple]:
        """Commands for the running stream, since the last call."""
        out = []
        while True:
            try:
                command = self._inbox.get_nowait()
            except queue.Empty:
                return out
            name = command[0]
            if name == "scan":
                continue  # not while live
            if name == "engage":
                if command[1] is not self._target:
                    self._next_target = command[1]
                    out.append(("stop",))
                continue
            out.append(command)


class DemoEngine:
    """Same surface as :class:`Engine`, with made-up receivers and signal."""

    def __init__(self, options: StreamOptions) -> None:
        self.options = options
        self._receivers = [
            Receiver("Living Room", "192.168.1.20", "AudioAccessory6,1", None, speakers=2),
            Receiver("Kitchen", "192.168.1.21", "AudioAccessory6,1", None),
            Receiver("Bedroom TV", "192.168.1.30", "AppleTV14,1", None, needs_pairing=True),
        ]
        self._found: List[Receiver] = []
        self._phase = "idle"
        self._until = 0.0
        self._target: Optional[Receiver] = None
        self._started: Optional[float] = None
        self._volume = 34.0
        self._muted = False
        self._log: List[str] = []
        self._outputs = ["Headphones (Demo USB)", "Monitor (Demo HDMI)", "Speakers (Demo Audio)"]
        self._output = self._outputs[2]

    def start(self) -> None:
        pass

    def close(self, timeout: float = 0.0) -> None:
        self._phase = "idle"

    def send(self, *command) -> None:
        name = command[0]
        now = time.perf_counter()
        if name == "scan" and self._phase == "idle":
            self._phase, self._until = "scanning", now + 0.3
            self._log.append("scanning for AirPlay receivers...")
        elif name == "engage":
            self._target = command[1]
            self._phase, self._until = "connecting", now + 0.4
            self._muted = self.options.mute_local
            self._log.append(f"target {self._target.name} @ {self._target.address}")
        elif name in ("stop", "quit"):
            if self._phase in ("connecting", "live"):
                self._log.append("link down")
            self._phase, self._started = "idle", None
        elif name == "volume":
            self._volume = float(command[1])
        elif name == "volume_step":
            self._volume = max(0.0, min(100.0, self._volume + command[1]))
        elif name == "mute":
            value = command[1] if len(command) > 1 else None
            self._muted = (not self._muted) if value is None else bool(value)
            self.options.mute_local = self._muted
        elif name == "latency":
            self.options.latency_ms = int(command[1])
        elif name == "latency_step":
            self.options.latency_ms = max(50, min(2000, self.options.latency_ms + command[1]))
        elif name == "buffer":
            self.options.buffer_ms = float(command[1])
        elif name == "max_volume":
            self.options.max_volume = float(command[1])
        elif name == "source":
            self.options.source = command[1] or None
        elif name in ("stereo", "swap"):
            value = command[1] if len(command) > 1 else None
            now_on = (not getattr(self.options, name)) if value is None else bool(value)
            setattr(self.options, name, now_on)
        elif name == "game":
            value = command[1] if len(command) > 1 else None
            set_game(self.options, (not self.options.game) if value is None else bool(value))
        elif name == "output" and command[1] in self._outputs:
            self._output = command[1]
            self._log.append(f"pc output -> {self._output}")

    def snapshot(self) -> Snapshot:
        now = time.perf_counter()
        if self._phase == "scanning" and now >= self._until:
            self._phase, self._found = "idle", self._receivers
            self._log.append(f"scan done: {len(self._found)} receivers in range")
        elif self._phase == "connecting" and now >= self._until:
            self._phase, self._started = "live", now
            self._log.append(
                f"link up: {self._output} 48000 Hz -> 44100 Hz, "
                f"speaker buffer {self.options.latency_ms} ms"
            )
        snap = Snapshot(
            phase=self._phase,
            receivers=self._found,
            target=self._target,
            sources=["Speakers (Demo Audio)", "Headphones (Demo USB)"],
            outputs=[
                Output(
                    name, name, name == self._output,
                    name == self._output and self._muted and self._phase == "live",
                )
                for name in self._outputs
            ],
            log=self._log,
        )
        self._log = []
        if self._phase == "live":
            t = np.arange(441) / 44100.0 + now
            tone = 0.45 * np.sin(2 * math.pi * 330 * t) + 0.25 * np.sin(2 * math.pi * 1210 * t)
            tone *= 0.6 + 0.4 * math.sin(now * 2.1)
            pcm = (tone * 32767).astype(np.int16)
            snap.wave = np.column_stack((pcm, pcm))
            snap.peak = float(np.abs(tone).max())
            snap.elapsed = now - self._started + 754
            snap.capturing = self.options.source or self._output
            snap.volume = self._volume
            snap.speaker_volume = self._volume * self.options.max_volume / 100
            snap.pc_muted = self._muted
            snap.fill_ms = self.options.buffer_ms * (0.8 + 0.08 * math.sin(now * 3))
            snap.slips = int(snap.elapsed / 0.4)
        return snap
