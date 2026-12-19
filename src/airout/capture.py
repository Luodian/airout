"""Capture what Windows is playing (WASAPI loopback) as 16-bit stereo PCM.

No virtual sound card is needed: WASAPI can hand any application a copy of the
mix that is being rendered to an output device. The copy is taken before the
endpoint volume and mute are applied, so the local output can be muted while
the stream keeps its full level.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional

import numpy as np
import pyaudiowpatch as pyaudio

from airout.resample import Resampler

_LOOPBACK_SUFFIX = " [Loopback]"


@dataclass(frozen=True)
class Source:
    """A local output device whose mix can be captured."""

    index: int
    name: str
    channels: int
    sample_rate: int
    is_default: bool


def _sources(pa: pyaudio.PyAudio) -> List[Source]:
    try:
        default_index = pa.get_default_wasapi_loopback()["index"]
    except (OSError, LookupError):
        default_index = -1
    found = []
    for dev in pa.get_loopback_device_info_generator():
        name = dev["name"]
        if name.endswith(_LOOPBACK_SUFFIX):
            name = name[: -len(_LOOPBACK_SUFFIX)]
        found.append(
            Source(
                index=dev["index"],
                name=name,
                channels=int(dev["maxInputChannels"]),
                sample_rate=int(dev["defaultSampleRate"]),
                is_default=dev["index"] == default_index,
            )
        )
    return found


def list_sources() -> List[Source]:
    """Return every output device that can be captured."""
    pa = pyaudio.PyAudio()
    try:
        return _sources(pa)
    finally:
        pa.terminate()


def _downmix_matrix(channels: int) -> Optional[np.ndarray]:
    """Matrix that folds a WASAPI channel layout down to stereo."""
    if channels == 2:
        return None
    m = np.zeros((channels, 2), dtype=np.float32)
    if channels == 1:
        m[0] = (1.0, 1.0)
        return m
    c = 0.7071
    m[0, 0] = 1.0  # front left
    m[1, 1] = 1.0  # front right
    if channels == 3:
        m[2] = (c, c)  # centre
    elif channels == 4:
        m[2, 0] = c  # back left
        m[3, 1] = c  # back right
    elif channels >= 6:
        m[2] = (c, c)  # centre; index 3 is LFE and is left out
        m[4, 0] = c
        m[5, 1] = c
        if channels >= 8:
            m[6, 0] = c
            m[7, 1] = c
    return m


class LoopbackCapture:
    """Delivers the output mix to ``sink`` as int16 arrays of shape (n, 2).

    ``sink`` is called on PortAudio's capture thread, roughly every 10 ms.
    Nothing is delivered while Windows is playing nothing.
    """

    def __init__(
        self,
        sink: Callable[[np.ndarray], None],
        out_rate: int,
        source: Optional[str] = None,
    ) -> None:
        self._sink = sink
        self._out_rate = out_rate
        self._wanted = source
        self._pa: Optional[pyaudio.PyAudio] = None
        self._stream = None
        self._matrix: Optional[np.ndarray] = None
        self._resampler: Optional[Resampler] = None
        self._channels = 2
        self.source: Optional[Source] = None
        self.peak = 0.0  # max-hold level in 0..1; the reader resets it
        self.overflows = 0
        self.blocks = 0  # packets delivered so far
        self.last: Optional[np.ndarray] = None  # the newest packet, for a scope

    def _choose(self, sources: List[Source]) -> Source:
        if not sources:
            raise RuntimeError("no output device available to capture")
        if self._wanted:
            wanted = self._wanted.lower()
            for src in sources:
                if wanted in src.name.lower():
                    return src
            raise RuntimeError(f"no output device matches {self._wanted!r}")
        for src in sources:
            if src.is_default:
                return src
        return sources[0]

    def start(self) -> Source:
        self._pa = pyaudio.PyAudio()
        try:
            src = self._choose(_sources(self._pa))
            self._channels = src.channels
            self._matrix = _downmix_matrix(src.channels)
            if src.sample_rate != self._out_rate:
                self._resampler = Resampler(src.sample_rate, self._out_rate, 2)
            self._stream = self._pa.open(
                format=pyaudio.paFloat32,
                channels=src.channels,
                rate=src.sample_rate,
                input=True,
                input_device_index=src.index,
                # 0 = take WASAPI's own packets as they come (no extra buffering)
                frames_per_buffer=pyaudio.paFramesPerBufferUnspecified,
                stream_callback=self._on_audio,
            )
        except Exception:
            self.stop()
            raise
        self.source = src
        return src

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        pa, self._pa = self._pa, None
        if pa is not None:
            pa.terminate()

    def _on_audio(self, in_data, frame_count, time_info, status):
        if status & pyaudio.paInputOverflow:
            self.overflows += 1
        x = np.frombuffer(in_data, dtype=np.float32).reshape(-1, self._channels)
        if self._matrix is not None:
            x = x @ self._matrix
        if self._resampler is not None:
            x = self._resampler.process(x)
        if len(x):
            peak = float(np.abs(x).max())
            if peak > self.peak:
                self.peak = peak
            pcm = np.clip(x * 32767.0, -32768.0, 32767.0).astype(np.int16)
            self.last = pcm
            self.blocks += 1
            self._sink(pcm)
        return (None, pyaudio.paContinue)
