from __future__ import annotations

"""AudioSource interface with pure-stdlib WAV replay and lazy MaixPy Recorder adapter.

Importing this module on Mac never imports maix. Only MaixAudioSource.open() imports maix.
"""

from pathlib import Path
import wave
from typing import Iterator


class AudioSource:
    """Audio chunk source yielding (pcm_bytes, frame_count)."""

    sample_rate: int

    def open(self) -> None:
        raise NotImplementedError

    def chunks(self, duration_ms: int = 50) -> Iterator[tuple[bytes, int]]:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class WavReplayAudioSource(AudioSource):
    """Offline WAV replay for Mac PCM tests (supports 16-bit mono WAV of any rate)."""

    def __init__(self, wav_path: str | Path):
        self.wav_path = Path(wav_path)
        self.sample_rate = 0
        self._wf: wave.Wave_read | None = None
        self.frames_total = 0

    def open(self) -> None:
        wf = wave.open(str(self.wav_path), "rb")
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            wf.close()
            raise ValueError("WavReplayAudioSource requires mono 16-bit PCM WAV")
        self.sample_rate = wf.getframerate()
        self.frames_total = wf.getnframes()
        self._wf = wf

    def chunks(self, duration_ms: int = 50) -> Iterator[tuple[bytes, int]]:
        if self._wf is None:
            self.open()
        assert self._wf is not None
        frames_per_chunk = max(1, int(round(self.sample_rate * duration_ms / 1000.0)))
        remaining = self.frames_total
        while remaining > 0:
            want = min(remaining, frames_per_chunk)
            data = self._wf.readframes(want)
            actual_frames = len(data) // 2
            if actual_frames <= 0:
                break
            yield data, actual_frames
            remaining -= actual_frames

    def close(self) -> None:
        if self._wf is not None:
            self._wf.close()
            self._wf = None


class MaixAudioSource(AudioSource):
    """Blocking-chunk MaixPy Recorder wrapper (lazy maix import; verified on device 4.12.6).

    Verified on PineaCAM (MaixPy 4.12.6) via passive capture tests:
    - block=False + get_remaining_frames() returns 0 frames indefinitely on this firmware.
    - Correct working pattern: block=True, do NOT call reset(True) after open, read via record(ms).
    - record(50) returns ~50ms of PCM (~2400 samples at 48kHz; first priming call ~80ms wall);
      caller must compute duration from len(data)//2, never from requested ms or extra sleeps.
    - close() = reset(False) + finish() + release reference (Recorder has no close() method).
    """

    def __init__(self, sample_rate: int = 48000, volume: int = 100):
        self.sample_rate = int(sample_rate)
        self.volume = int(max(0, min(100, volume)))
        self._rec = None

    def open(self) -> None:
        from maix import audio  # type: ignore  # lazy import on board only

        self._rec = audio.Recorder(
            sample_rate=self.sample_rate,
            format=audio.Format.FMT_S16_LE,
            channel=1,
            block=True,
        )
        self._rec.volume(self.volume)

    def read_available_chunk(self, max_ms: int = 50) -> tuple[bytes, int]:
        # In block=True mode record(ms) blocks for ~max_ms and returns PCM frames.
        if self._rec is None:
            raise RuntimeError("MaixAudioSource not opened")
        want_ms = int(max(1, min(1000, max_ms)))
        data = self._rec.record(want_ms)
        if not data:
            return b"", 0
        raw = bytes(data)
        return raw, len(raw) // 2

    def chunks(self, duration_ms: int = 50) -> Iterator[tuple[bytes, int]]:
        raise NotImplementedError("Board runtime uses pull loop read_available_chunk() with sleep_ms pacing")

    def close(self) -> None:
        # MaixPy 4.12.6 Recorder has no close() method (verified on board: methods are
        # reset/finish/record/volume/...). Stopping with reset(False) then finish() releases
        # the capture stream; with path='' finish() does not write any file.
        if self._rec is not None:
            try:
                self._rec.reset(False)
            except Exception:
                pass
            try:
                self._rec.finish()
            except Exception:
                pass
            self._rec = None
            self._rec = None
