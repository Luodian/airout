"""Terminal front ends.

``LineView``  - the one-line status of ``airout stream``.
``PanelView`` - the small full-screen panel you get by running ``airout`` alone,
                together with :func:`pick_speaker`.

Both are plain console output (ANSI escapes, no extra dependency) and both are
driven by the same loop in ``cli.py``.
"""

from __future__ import annotations

import asyncio
import ctypes
import math
import sys
import time
import unicodedata
from ctypes import wintypes
from typing import Awaitable, Callable, List, Optional

from airout import __version__, hooks
from airout.player import LATENCY_STEP_MS, VOLUME_STEP

KEYS_HELP = "keys: q quit | + - volume | [ ] latency | g game mode | m mute this PC"


# --- keyboard and text helpers ----------------------------------------------


def read_keys() -> List[str]:
    """Keys pressed since the last call. Arrows come back as UP / DOWN."""
    if sys.platform != "win32" or not sys.stdin.isatty():
        return []
    import msvcrt

    pressed = []
    while msvcrt.kbhit():
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # prefix of arrow and function keys
            name = {"H": "UP", "P": "DOWN"}.get(msvcrt.getwch())
            if name:
                pressed.append(name)
            continue
        pressed.append(ch)
    return pressed


_KEY_COMMANDS = {
    "q": ("quit",),
    "\x1b": ("quit",),
    "\x03": ("quit",),
    "s": ("stop",),
    "+": ("volume_step", +VOLUME_STEP),
    "=": ("volume_step", +VOLUME_STEP),
    "-": ("volume_step", -VOLUME_STEP),
    "_": ("volume_step", -VOLUME_STEP),
    "[": ("latency_step", -LATENCY_STEP_MS),
    "]": ("latency_step", +LATENCY_STEP_MS),
    "m": ("mute", None),
    "g": ("game", None),
}


def read_commands() -> List[tuple]:
    """Keys pressed since the last call, as commands for the streaming loop."""
    return [_KEY_COMMANDS[k.lower()] for k in read_keys() if k.lower() in _KEY_COMMANDS]


def enable_ansi() -> bool:
    """Turn on escape-sequence handling in the Windows console."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(wintypes.HANDLE(handle), ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(wintypes.HANDLE(handle), mode.value | 0x0004))
    except (OSError, AttributeError):
        return False


def level_cells(peak: float, cells: int) -> int:
    """Map a 0..1 peak to a meter length on a 48 dB scale."""
    if peak <= 0:
        return 0
    db = 20 * math.log10(min(peak, 1.0))
    return max(0, min(cells, round((db + 48) / 48 * cells)))


def bar(filled: int, cells: int, full: str = "#", empty: str = "-") -> str:
    filled = max(0, min(cells, filled))
    return full * filled + empty * (cells - filled)


def display_width(text: str) -> int:
    """Columns a string takes; CJK characters are two wide."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _volume_note(follower) -> str:
    if follower.fixed is not None:
        return "fixed"
    if follower.local is None:
        return "left as the speaker has it"
    return f"follows Windows (Windows 100 = speaker {follower.ceiling:.0f})"


# --- one-line view ----------------------------------------------------------


class LineView:
    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet

    def header(self, receiver, follower) -> None:
        print(f"airout {__version__} -> {receiver.name} ({receiver.kind}, {receiver.address})")
        if follower.fixed is not None:
            print(f"volume: fixed at {follower.fixed:.0f}%")
        else:
            print(f"volume: {_volume_note(follower)}")

    def started(self, session) -> None:
        src = session.audio.capture.source
        self.message(f"capturing: {src.name} ({src.sample_rate} Hz)")
        if getattr(session, "note", ""):
            print(session.note)
        print(KEYS_HELP)

    def message(self, text: str) -> None:
        self._clear()
        print(text)

    def draw(self, session, follower) -> None:
        if self.quiet:
            return
        audio = session.audio
        if not session.streaming or audio.buffer is None:
            line = "  connecting..."
        else:
            capture = audio.capture
            peak, capture.peak = capture.peak, 0.0
            volume = follower.sent
            parts = [
                f"  vol {volume:3.0f}%" if volume is not None else "  vol  ?",
                f"latency {session.latency_ms} ms",
                f"buffer {audio.buffer.fill_ms:3.0f} ms",
                f"[{bar(level_cells(peak, 10), 10)}]",
                f"underruns {audio.buffer.underruns}",
                f"resent {hooks.stats.resent_packets}",
            ]
            if follower.pc_muted:
                parts.append("PC muted")
            line = " | ".join(parts)
        sys.stdout.write("\r" + line.ljust(100)[:118])
        sys.stdout.flush()

    def close(self) -> None:
        self._clear()

    def _clear(self) -> None:
        if not self.quiet:
            sys.stdout.write("\r" + " " * 100 + "\r")
            sys.stdout.flush()


