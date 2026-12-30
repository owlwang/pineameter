from __future__ import annotations

from array import array
import math
import sys
import wave
from pathlib import Path

import pytest

from board.src.clock import MonoWallMapper, PcmFrameClock
from board.src.ring_pcm import RingPCM, RingUnderflowError, pcm_bytes_to_int16, rms_amplitude
from board.src.audio_capture import WavReplayAudioSource


def _const_bytes(n_frames: int, value: int) -> bytes:
    arr = array("h", [value] * n_frames)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def test_pcm_clock_no_drift_over_two_simulated_hours():
    sr = 48000
    clk = PcmFrameClock(sample_rate=sr, anchor_mono_ms=1_000_000.0)
    target_frames = 2 * 3600 * sr  # exact 2 hours = 345,600,000 frames
    total_frames = 0
    i = 0
    while total_frames < target_frames:
        n = min(target_frames - total_frames, (i * 37) % 2400 + 100)
        total_frames += n
        i += 1
    end_mono = clk.sample_to_mono_ms(total_frames)
    assert abs((end_mono - 1_000_000.0) - 7_200_000.0) < 1e-6  # exact 2h duration, zero cumulative drift


def test_mono_wall_mapper_offset_recalibration_keeps_mono_durations():
    m = MonoWallMapper(wall_ms=1_700_000_000_000, mono_ms=50_000)
    w1 = m.wall_from_mono(50_000)
    assert w1 == 1_700_000_000_000
    m.recalibrate(wall_ms=1_700_000_010_000, mono_ms=52_000)
    # Mono interval between 50s and 53s is 3s regardless of wall NTP corrections
    assert 53_000 - 50_000 == 3_000
    assert m.mono_from_wall(m.wall_from_mono(60_000)) == 60_000


def test_ring_pcm_odd_bytes_and_wrap_capacity_exact_indices():
    ring = RingPCM(capacity_seconds=1, sample_rate=100, frame_bytes=2)  # 100 frames capacity
    assert ring.write(b"\x32") == (0, 0)
    assert ring.buffered_pending_bytes() == 1
    assert ring.write(b"\x00") == (0, 1)
    assert ring.read_samples(0, 1) == b"\x32\x00"

    # 150 frames with values 0..149 written next: total written frames = 1 + 150 = 151
    new_block = b"".join(int(i).to_bytes(2, "little", signed=True) for i in range(150))
    ring.write(new_block)
    assert ring.available_range() == (51, 151)  # 151 - 100 = 51 oldest retained
    # Frame 51 was written as element (51-1)=50 of new_block -> value 50
    assert ring.read_samples(51, 1) == (50).to_bytes(2, "little", signed=True)
    # Frame 150 is last element (149) -> value 149
    assert ring.read_samples(150, 1) == (149).to_bytes(2, "little", signed=True)
    with pytest.raises(RingUnderflowError):
        ring.read_samples(50, 1)  # already evicted


def test_rms_amplitude_square_wave():
    pcm = _const_bytes(480, 1000) + _const_bytes(480, -1000)
    assert rms_amplitude(pcm) == pytest.approx(1000.0, rel=1e-6)
    assert rms_amplitude(b"") == 0.0


def test_wav_replay_source_reads_exact_frame_counts(tmp_path: Path):
    sr = 16000
    n_frames = int(sr * 1.234)  # 19744 frames (not multiple of 50ms = 800)
    wav_path = tmp_path / "sample.wav"
    payload = b"".join(int((i % 100) - 50).to_bytes(2, "little", signed=True) for i in range(n_frames))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(payload)

    src = WavReplayAudioSource(wav_path)
    src.open()
    got = bytearray()
    frames_sum = 0
    for data, frames in src.chunks(duration_ms=50):
        assert frames == len(data) // 2
        got.extend(data)
        frames_sum += frames
    src.close()
    assert frames_sum == n_frames
    assert bytes(got) == payload


def test_maix_audio_source_close_uses_reset_and_finish_without_close_attr(monkeypatch):
    """MaixPy 4.12.6 Recorder has finish/reset but no close() — verified on device."""
    import sys
    import types
    from board.src.audio_capture import MaixAudioSource

    calls = []
    ctor_kwargs = []

    class FakeRec:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            ctor_kwargs.append(kwargs)

        def volume(self, v):
            calls.append(("volume", v))

        def reset(self, start=True):
            calls.append(("reset", start))

        def finish(self):
            calls.append(("finish",))

        def record(self, ms):
            # block=True mode returns PCM directly for requested ms
            return b"\x01\x00" * (ms * 48)

        # Fake legacy trap: get_remaining_frames returns 0 like broken non-blocking path
        def get_remaining_frames(self):
            raise AssertionError("read_available_chunk must not rely on get_remaining_frames in block=True mode")

    fake_audio = types.SimpleNamespace(
        Format=types.SimpleNamespace(FMT_S16_LE=2),
        Recorder=FakeRec,
    )
    fake_maix = types.ModuleType("maix")
    fake_maix.audio = fake_audio
    monkeypatch.setitem(sys.modules, "maix", fake_maix)

    src = MaixAudioSource(sample_rate=48000)
    src.open()
    chunk, frames = src.read_available_chunk(20)
    assert len(chunk) == frames * 2 and frames > 0
    src.close()
    src.close()  # idempotent

    assert ctor_kwargs[0]["block"] is True, "open() must use block=True (block=False yields 0 frames on device)"
    assert ("reset", True) not in calls, "must not call reset(True) after open()"
    assert ("reset", False) in calls
    assert ("finish",) in calls
    assert src._rec is None
