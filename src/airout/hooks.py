"""The few places where airout reaches into pyatv internals.

pyatv's public API streams files. A live, low-latency source needs a few small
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
5. The stream's clock starts with its first packet. pyatv starts it several
   requests earlier, so the audio is always that much "late" by its own
   timeline: 15 ms on a good link, 250 ms on a poor one. That time comes out
   of the receiver's buffer, and it differs from speaker to speaker, which
   two speakers playing the same thing cannot have. The first sync packet is
   held back until then for the same reason. A source that has a ``bind``
   method is handed the stream's context at that moment, so it can tell which
   position on the common timeline each packet belongs to.
"""

from __future__ import annotations

import time
from typing import Optional

from pyatv.protocols import raop as _raop
from pyatv.protocols.raop import stream_client as _stream_client
from pyatv.protocols.raop import timing as _timing
from pyatv.protocols.raop.audio_source import AudioSource
from pyatv.protocols.raop.protocols import StreamContext

_installed = False
_latency_frames: Optional[int] = None


class _Stats:
    resent_packets = 0
    resent_by: dict = {}  # the same, per speaker address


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
        stats.resent_by[addr[0]] = stats.resent_by.get(addr[0], 0) + request.lost_packets
        return original_retransmit(self, request, addr)

    _stream_client.ControlClient._retransmit_lost_packets = retransmit

    start_sync = _stream_client.ControlClient.start

    def hold_sync(self, addr):
        self._airout_sync_to = addr  # started by stream_data below

    _stream_client.ControlClient.start = hold_sync

    original_stream_data = _stream_client.StreamClient._stream_data

    async def stream_data(self, source, transport):
        context = self.context
        shift = _timing.ntp2ts(_timing.ntp_now(), context.sample_rate) - context.head_ts
        context.start_ts += shift  # both, so that the RTP time already announced stays valid
        context.head_ts += shift
        addr = getattr(self.control_client, "_airout_sync_to", None)
        if addr is not None:
            self.control_client._airout_sync_to = None
            start_sync(self.control_client, addr)
        bind = getattr(source, "bind", None)
        if bind is not None:
            bind(context)
        return await original_stream_data(self, source, transport)

    _stream_client.StreamClient._stream_data = stream_data
