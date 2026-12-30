from __future__ import annotations

"""Monotonic/wall-clock mapping and exact sample-count PCM clock (pure stdlib)."""


class MonoWallMapper:
    """Maps monotonic milliseconds to wall-clock epoch milliseconds.

    Durations must always be measured on monotonic values; this mapper only labels events
    with wall-clock timestamps for external reports and database joins.
    """

    def __init__(self, wall_ms: float, mono_ms: float):
        self.offset_ms = float(wall_ms) - float(mono_ms)

    def wall_from_mono(self, mono_ms: float) -> int:
        return int(round(float(mono_ms) + self.offset_ms))

    def mono_from_wall(self, wall_ms: float) -> float:
        return float(wall_ms) - self.offset_ms

    def recalibrate(self, wall_ms: float, mono_ms: float) -> None:
        """Update offset after NTP adjustments; prior mono timestamps are unaffected."""
        self.offset_ms = float(wall_ms) - float(mono_ms)


class PcmFrameClock:
    """Exact clock derived from cumulative PCM frame count (never from sleep durations).

    Anchor represents the monotonic capture instant of sample index 0's start time.
    Computing from cumulative frames prevents drift even when Recorder.read returns
    variable chunk lengths.
    """

    def __init__(self, sample_rate: int, anchor_mono_ms: float, start_sample_index: int = 0):
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        self.sample_rate = int(sample_rate)
        self.anchor_mono_ms = float(anchor_mono_ms)
        self.base_sample_index = int(start_sample_index)

    def sample_to_mono_ms(self, sample_index: int | float) -> float:
        delta_frames = float(sample_index) - self.base_sample_index
        return self.anchor_mono_ms + delta_frames * 1000.0 / self.sample_rate

    def mono_to_sample_floor(self, mono_ms: float) -> int:
        delta_ms = float(mono_ms) - self.anchor_mono_ms
        return self.base_sample_index + int(delta_ms * self.sample_rate // 1000.0)

    def frame_indices_for_bytes(self, byte_offset_frames: int, num_frames: int) -> tuple[int, int]:
        """Return absolute [start, end) frame indices for a chunk starting at byte_offset_frames."""
        if num_frames < 0:
            raise ValueError("num_frames must be non-negative")
        start = self.base_sample_index + int(byte_offset_frames)
        return start, start + int(num_frames)
