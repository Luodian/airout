import numpy as np

from airout.jitter import BYTES_PER_FRAME, JitterBuffer

RATE = 44100
CHUNK = 441  # 10 ms, what the capture thread delivers
PACKET = 352 * BYTES_PER_FRAME  # what the sender asks for


def ramp(n: int, start: int = 0) -> np.ndarray:
    """Frames whose left sample counts up, so order and gaps are easy to check."""
    left = (np.arange(start, start + n) % 30000).astype(np.int16)
    return np.stack([left, -left], axis=1)


def left_samples(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype=">i2").reshape(-1, 2)[:, 0]


def test_silence_until_cushion_is_built():
    buf = JitterBuffer(RATE, target_ms=30)
    assert buf.read(PACKET) is None  # nothing captured yet
    buf.write(ramp(CHUNK))  # 10 ms: below the 30 ms cushion
    assert buf.read(PACKET) is None
    buf.write(ramp(CHUNK, CHUNK))
    buf.write(ramp(CHUNK, 2 * CHUNK))
    data = buf.read(PACKET)
    assert data is not None and len(data) == PACKET


def test_audio_comes_out_in_order_and_big_endian():
    buf = JitterBuffer(RATE, target_ms=10)
    buf.write(ramp(CHUNK))
    got = left_samples(buf.read(PACKET))
    assert list(got[:5]) == [0, 1, 2, 3, 4]
    assert got[-1] == 351


def test_running_dry_means_silence_then_a_fresh_cushion():
    buf = JitterBuffer(RATE, target_ms=20)
    buf.write(ramp(CHUNK * 2))
    assert buf.read(PACKET) is not None
    assert buf.read(PACKET) is not None
    assert buf.read(PACKET) is None  # dry: 178 frames left, a packet needs 352
    assert buf.underruns == 0  # late, or just the end of a sound? The next audio tells.
    buf.write(ramp(CHUNK))  # back above a packet, but below the cushion
    assert buf.underruns == 1
    assert buf.read(PACKET) is None
    buf.write(ramp(CHUNK))
    assert buf.read(PACKET) is not None


def test_audio_captured_before_the_first_read_does_not_add_latency():
    # The sender takes a few hundred ms to connect while capture already runs.
    buf = JitterBuffer(RATE, target_ms=30)
    for i in range(30):  # 300 ms written, nothing read
        buf.write(ramp(CHUNK, i * CHUNK))
    assert buf.fill_ms <= 30.1
    assert buf.overruns == 0  # not an error, just start-up
    first = left_samples(buf.read(PACKET))[0]
    assert first >= 30 * CHUNK - 1323  # only the newest 30 ms survived


def test_overflow_while_playing_drops_the_oldest_audio():
    buf = JitterBuffer(RATE, target_ms=30, max_ms=100)
    for i in range(3):
        buf.write(ramp(CHUNK, i * CHUNK))
    assert buf.read(PACKET) is not None  # playing now
    for i in range(3, 11):  # the reader stalls for 80 ms
        buf.write(ramp(CHUNK, i * CHUNK))
    assert buf.overruns == 1
    assert buf.fill_ms <= 100
    first = left_samples(buf.read(PACKET))[0]
    assert first > CHUNK * 5  # the start of the ramp is gone


def test_drift_is_absorbed_one_frame_at_a_time():
    # Capture clock 300 ppm fast - a poor sound card. Over these 10 minutes the
    # buffer would grow by 180 ms if nothing were done about it.
    buf = JitterBuffer(RATE, target_ms=30)
    noise = np.random.default_rng(0).integers(-2000, 2000, size=(CHUNK, 2)).astype(np.int16)
    owed = 0.0
    for _ in range(60_000):
        buf.write(noise)
        owed += CHUNK / 1.0003
        while owed >= 352:
            buf.read(PACKET)
            owed -= 352
    assert buf.overruns == 0 and buf.underruns == 0
    assert buf.fill_ms < 50
    # 300 ppm of 26.5 million frames is about 7900 frames to lose.
    assert 7000 < buf.slips < 9000
