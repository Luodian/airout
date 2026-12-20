"""One streaming session: system audio in, AirPlay out."""

from __future__ import annotations

import asyncio
from typing import Optional

import pyatv
from pyatv import exceptions
from pyatv.const import Protocol
from pyatv.interface import MediaMetadata
from pyatv.protocols.raop.audio_source import AudioSource

from airout import hooks
from airout.capture import LoopbackCapture
from airout.jitter import BYTES_PER_FRAME, JitterBuffer
from airout.receivers import Receiver

AIRPLAY_RATE = 44100
VOLUME_TIMEOUT = 3.0  # seconds a volume change may take before it is given up


class _LiveSource(AudioSource):
    """What pyatv pulls packets from. Never blocks; no data means silence."""

    def __init__(self, owner: "SystemAudio", sample_rate: int) -> None:
        self._owner = owner
        self._sample_rate = sample_rate
        self._silence = b""
        self._closed = False

    async def readframes(self, nframes: int) -> bytes:
        if self._closed:
            return AudioSource.NO_FRAMES
        nbytes = nframes * BYTES_PER_FRAME
        data = self._owner.buffer.read(nbytes)
        if data is not None:
            return data
        if len(self._silence) != nbytes:
            self._silence = bytes(nbytes)
        return self._silence

    async def close(self) -> None:
        self._closed = True
        self._owner.close()

    async def get_metadata(self) -> MediaMetadata:
        return MediaMetadata(title="System audio", artist="airout")

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return 2

    @property
    def sample_size(self) -> int:
        return 2

    @property
    def duration(self) -> int:
        return 0  # live


class SystemAudio(hooks.LiveInput):
    """Loopback capture feeding a jitter buffer, opened by pyatv on demand."""

    def __init__(self, buffer_ms: float, source: Optional[str]) -> None:
        self._buffer_ms = buffer_ms
        self._source = source
        self.buffer: Optional[JitterBuffer] = None
        self.capture: Optional[LoopbackCapture] = None

    def open(self, sample_rate: int, channels: int, sample_size: int) -> AudioSource:
        if channels != 2 or sample_size != 2:
            raise exceptions.NotSupportedError(
                f"receiver wants {channels} channels / {sample_size * 8} bit; "
                "only 16-bit stereo is supported"
            )
        self.buffer = JitterBuffer(sample_rate, self._buffer_ms)
        self.capture = LoopbackCapture(self.buffer.write, sample_rate, self._source)
        self.capture.start()
        return _LiveSource(self, sample_rate)

    def close(self) -> None:
        capture, self.capture = self.capture, None
        if capture is not None:
            capture.stop()


class Session:
    def __init__(
        self,
        receiver: Receiver,
        *,
        latency_ms: int,
        buffer_ms: float,
        volume: Optional[float],
        source: Optional[str] = None,
        conf=None,
    ) -> None:
        self.receiver = receiver
        self.conf = conf if conf is not None else receiver.conf  # which speaker of a pair
        self.latency_ms = latency_ms
        self.audio = SystemAudio(buffer_ms, source)
        self.error: Optional[BaseException] = None
        self._initial_volume = volume
        self._atv = None

    @property
    def streaming(self) -> bool:
        return self.audio.capture is not None

    def _volume_control(self):
        """The volume control of the audio connection itself.

        pyatv prefers the speaker's remote-control channel for volume. That
        one waits up to five seconds for the speaker to report a change, and a
        speaker that is already at the level asked for reports nothing: the
        call then fails, and used to take the whole connection with it. The
        audio connection answers every volume request directly.
        """
        audio = self._atv.audio
        try:
            return audio.get(Protocol.RAOP) or audio
        except Exception:
            return audio

    async def set_volume(self, level: float) -> bool:
        """Set the speaker volume (0-100). Returns False if it did not go through."""
        if self._atv is None:
            return False
        level = max(0.0, min(100.0, float(level)))
        try:
            await asyncio.wait_for(self._volume_control().set_volume(level), VOLUME_TIMEOUT)
        except Exception:
            return False  # a volume change that fails is not worth ending the stream
        return True

    async def run(self) -> None:
        """Stream until cancelled. Raises if the connection fails or drops."""
        hooks.install()
        hooks.set_latency_frames(int(AIRPLAY_RATE * self.latency_ms / 1000))
        loop = asyncio.get_running_loop()
        # Only the audio protocol is needed; skipping the remote-control
        # channels makes connecting faster and leaves less to go wrong.
        self._atv = await pyatv.connect(self.conf, loop, protocol=Protocol.RAOP)
        try:
            if self._initial_volume is not None:
                # Before the stream starts this only notes the level; it is
                # sent with the stream's first request, ahead of any sound.
                await self.set_volume(self._initial_volume)
            await self._atv.stream.stream_file(self.audio)
        finally:
            self.audio.close()
            pending = self._atv.close()
            self._atv = None
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