# --- panel view -------------------------------------------------------------

_FULL, _EMPTY = "\u2588", "\u2591"  # solid and light blocks
_BAR = 24


class PanelView:
    """A panel that redraws in place on the terminal's alternate screen."""

    quiet = False

    def __init__(self) -> None:
        self.note = ""
        self._receiver = None
        self._started: Optional[float] = None
        self._opened = False

    def open(self) -> None:
        enable_ansi()
        sys.stdout.write("\x1b[?1049h\x1b[?25l")  # alternate screen, hide cursor
        sys.stdout.flush()
        self._opened = True

    def close(self) -> None:
        if self._opened:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            self._opened = False

    def render(self, lines: List[str]) -> None:
        body = "".join(f"  {line}\x1b[K\r\n" for line in lines)
        sys.stdout.write("\x1b[H\r\n" + body + "\x1b[J")
        sys.stdout.flush()

    # the same interface as LineView, used by the streaming loop

    def header(self, receiver, follower) -> None:
        self._receiver = receiver
        self._started = None
        self.note = ""

    def started(self, session) -> None:
        self._started = time.perf_counter()

    def message(self, text: str) -> None:
        self.note = text

    def draw(self, session, follower) -> None:
        rx = self._receiver
        lines = [f"airout {__version__}", ""]
        audio = session.audio
        if not session.streaming or audio.buffer is None:
            lines += [f"\u25b6 {rx.name}", f"  {rx.kind}", "", "connecting..."]
            lines += ["", "", "", "", ""]
        else:
            capture = audio.capture
            peak, capture.peak = capture.peak, 0.0
            elapsed = int(time.perf_counter() - (self._started or time.perf_counter()))
            clock = f"{elapsed // 3600:02d}:{elapsed % 3600 // 60:02d}:{elapsed % 60:02d}"
            volume = follower.sent or 0.0
            lines += [
                f"\u25b6 {rx.name}    {clock}",
                f"  {rx.kind}  <-  {capture.source.name}",
                "",
                f"Volume   {bar(round(volume / 100 * _BAR), _BAR, _FULL, _EMPTY)}  "
                f"{volume:3.0f}%   {_volume_note(follower)}",
                f"Level    {bar(level_cells(peak, _BAR), _BAR, _FULL, _EMPTY)}",
                f"Latency  {session.latency_ms} ms at the speaker + "
                f"{audio.buffer.fill_ms:.0f} ms here",
                f"Health   underruns {audio.buffer.underruns}   "
                f"packets resent {hooks.stats.resent_packets}",
                f"This PC  {'muted' if follower.pc_muted else 'sound on'}",
                "",
            ]
        lines += [
            "+ -  volume    [ ]  latency    g  game mode    m  mute this PC    s  stop    q  quit",
            "",
            self.note,
        ]
        self.render(lines)


async def pick_speaker(
    panel: PanelView,
    discover: Callable[[], Awaitable[list]],
    preferred: Optional[str],
    note: str = "",
):
    """Let the user choose a speaker with the arrow keys. None means quit."""
    receivers: Optional[list] = None
    index = 0
    dirty = True
    while True:
        if receivers is None:
            panel.render([f"airout {__version__}", "", "Looking for AirPlay speakers..."])
            receivers = await discover()
            names = [rx.name for rx in receivers]
            index = names.index(preferred) if preferred in names else 0
            dirty = True
        if dirty:
            dirty = False
            lines = [f"airout {__version__}", ""]
            if receivers:
                width = max(display_width(rx.name) for rx in receivers)
                lines += ["Play this PC's sound on:", ""]
                for i, rx in enumerate(receivers):
                    mark = ">" if i == index else " "
                    lines.append(f"{mark} {i + 1}  {pad(rx.name, width)}   {rx.kind}")
                lines += ["", "Up/Down  choose     Enter  start     r  search again     q  quit"]
            else:
                lines += [
                    "No AirPlay speakers found.",
                    "Check that this PC is on the same network as them.",
                    "",
                    "r  search again     q  quit",
                ]
            lines += ["", note]
            panel.render(lines)
        await asyncio.sleep(0.05)
        for key in read_keys():
            dirty = True
            if key in ("q", "Q", "\x1b", "\x03"):
                return None
            if key in ("r", "R"):
                receivers, note = None, ""
                break
            if not receivers:
                continue
            if key == "UP":
                index = (index - 1) % len(receivers)
            elif key == "DOWN":
                index = (index + 1) % len(receivers)
            elif key.isdigit() and 1 <= int(key) <= len(receivers):
                index = int(key) - 1
                key = "\r"
            if key == "\r":
                chosen = receivers[index]
                if chosen.needs_pairing:
                    note = f"{chosen.name} requires pairing, which airout does not support yet."
                else:
                    return chosen
