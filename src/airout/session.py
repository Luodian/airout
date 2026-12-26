"""One streaming session: system audio in, AirPlay out."""

from __future__ import annotations

import asyncio
from typing import Optional

import numpy as np
import pyatv
from pyatv import exceptions
from pyatv.const import Protocol
from pyatv.interface import MediaMetadata
from pyatv.protocols.raop.audio_source import AudioSource

from airout import hooks
from airout.capture import LoopbackCapture
from airout.jitter import BYTES_PER_FRAME, JitterBuffer, SharedBuffer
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

    def __init__(self, buffer_ms: float, source: Optional[str], grow_to_ms: float = 0.0) -> None:
        self._buffer_ms = buffer_ms
        self._grow_to_ms = grow_to_ms
        self._source = source
        self.buffer: Optional[JitterBuffer] = None
        self.capture: Optional[LoopbackCapture] = None

    def open(self, sample_rate: int, channels: int, sample_size: int) -> AudioSource:
        if channels != 2 or sample_size != 2:
            raise exceptions.NotSupportedError(
                f"receiver wants {channels} channels / {sample_size * 8} bit; "
                "only 16-bit stereo is supported"
            )
        self.buffer = JitterBuffer(sample_rate, self._buffer_ms, grow_to_ms=self._grow_to_ms)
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
        grow_to_ms: float = 0.0,  # let dropouts widen the local buffer up to this
    ) -> None:
        self.receiver = receiver
        self.conf = conf if conf is not None else receiver.conf  # which speaker of a pair
        self.latency_ms = latency_ms
        self.audio = SystemAudio(buffer_ms, source, grow_to_ms)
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


# --- a stereo pair, driven as two speakers ----------------------------------
#
# Only Apple's own senders can address a HomePod stereo pair as one speaker:
# any other sender that connects to it gets sound from one of the two. What
# does work is to treat the pair as two separate speakers, send the left
# channel to one and the right channel to the other, and keep the two streams
# on one timeline so that they play the same instant at the same moment.


class _ChannelSource(AudioSource):
    """One channel of the shared capture, as the stereo stream a speaker expects."""

    def __init__(self, owner: "PairAudio", channel: int, sample_rate: int) -> None:
        self._owner = owner
        self._channel = channel
        self._sample_rate = sample_rate
        self._context = None
        self._silence = b""
        self._closed = False

    def bind(self, context) -> None:
        """Called (see hooks) when the stream starts: its position is the timeline."""
        self._context = context

    async def readframes(self, nframes: int) -> bytes:
        if self._closed:
            return AudioSource.NO_FRAMES
        buffer, context = self._owner.buffer, self._context
        data = None
        if buffer is not None and context is not None:
            data = buffer.read(self, context.head_ts, nframes)
        if data is None:
            if len(self._silence) != nframes * BYTES_PER_FRAME:
                self._silence = bytes(nframes * BYTES_PER_FRAME)
            return self._silence
        # A HomePod mixes the two channels it is sent into one, so the channel
        # that is meant for it goes out on both.
        one = np.frombuffer(data, dtype=">i2").reshape(-1, 2)[:, self._channel]
        return np.repeat(one, 2).tobytes()

    async def close(self) -> None:
        self._closed = True
        self._owner.release(self)

    async def get_metadata(self) -> MediaMetadata:
        side = "left" if self._channel == 0 else "right"
        return MediaMetadata(title="System audio", artist=f"airout ({side})")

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


class _ChannelInput(hooks.LiveInput):
    def __init__(self, owner: "PairAudio", channel: int) -> None:
        self._owner = owner
        self._channel = channel

    def open(self, sample_rate: int, channels: int, sample_size: int) -> AudioSource:
        return self._owner.open(self._channel, sample_rate, channels, sample_size)


