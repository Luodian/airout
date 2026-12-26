"""A small jitter buffer between the capture thread and the AirPlay sender.

The sound card produces audio on its own clock; the sender consumes it on the
PC's clock. Three things have to be absorbed between them:

* scheduling jitter - a few milliseconds of cushion (``target_ms``);
* gaps - WASAPI loopback delivers nothing while Windows plays nothing, so an
  empty buffer simply means "send silence";
* clock drift - the two clocks differ by some tens of ppm. Instead of letting
  the buffer run dry or overflow every so often (an audible glitch), a single
  frame is dropped or repeated now and then, at the spot in the chunk where
  two neighbouring frames are most alike. That is inaudible.
"""

from __future__ import annotations

import threading
from time import perf_counter
from typing import Optional

import numpy as np

BYTES_PER_FRAME = 4  # 16-bit stereo

_EMA_ALPHA = 0.01  # fill level smoothing, per captured chunk (about 1 s)
_SLIP_GAIN = 0.0005  # frames to slip per chunk, per frame of fill error
_MAX_DEBT = 2.0
_PAUSE_S = 0.1  # audio that stays away longer than this was stopped, not late
_GROW_MS = 10.0  # how much more cushion after dropouts, if that is wanted ...
_GROW_WITHIN_S = 60.0  # ... and they come closer together than this


def _most_alike(frames: np.ndarray) -> int:
    """Index i where frames[i] and frames[i + 1] differ the least."""
    diff = np.abs(np.diff(frames.astype(np.int32), axis=0)).sum(axis=1)
    return int(np.argmin(diff))


class _Dropouts:
    """Counts the times the buffer ran dry, and can widen the cushion for them.

    When it runs dry there is no telling why: the audio is late, or whatever
    was playing has simply stopped. The next audio tells - late audio is there
    within a few chunks - so that is when it is counted. The buffer has to be
    filled again at that moment anyway, which makes it the one moment at which
    a larger cushion costs no further interruption. A single dropout is no
    reason for one, though; the second within a minute is.
    """

    def __init__(self, target_ms: float, grow_to_ms: float) -> None:
        self.target_ms = float(target_ms)
        self.count = 0
        self._grow_to = grow_to_ms
        self._dry = False
        self._last = float("-inf")

    def ran_dry(self) -> None:
        self._dry = True

    def audio_came(self, gap: float) -> bool:
        """New audio, ``gap`` seconds after the last. True if the target was raised."""
        if not self._dry:
            return False
        self._dry = False
        if gap >= _PAUSE_S:
            return False
        self.count += 1
        now = perf_counter()
        again, self._last = now - self._last < _GROW_WITHIN_S, now
        if not again or self.target_ms >= self._grow_to:
            return False
        self.target_ms = min(self._grow_to, self.target_ms + _GROW_MS)
        return True


class JitterBuffer:
    def __init__(
        self, rate: int, target_ms: float, max_ms: float = 250.0, grow_to_ms: float = 0.0
    ) -> None:
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._rate = rate
        self._dropouts = _Dropouts(target_ms, grow_to_ms)
        self._aim(target_ms)
        self._max = int(rate * max_ms / 1000) * BYTES_PER_FRAME
        self._playing = False
        self._ema = float(self._target_frames)
        self._debt = 0.0
        self._last_write = 0.0
        self.overruns = 0
        self.slips = 0

    def _aim(self, target_ms: float) -> None:
        self._target_frames = max(1, int(self._rate * target_ms / 1000))
        self._target = self._target_frames * BYTES_PER_FRAME

    @property
    def underruns(self) -> int:
        return self._dropouts.count

    @property
    def target_ms(self) -> float:
        return self._dropouts.target_ms

    @property
    def fill_ms(self) -> float:
        return len(self._buf) / BYTES_PER_FRAME * 1000.0 / self._rate

    def write(self, frames: np.ndarray) -> None:
        """Add int16 frames of shape (n, 2). Called on the capture thread."""
        n = len(frames)
        if n == 0:
            return

        if self._playing and n > 8:
            fill = len(self._buf) // BYTES_PER_FRAME + n
            self._ema += (fill - self._ema) * _EMA_ALPHA
            debt = self._debt + (self._ema - self._target_frames) * _SLIP_GAIN
            self._debt = max(-_MAX_DEBT, min(_MAX_DEBT, debt))
            if self._debt >= 1.0:
                frames = np.delete(frames, _most_alike(frames), axis=0)
                self._debt -= 1.0
                self.slips += 1
            elif self._debt <= -1.0:
                i = _most_alike(frames)
                mid = (frames[i].astype(np.int32) + frames[i + 1]) // 2
                frames = np.insert(frames, i + 1, mid.astype(np.int16), axis=0)
                self._debt += 1.0
                self.slips += 1

        # AirPlay wants big-endian samples on the wire.
        data = frames.astype(">i2").tobytes()
        with self._lock:
            if self._dropouts.audio_came(perf_counter() - self._last_write):
                self._aim(self._dropouts.target_ms)
            self._buf += data
            if not self._playing:
                # Nobody is reading yet (the connection is still being set up).
                # Keep only the newest cushion: anything older would be played
                # late and stay late for the rest of the session.
                if len(self._buf) > self._target:
                    del self._buf[: len(self._buf) - self._target]
            elif len(self._buf) > self._max:
                del self._buf[: len(self._buf) - self._target]
                self.overruns += 1
                self._reset_drift()
        self._last_write = perf_counter()

    def read(self, nbytes: int) -> Optional[bytes]:
        """Return exactly ``nbytes``, or None when silence should be sent."""
        with self._lock:
            if not self._playing:
                if len(self._buf) < self._target:
                    return None
                self._playing = True
                self._reset_drift()
            if len(self._buf) < nbytes:
                self._playing = False
                self._dropouts.ran_dry()
                return None
            data = bytes(self._buf[:nbytes])
            del self._buf[:nbytes]
            return data

    def _reset_drift(self) -> None:
        self._ema = float(self._target_frames)
        self._debt = 0.0


