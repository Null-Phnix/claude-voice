"""Output devices that refuse a voice's sample rate get resampled audio."""

import threading
from types import SimpleNamespace

import numpy as np
import pytest

import claude_voice as cv


class FakePortAudioError(Exception):
    pass


class PickyStream:
    """A raw ALSA device: only its own rates open, like an HDMI output."""

    accepted = (44100, 48000)
    error_code = cv.PA_INVALID_SAMPLE_RATE
    opened = []

    def __init__(self, samplerate, channels, dtype, callback):
        if samplerate not in self.accepted:
            raise FakePortAudioError("Invalid sample rate", self.error_code)
        self.samplerate = samplerate
        self.closed = threading.Event()
        PickyStream.opened.append(self)

    def start(self):
        pass

    def stop(self):
        pass

    abort = stop

    def close(self):
        self.closed.set()


@pytest.fixture
def device(monkeypatch):
    PickyStream.opened = []
    PickyStream.error_code = cv.PA_INVALID_SAMPLE_RATE
    monkeypatch.setattr(cv, "sd", SimpleNamespace(
        OutputStream=PickyStream, PortAudioError=FakePortAudioError,
        query_devices=lambda kind=None: {"default_samplerate": 44100.0}))
    players = []
    yield players
    for p in players:
        p.stop()


def test_refused_rate_plays_at_the_device_rate(device):
    player = cv.Player()
    device.append(player)
    player.append(np.ones(22050, dtype=np.float32), 22050)
    assert [s.samplerate for s in PickyStream.opened] == [44100]
    assert len(player._buf) == 44100
    assert player.duration == pytest.approx(1.0)


def test_later_chunks_follow_the_device_rate(device):
    player = cv.Player()
    device.append(player)
    player.append(np.ones(22050, dtype=np.float32), 22050)
    player.append(np.ones(11025, dtype=np.float32))
    assert len(player._buf) == 44100 + 22050
    assert player.duration == pytest.approx(1.5)


def test_accepted_rate_is_not_resampled(device):
    player = cv.Player()
    device.append(player)
    player.append(np.ones(48000, dtype=np.float32), 48000)
    assert [s.samplerate for s in PickyStream.opened] == [48000]
    assert len(player._buf) == 48000


def test_other_device_errors_still_raise(device):
    PickyStream.error_code = -9999  # paUnanticipatedHostError
    player = cv.Player()
    device.append(player)
    with pytest.raises(FakePortAudioError):
        player.append(np.ones(22050, dtype=np.float32), 22050)


def test_resample_keeps_duration_and_level():
    out = cv._resample(np.full(22050, 0.5, dtype=np.float32), 22050, 44100)
    assert len(out) == 44100
    assert out.dtype == np.float32
    assert np.allclose(out, 0.5)
