from __future__ import annotations

"""Bounded raw PCM ring buffer with exact sample indexing (pure stdlib)."""

from array import array
from collections import deque
import math
import sys


class RingUnderflowError(Exception):
    """Raised when requested sample range is outside retained ring range."""

    def __init__(self, requested_start: int, requested_end: int, oldest: int, newest: int):
        super().__init__(
            f"requested frames [{requested_start}, {requested_end}) outside retained [{oldest}, {newest})"
        )
        self.requested_start = requested_start
        self.requested_end = requested_end
        self.oldest = oldest
        self.newest = newest


def pcm_bytes_to_int16(pcm_bytes: bytes) -> array:
    if len(pcm_bytes) % 2 != 0:
        raise ValueError("PCM byte length must be even for S16LE")
    arr = array("h")
    arr.frombytes(pcm_bytes)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def int16_to_pcm_bytes(samples: array) -> bytes:
    arr = array("h", samples)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def rms_amplitude(pcm_bytes: bytes) -> float:
    """RMS amplitude for S16LE mono bytes in units of int16 scale (0..32768)."""
    if not pcm_bytes:
        return 0.0
    samples = pcm_bytes_to_int16(pcm_bytes)
    if not samples:
        return 0.0
    acc = 0.0
    for s in samples:
        acc += float(s) * float(s)
    return math.sqrt(acc / len(samples))


class RingPCM:
    """Block-based byte ring retaining up to capacity_seconds of S16LE mono PCM.

    Handles odd-sized byte writes safely by holding trailing partial sample bytes in
    _pending so sample alignment is never corrupted.
    """

    def __init__(self, capacity_seconds: float, sample_rate: int = 48000, frame_bytes: int = 2):
        if capacity_seconds <= 0 or sample_rate <= 0 or frame_bytes <= 0:
            raise ValueError("capacity_seconds, sample_rate and frame_bytes must be positive")
        self.sample_rate = int(sample_rate)
        self.frame_bytes = int(frame_bytes)
        self.capacity_frames = int(capacity_seconds * sample_rate)
        if self.capacity_frames < 1:
            raise ValueError("capacity too small for one frame")
        self._blocks: deque[bytes] = deque()
        self._block_frames: deque[int] = deque()
        self._pending = bytearray()
        self._oldest_frame = 0  # oldest retained frame index (exclusive lower bound start)
        self._newest_frame = 0  # next frame index to be written (exclusive upper bound)

    @property
    def retained_seconds(self) -> float:
        return (self._newest_frame - self._oldest_frame) / float(self.sample_rate)

    def available_range(self) -> tuple[int, int]:
        return self._oldest_frame, self._newest_frame

    def buffered_pending_bytes(self) -> int:
        return len(self._pending)

    def write(self, pcm_bytes: bytes) -> tuple[int, int]:
        """Write bytes and return [first_new_frame, next_new_frame) written this call."""
        if not isinstance(pcm_bytes, (bytes, bytearray, memoryview)):
            raise TypeError("pcm_bytes must be bytes-like")
        combined = bytes(self._pending) + bytes(pcm_bytes)
        complete_len = len(combined) - (len(combined) % self.frame_bytes)
        self._pending = bytearray(combined[complete_len:])
        if complete_len == 0:
            return self._newest_frame, self._newest_frame

        body = combined[:complete_len]
        frames = complete_len // self.frame_bytes
        start_idx = self._newest_frame
        self._blocks.append(bytes(body))
        self._block_frames.append(frames)
        self._newest_frame += frames

        # Evict oldest frames above capacity
        while self._newest_frame - self._oldest_frame > self.capacity_frames:
            excess = self._newest_frame - self._oldest_frame - self.capacity_frames
            head_frames = self._block_frames[0]
            if excess >= head_frames:
                self._blocks.popleft()
                self._block_frames.popleft()
                self._oldest_frame += head_frames
            else:
                cut_bytes = excess * self.frame_bytes
                head = self._blocks[0]
                self._blocks[0] = head[cut_bytes:]
                self._block_frames[0] = head_frames - excess
                self._oldest_frame += excess

        end_idx = start_idx + frames
        return start_idx, end_idx

    def flush_pending_into_silence(self) -> tuple[int, int]:
        """Optionally pad trailing partial sample bytes with zero high/low byte to align a frame."""
        if not self._pending:
            return self._newest_frame, self._newest_frame
        pad = self.frame_bytes - len(self._pending)
        return self.write(bytes(self._pending) + b"\x00" * pad)

    def read_samples(self, start_frame: int, count: int) -> bytes:
        if count < 0:
            raise ValueError("count must be non-negative")
        end_frame = start_frame + count
        if start_frame < self._oldest_frame or end_frame > self._newest_frame:
            raise RingUnderflowError(start_frame, end_frame, self._oldest_frame, self._newest_frame)
        if count == 0:
            return b""

        skip_frames = start_frame - self._oldest_frame
        need_bytes = count * self.frame_bytes
        chunks: list[bytes] = []
        idx = 0
        remaining_skip = skip_frames
        while remaining_skip > 0 and idx < len(self._blocks):
            bf = self._block_frames[idx]
            if remaining_skip >= bf:
                remaining_skip -= bf
                idx += 1
            else:
                break
        offset_in_block = remaining_skip * self.frame_bytes
        collected = 0
        while collected < need_bytes and idx < len(self._blocks):
            block = self._blocks[idx]
            piece = block[offset_in_block:offset_in_block + (need_bytes - collected)]
            chunks.append(piece)
            collected += len(piece)
            idx += 1
            offset_in_block = 0
        return b"".join(chunks)

    def last_n_ms_samples(self, duration_ms: float) -> tuple[int, bytes]:
        """Return (start_frame, bytes) for up to duration_ms at the tail of retained audio."""
        if duration_ms <= 0:
            raise ValueError("duration_ms must be positive")
        frames = min(self._newest_frame - self._oldest_frame, int(round(duration_ms * self.sample_rate / 1000.0)))
        start = self._newest_frame - frames
        return start, self.read_samples(start, frames)

    def rms_last_ms(self, duration_ms: float) -> float:
        _, data = self.last_n_ms_samples(duration_ms)
        return rms_amplitude(data)
