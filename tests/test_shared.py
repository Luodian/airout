"""The buffer that keeps the two speakers of a stereo pair on one timeline."""

import numpy as np

from airout.jitter import SharedBuffer

RATE = 44100


def ramp(start: int, n: int) -> np.ndarray:
    """n stereo frames whose left sample is their own number (mod 2**15)."""
    left = (np.arange(start, start + n) % 32768).astype(np.int16)
    return np.column_stack((left, -left))


def left_of(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype=">i2").reshape(-1, 2)[:, 0]


def filled(target_ms=30.0, frames=4410):
    buf = SharedBuffer(RATE, target_ms, readers=2)
    buf.write(ramp(0, frames))
    return buf


def test_nothing_until_both_senders_have_asked():
    buf = filled()
    assert buf.read("a", 1_000_000, 352) is None
    assert buf.read("b", 1_000_100, 352) is not None


def test_same_position_gives_the_same_frames_whoever_asks_and_whenever():
    buf = filled()
    buf.read("a", 5_000_000, 352)
    first = buf.read("b", 5_000_000, 352)
    assert first is not None
    buf.write(ramp(4410, 441))
    again = buf.read("a", 5_000_000, 352)
    assert again == first
    # and the next packet follows on without a gap
    following = buf.read("b", 5_000_352, 352)
    assert left_of(following)[0] == (int(left_of(first)[-1]) + 1) % 32768


def test_a_sender_that_is_behind_reads_older_audio_not_the_same_audio_late():
    buf = filled()
    buf.read("a", 7_000_000, 352)
    assert buf.read("b", 7_000_000, 352) is not None  # playing from here
    buf.write(ramp(4410, 882))
    ahead = buf.read("b", 7_000_652, 352)  # b is the one furthest ahead
    behind = buf.read("a", 7_000_452, 352)
    assert ahead is not None and behind is not None
    assert int(left_of(ahead)[0]) - int(left_of(behind)[0]) == 200


def test_at_the_start_the_sender_behind_stays_silent_rather_than_out_of_step():
    buf = filled()
    buf.read("a", 7_000_100, 352)
    assert buf.read("b", 7_000_300, 352) is not None  # b leads: it gets the cushion
    assert buf.read("a", 7_000_100, 352) is None  # that audio was dropped before the start
    buf.write(ramp(4410, 882))
    ahead, behind = buf.read("b", 7_000_652, 352), buf.read("a", 7_000_452, 352)
    assert int(left_of(ahead)[0]) - int(left_of(behind)[0]) == 200


def test_cushion_is_kept_between_newest_audio_and_the_sender_furthest_ahead():
    buf = filled(target_ms=30.0)
    buf.read("a", 9_000_000, 352)
    data = buf.read("b", 9_000_000, 352)
    target = int(RATE * 0.030)
    assert int(left_of(data)[0]) == 4410 - target
    assert abs(buf.fill_ms - (30.0 - 352 * 1000 / RATE)) < 0.1


def test_running_dry_means_silence_and_then_a_fresh_start_not_a_repeat():
    buf = filled()
    buf.read("a", 100_000, 352)
    position = 100_000
    while buf.read("b", position, 352) is not None:
        buf.read("a", position, 352)
        position += 352
    assert buf.underruns == 0  # late, or just the end of a sound? The next audio tells.
    buf.write(ramp(4410, 100))
    assert buf.underruns == 1
    # Not enough new audio yet: still silence, and nothing old is played again.
    buf.write(ramp(4410, 441))
    assert buf.read("a", position, 352) is None
    buf.write(ramp(4851, 2000))
    data = buf.read("b", position + 352, 352)
    assert data is not None
    assert int(left_of(data)[0]) >= 4410


def test_drift_is_slipped_out_one_frame_at_a_time():
    buf = filled(target_ms=30.0)
    buf.read("a", 0, 352)
    position, written = 0, 4410
    # the sound card runs 0.5 % fast: more arrives than is sent
    for _ in range(3000):
        buf.write(ramp(written, 443))
        written += 443
        for _ in range(441 // 352 + 1):
            if buf.fill_ms > 20:
                buf.read("a", position, 352)
                buf.read("b", position, 352)
                position += 352
    assert buf.slips > 0 and buf.overruns == 0