class PairAudio:
    """One loopback capture and one shared buffer for the two speakers of a pair."""

    def __init__(self, buffer_ms: float, source: Optional[str], grow_to_ms: float = 0.0) -> None:
        self._buffer_ms = buffer_ms
        self._grow_to_ms = grow_to_ms
        self._source = source
        self._open: list = []
        self.buffer: Optional[SharedBuffer] = None
        self.capture: Optional[LoopbackCapture] = None
        self.inputs = [_ChannelInput(self, 0), _ChannelInput(self, 1)]

    def open(self, channel: int, sample_rate: int, channels: int, sample_size: int) -> AudioSource:
        if channels != 2 or sample_size != 2:
            raise exceptions.NotSupportedError(
                f"receiver wants {channels} channels / {sample_size * 8} bit; "
                "only 16-bit stereo is supported"
            )
        if self.buffer is None:
            self.buffer = SharedBuffer(
                sample_rate, self._buffer_ms, readers=2, grow_to_ms=self._grow_to_ms
            )
        source = _ChannelSource(self, channel, sample_rate)
        self._open.append(source)
        if len(self._open) == 2 and self.capture is None:
            # Capture only once both speakers are ready: neither starts ahead.
            self.capture = LoopbackCapture(self.buffer.write, sample_rate, self._source)
            self.capture.start()
        return source

    def release(self, source: _ChannelSource) -> None:
        if source in self._open:
            self._open.remove(source)
        if self.buffer is not None:
            self.buffer.forget(source)
        self.close()  # one speaker alone is not what was asked for: the session ends

    def close(self) -> None:
        capture, self.capture = self.capture, None
        if capture is not None:
            capture.stop()


class PairSession:
    """Like :class:`Session`, for a stereo pair: left channel to one speaker, right to the other."""

    def __init__(
        self,
        receiver: Receiver,
        *,
        left,
        right,
        latency_ms: int,
        buffer_ms: float,
        volume: Optional[float],
        source: Optional[str] = None,
        grow_to_ms: float = 0.0,
    ) -> None:
        self.receiver = receiver
        self.confs = [left, right]
        self.conf = left
        self.note = f"stereo: left = {left.name} ({left.address}), right = {right.name} ({right.address})"
        self.latency_ms = latency_ms
        self.audio = PairAudio(buffer_ms, source, grow_to_ms)
        self.error: Optional[BaseException] = None
        self._initial_volume = volume
        self._atvs: list = []

    @property
    def streaming(self) -> bool:
        return self.audio.capture is not None

    @staticmethod
    def _volume_control(atv):
        try:
            return atv.audio.get(Protocol.RAOP) or atv.audio
        except Exception:
            return atv.audio

    async def set_volume(self, level: float) -> bool:
        """Set both speakers to the same volume (0-100)."""
        if not self._atvs:
            return False
        level = max(0.0, min(100.0, float(level)))
        results = await asyncio.gather(
            *(
                asyncio.wait_for(self._volume_control(atv).set_volume(level), VOLUME_TIMEOUT)
                for atv in self._atvs
            ),
            return_exceptions=True,
        )
        return not any(isinstance(result, BaseException) for result in results)

    async def run(self) -> None:
        """Stream to both until cancelled. Raises if either connection fails or drops."""
        hooks.install()
        hooks.set_latency_frames(int(AIRPLAY_RATE * self.latency_ms / 1000))
        loop = asyncio.get_running_loop()
        tasks: list = []
        try:
            connected = await asyncio.gather(
                *(pyatv.connect(conf, loop, protocol=Protocol.RAOP) for conf in self.confs),
                return_exceptions=True,
            )
            self._atvs = [atv for atv in connected if not isinstance(atv, BaseException)]
            for result in connected:
                if isinstance(result, BaseException):
                    raise result
            if self._initial_volume is not None:
                await self.set_volume(self._initial_volume)
            tasks = [
                asyncio.ensure_future(atv.stream.stream_file(feed))
                for atv, feed in zip(self._atvs, self.audio.inputs)
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()  # raises what ended it
            raise exceptions.ProtocolError("one speaker of the pair stopped playing")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.audio.close()
            atvs, self._atvs = self._atvs, []
            pending = [p for atv in atvs for p in (atv.close() or ())]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
