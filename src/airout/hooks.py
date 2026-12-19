"""The few places where airout reaches into pyatv internals.

pyatv's public API streams files. A live, low-latency source needs three small
changes, all applied here and nowhere else. They are written against pyatv
0.18 - that is why pyproject.toml pins the minor version.

1. ``open_source`` learns to accept a :class:`LiveInput` and hand back its
   audio source untouched (pyatv would otherwise try to decode it as a file).
2. ``StreamContext.reset`` applies our receiver latency. pyatv hard-codes 1.5 s
   of receiver-side buffering, which is right for music files and far too much
   for a live feed.
3. The sender's pacing clock becomes ``perf_counter``. On Python < 3.13 for
   Windows, ``time.monotonic`` only ticks every 15.6 ms, which makes pyatv send
   packets in bursts.
4. Packets the receiver asks to have resent are counted. A rising count is the
   sign that the network cannot keep up with the chosen latency.
"""

from __future__ import annotations

import time
from typing import Optional

from pyatv.protocols import raop as _raop
from pyatv.protocols.raop import stream_client as _stream_client
from pyatv.protocols.raop.audio_source import AudioSource
from pyatv.protocols.raop.protocols import StreamContext

_installed = False
_latency_frames: Optional[int] = None


class _Stats:
    resent_packets = 0


stats = _Stats()


class LiveInput:
    """Something ``stream_file`` can be given instead of a file."""

    def open(self, sample_rate: int, channels: int, sample_size: int) -> AudioSource:
        raise NotImplementedError


def set_latency_frames(frames: Optional[int]) -> None:
    """Receiver latency for streams started from now on (None = pyatv default)."""
    global _latency_frames
    _latency_frames = frames


def install() -> None:
    global _installed
    if _installed:
        return
    _installed = True

    original_open = _raop.open_source

    async def open_source(source, sample_rate, channels, sample_size):
        if isinstance(source, LiveInput):
            return source.open(sample_rate, channels, sample_size)
        return await original_open(source, sample_rate, channels, sample_size)

    _raop.open_source = open_source

    original_reset = StreamContext.reset

    def reset(self) -> None:
        original_reset(self)
        if _latency_frames is not None:
            self.latency = _latency_frames

    StreamContext.reset = reset

    _stream_client.monotonic = time.perf_counter
    _stream_client.monotonic_ns = time.perf_counter_ns

    original_retransmit = _stream_client.ControlClient._retransmit_lost_packets

    def retransmit(self, request, addr):
        stats.resent_packets += request.lost_packets
        return original_retransmit(self, request, addr)

    _stream_client.ControlClient._retransmit_lost_packets = retransmit
