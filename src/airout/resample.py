"""A streaming sample-rate converter that does not hold audio back.

Most sound cards run at 48 kHz; AirPlay wants 44.1 kHz. General-purpose
resamplers work on internal blocks, so 10 ms of input comes back as nothing,
then nothing, then 17 ms at once - extra delay, and burstiness that has to be
paid for again with a larger jitter buffer.

This one is a polyphase windowed-sinc interpolator. Every call returns all the
output the input so far allows; the only delay is half the filter length
(about 0.7 ms at 48 kHz).
"""

from __future__ import annotations

from math import gcd

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

_TAPS_AT_UNITY = 64  # filter length when not downsampling
_KAISER_BETA = 8.6  # about 86 dB of image rejection with 64 taps


class Resampler:
    """Convert float32 frames of shape (n, channels) from one rate to another."""

    def __init__(self, in_rate: int, out_rate: int, channels: int = 2) -> None:
        g = gcd(in_rate, out_rate)
        self._up = out_rate // g  # output samples per ...
        self._down = in_rate // g  # ... this many input samples
        ratio = in_rate / out_rate

        # Downsampling needs a proportionally longer (lower cut-off) filter.
        taps = int(round(_TAPS_AT_UNITY * max(1.0, ratio) / 2)) * 2
        self._taps = taps
        cutoff = 0.5 * min(1.0, out_rate / in_rate)  # cycles per input sample

        # table[phase, k] weighs input frame i + k for an output that falls
        # phase/up of a sample after input frame i + taps/2 - 1.
        phase = np.arange(self._up, dtype=np.float64)[:, None] / self._up
        k = np.arange(taps, dtype=np.float64)[None, :]
        tau = (taps / 2 - 1) + phase - k
        window_arg = 1.0 - (2.0 * tau / taps) ** 2
        window = np.i0(_KAISER_BETA * np.sqrt(np.clip(window_arg, 0.0, None)))
        window[window_arg < 0] = 0.0
        table = 2 * cutoff * np.sinc(2 * cutoff * tau) * window
        table /= table.sum(axis=1, keepdims=True)  # unity gain at DC, every phase
        self._table = table.astype(np.float32)

        self._history = np.zeros((taps - 1, channels), dtype=np.float32)
        self._position = 0  # next output's place in the buffer, in 1/up samples

    @property
    def delay_frames(self) -> float:
        """Filter delay, in input frames."""
        return self._taps / 2 - 1

    def process(self, frames: np.ndarray) -> np.ndarray:
        buf = np.concatenate([self._history, frames]) if len(frames) else self._history
        usable = len(buf) - self._taps  # highest input index an output may start at
        if usable < 0 or self._position > usable * self._up + self._up - 1:
            count = 0
        else:
            count = (usable * self._up + self._up - 1 - self._position) // self._down + 1

        if count > 0:
            at = self._position + self._down * np.arange(count, dtype=np.int64)
            start, phase = np.divmod(at, self._up)
            windows = sliding_window_view(buf, self._taps, axis=0)[start]  # (n, ch, taps)
            out = np.einsum("nct,nt->nc", windows, self._table[phase], optimize=False)
            self._position += self._down * count
        else:
            out = np.zeros((0, buf.shape[1]), dtype=np.float32)

        # Keep what the next output still needs; re-base the position on it.
        consumed = min(self._position // self._up, len(buf))
        self._history = buf[consumed:]
        self._position -= consumed * self._up
        return out
