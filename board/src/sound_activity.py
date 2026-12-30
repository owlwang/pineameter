from __future__ import annotations

"""Lightweight local DSP VAD / acoustic-activity gating (pure stdlib, no maix, no speaker).

Classification targets "is TV/program sound playing vs ambient steady noise vs silence":
- silent:       window RMS below silence threshold
- steady_noise: above threshold but low amplitude modulation & low ZCR (fan/fridge/AC hum)
- speech_like:  active modulation + speech-like ZCR band (voice activity)
- active_sound: other broadband/program sound (music, TV audio with sound effects)

Honest scope: DSP heuristic VAD/AED features, not a deep audio classifier and not channel identification.
"""

from array import array
from collections import deque
import math
import sys
from typing import Any


class SoundActivityMonitor:
    def __init__(
        self,
        sample_rate: int = 48000,
        silence_rms: float = 350.0,
        window_s: float = 1.0,
    ):
        self.sample_rate = int(sample_rate or 48000)
        self.silence_rms = float(silence_rms)
        self.window_s = float(window_s)
        self._chunks: deque[dict[str, float]] = deque(maxlen=40)
        self._state = "silent"
        self._last_change_t = 0.0
        self._last_t = None

    @staticmethod
    def chunk_features(pcm: bytes) -> dict[str, float]:
        if not pcm or len(pcm) < 4:
            return {"n": 0, "rms": 0.0, "zcr": 0.0, "hf_ratio": 0.0}
        arr = array("h")
        usable = len(pcm) - (len(pcm) % 2)
        arr.frombytes(pcm[:usable])
        if sys.byteorder != "little":
            arr.byteswap()
        n = len(arr)
        sum_sq = 0
        cross = 0
        diff_sq = 0
        prev = arr[0]
        prev_sign = prev >= 0
        for v in arr:
            sum_sq += v * v
            s = v >= 0
            if s != prev_sign:
                cross += 1
                prev_sign = s
            dv = v - prev
            diff_sq += dv * dv
            prev = v
        rms = math.sqrt(sum_sq / n) if n else 0.0
        d_rms = math.sqrt(diff_sq / n) if n else 0.0
        return {
            "n": n,
            "rms": rms,
            "zcr": cross / float(n) if n else 0.0,
            "hf_ratio": (d_rms / rms) if rms > 1e-6 else 0.0,
        }

    def feed(self, pcm: bytes, now_s: float) -> dict[str, Any]:
        f = self.chunk_features(pcm)
        if f["n"] <= 0:
            return self.snapshot()
        self._chunks.append(f)
        # Keep ~window_s of chunks based on sample counts
        target_samples = int(self.sample_rate * self.window_s)
        total_n = sum(c["n"] for c in self._chunks)
        while len(self._chunks) > 1 and total_n - self._chunks[0]["n"] >= target_samples:
            old = self._chunks.popleft()
            total_n -= old["n"]

        if total_n <= 0:
            return self.snapshot()
        rms_w = math.sqrt(sum(c["rms"] * c["rms"] * c["n"] for c in self._chunks) / total_n)
        zcr_w = sum(c["zcr"] * c["n"] for c in self._chunks) / total_n
        rms_vals = [c["rms"] for c in self._chunks if c["rms"] > 0]
        mean_rms = sum(rms_vals) / len(rms_vals) if rms_vals else 0.0
        var_rms = sum((r - mean_rms) ** 2 for r in rms_vals) / len(rms_vals) if len(rms_vals) > 1 else 0.0
        rms_cv = (math.sqrt(var_rms) / mean_rms) if mean_rms > 1e-6 else 0.0

        if rms_w < self.silence_rms:
            raw_state = "silent"
        else:
            if 0.03 <= zcr_w <= 0.26 and rms_cv >= 0.28:
                raw_state = "speech_like"
            elif rms_cv < 0.16 and zcr_w < 0.08:
                raw_state = "steady_noise"
            else:
                raw_state = "active_sound"

        # Brief 0.25s hold for non-silent transitions to avoid jitter on speech pauses
        if self._last_t is not None and raw_state != self._state:
            dt_since_change = now_s - self._last_change_t
            if self._state != "silent" and raw_state != "silent" and dt_since_change < 0.25:
                pass  # keep current active subtype briefly
            else:
                self._state = raw_state
                self._last_change_t = now_s
        elif self._last_t is None:
            self._state = raw_state
            self._last_change_t = now_s
        self._last_t = now_s
        return self.snapshot(rms_w=rms_w, zcr_w=zcr_w, rms_cv=rms_cv)

    def snapshot(self, rms_w: float | None = None, zcr_w: float = 0.0, rms_cv: float = 0.0) -> dict[str, Any]:
        label_map = {
            "silent": "静音",
            "steady_noise": "环境底噪",
            "speech_like": "人声活动",
            "active_sound": "节目有声",
        }
        label = label_map.get(self._state, "静音")
        sound_active = self._state in ("speech_like", "active_sound")
        audio_state_code = {
            "silent": "SILENT_MUTED",
            "steady_noise": "LOCAL_AMBIENT_NOISE",
            "speech_like": "LOCAL_SOUND",
            "active_sound": "LOCAL_SOUND",
        }[self._state]
        content_type = {
            "silent": "silent",
            "steady_noise": "ambient_noise",
            "speech_like": "local_sound_active",
            "active_sound": "local_sound_active",
        }[self._state]
        return {
            "state": self._state,
            "label": label,
            "sound_active": sound_active,
            "vad_active": self._state == "speech_like",
            "audio_state_code": audio_state_code,
            "content_type": content_type,
            "rms": round(float(rms_w if rms_w is not None else 0.0), 1),
            "zcr": round(float(zcr_w), 4),
            "rms_cv": round(float(rms_cv), 4),
        }