class SharedBuffer:
    """One capture feeding several senders that must stay sample-aligned.

    Two speakers that play the two channels of one recording have to play the
    same instant of it at the same moment. Each sender's stream runs on a
    timeline that follows the wall clock, and the speaker plays whatever was
    sent at position P a fixed time after P. So the senders do not take turns
    at a queue: each asks for the frames that belong at its own position, and
    two senders asking about the same position get the same frames, whenever
    they ask.

    Everything else is as in :class:`JitterBuffer`: a cushion of ``target_ms``
    between the newest audio and the sender that is furthest ahead, silence
    when nothing is being played, and single-frame slips against clock drift.
    """

    def __init__(
        self, rate: int, target_ms: float, readers: int = 2,
        max_ms: float = 250.0, keep_ms: float = 1000.0, grow_to_ms: float = 0.0,
    ) -> None:
        self._lock = threading.Lock()
        self._rate = rate
        self._readers = readers
        self._dropouts = _Dropouts(target_ms, grow_to_ms)
        self._target = max(1, int(rate * target_ms / 1000))
        self._max = int(rate * max_ms / 1000)
        self._keep = int(rate * keep_ms / 1000)
        self._buf = bytearray()
        self._first = 0  # index, in frames written so far, of the first frame still held
        self._written = 0
        self._origin: Optional[int] = None  # timeline position of index 0; None = not playing
        self._lead = 0  # one past the newest index any sender has taken
        self._heads: dict = {}  # sender -> (position, when) of its latest request
        self._ema = float(self._target)
        self._debt = 0.0
        self._last_write = 0.0
        self.overruns = 0
        self.slips = 0

    @property
    def underruns(self) -> int:
        return self._dropouts.count

    @property
    def target_ms(self) -> float:
        return self._dropouts.target_ms

    @property
    def fill_ms(self) -> float:
        behind = self._written - (self._lead if self._origin is not None else self._first)
        return max(0, behind) * 1000.0 / self._rate

    def write(self, frames: np.ndarray) -> None:
        """Add int16 frames of shape (n, 2). Called on the capture thread."""
        n = len(frames)
        if n == 0:
            return
        if self._origin is not None and n > 8:
            fill = self._written - self._lead + n
            self._ema += (fill - self._ema) * _EMA_ALPHA
            debt = self._debt + (self._ema - self._target) * _SLIP_GAIN
            self._debt = max(-_MAX_DEBT, min(_MAX_DEBT, debt))
            if self._debt >= 1.0:
                frames = np.delete(frames, _most_alike(frames), axis=0)
                self._debt -= 1.0
                self.slips += 1
            elif self._debt <= -1.0:
                i = _most_alike(frames)
                mid = (frames[i].astype(np.int32) + frames[i + 1]) // 2
                frames = np.insert(frames, i + 1, mid.astype(np.int16), axis=0)
                self._debt += 1.0
                self.slips += 1

        data = frames.astype(">i2").tobytes()
        with self._lock:
            if self._dropouts.audio_came(perf_counter() - self._last_write):
                self._target = int(self._rate * self._dropouts.target_ms / 1000)
            self._buf += data
            self._written += len(frames)
            if self._origin is None:
                self._drop_before(self._written - self._target)  # only the newest cushion
            elif self._written - self._lead > self._max:
                self._origin = None  # the senders fell far behind: start over
                self.overruns += 1
                self._drop_before(self._written - self._target)
            else:
                self._drop_before(self._lead - self._keep)
        self._last_write = perf_counter()

    def _drop_before(self, index: int) -> None:
        if index > self._first:
            del self._buf[: (index - self._first) * BYTES_PER_FRAME]
            self._first = index

    def read(self, sender: object, position: int, nframes: int) -> Optional[bytes]:
        """Frames for ``position`` on the timeline, or None when silence should be sent."""
        now = perf_counter()
        with self._lock:
            self._heads[sender] = (position, now)
            if self._origin is None:
                if len(self._heads) < self._readers or self._written - self._first < self._target:
                    return None
                # Start with the cushion between the newest audio and the sender
                # that is furthest ahead; the others then read older audio.
                lead = max(p + (now - t) * self._rate for p, t in self._heads.values())
                self._origin = int(round(lead)) - (self._written - self._target)
                self._lead = self._written - self._target
                self._ema = float(self._target)
                self._debt = 0.0
            index = position - self._origin
            if index + nframes > self._written:
                self._origin = None
                self._drop_before(self._written)  # what is left was sent already: refill first
                self._dropouts.ran_dry()
                return None
            if index < self._first:
                return None  # from before the start, or too long ago to still have
            if index + nframes > self._lead:
                self._lead = index + nframes
            at = (index - self._first) * BYTES_PER_FRAME
            return bytes(self._buf[at : at + nframes * BYTES_PER_FRAME])

    def forget(self, sender: object) -> None:
        with self._lock:
            self._heads.pop(sender, None)
