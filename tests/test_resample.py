import numpy as np
import pytest

from airout.resample import Resampler


def tone(freq: float, rate: int, seconds: float, amplitude: float = 0.5) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    mono = (amplitude * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    return np.stack([mono, mono], axis=1)


def in_chunks(resampler: Resampler, frames: np.ndarray, size: int) -> np.ndarray:
    parts = [resampler.process(frames[i : i + size]) for i in range(0, len(frames), size)]
    return np.concatenate(parts)


def spectrum_db(signal: np.ndarray) -> np.ndarray:
    windowed = signal * np.hanning(len(signal))
    mag = np.abs(np.fft.rfft(windowed))
    return 20 * np.log10(mag / mag.max() + 1e-12)


@pytest.mark.parametrize("freq", [100.0, 1000.0, 10000.0, 18000.0])
def test_a_tone_stays_the_same_tone(freq):
    out = in_chunks(Resampler(48000, 44100), tone(freq, 48000, 1.0), 480)[4410:, 0]
    # same level (within 0.1 dB)...
    assert 20 * np.log10(np.abs(out).max() / 0.5) == pytest.approx(0.0, abs=0.1)
    # ...same pitch, and nothing else louder than -80 dB
    db = spectrum_db(out[:32768])
    peak = int(np.argmax(db))
    assert peak * 44100 / 32768 == pytest.approx(freq, abs=3.0)
    # (skip the skirt of the analysis window around the tone itself)
    others = np.concatenate([db[: max(0, peak - 200)], db[peak + 200 :]])
    assert others.max() < -80


def test_output_keeps_pace_with_input():
    # Every 10 ms in must give 10 ms out, straight away: no hoarding.
    resampler = Resampler(48000, 44100)
    block = tone(440.0, 48000, 0.01)
    sizes = [len(resampler.process(block)) for _ in range(200)]
    assert set(sizes[1:]) <= {440, 441, 442}
    assert sum(sizes) == pytest.approx(200 * 441, abs=64)


def test_chunk_size_does_not_change_the_result():
    source = tone(3000.0, 48000, 0.5)
    whole = Resampler(48000, 44100).process(source)
    pieces = in_chunks(Resampler(48000, 44100), source, 97)
    assert len(whole) == len(pieces)
    assert np.allclose(whole, pieces, atol=1e-6)


@pytest.mark.parametrize("in_rate", [96000, 192000, 32000, 44100, 88200])
def test_other_device_rates(in_rate):
    out = in_chunks(Resampler(in_rate, 44100), tone(1000.0, in_rate, 0.5), in_rate // 100)
    assert len(out) == pytest.approx(22050, abs=200)
    db = spectrum_db(out[2000:18384, 0])
    assert int(np.argmax(db)) * 44100 / 16384 == pytest.approx(1000.0, abs=6.0)


def test_empty_input_is_fine():
    resampler = Resampler(48000, 44100)
    assert resampler.process(np.zeros((0, 2), dtype=np.float32)).shape == (0, 2)
