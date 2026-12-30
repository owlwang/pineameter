from __future__ import annotations

"""Presence dwell-gating state machine before triggering cloud VLM (pure stdlib).

Rationale (vs fixed 30s dwell):
- A 30s dwell filters passers-by well but misses an entire 15s ad and most of a 30s ad.
- Default: 10s accumulated presence (normal) / 5s (ad_focus) unlocks VLM;
  brief tracking dropouts <=2s are bridged during accumulation;
  once active, brief absences <=20s keep the state warm (but new VLM calls pause when nobody is in frame).
"""

from typing import Any


class DwellGate:
    def __init__(
        self,
        dwell_normal_s: float = 10.0,
        dwell_ad_s: float = 5.0,
        grace_s: float = 20.0,
        bridge_s: float = 2.0,
    ):
        self.dwell_normal_s = max(0.0, float(dwell_normal_s))
        self.dwell_ad_s = max(0.0, float(dwell_ad_s))
        self.grace_s = max(1.0, float(grace_s))
        self.bridge_s = max(0.0, float(bridge_s))
        self.state = "idle"
        self.present_acc_s = 0.0
        self.last_seen_mono: float | None = None
        self._prev_t: float | None = None
        self.dwell_since_mono: float | None = None

    def set_normal_dwell(self, seconds: float) -> float:
        v = max(2.0, min(120.0, float(seconds)))
        self.dwell_normal_s = v
        return v

    def target_dwell_s(self, profile: str) -> float:
        if profile == "ad_focus":
            return min(self.dwell_normal_s, self.dwell_ad_s) if self.dwell_normal_s > 0 else 0.0
        return self.dwell_normal_s

    def update(self, now_mono_s: float, person_present: bool, profile: str = "normal", paused: bool = False) -> dict[str, Any]:
        dt = 0.0 if self._prev_t is None else max(0.0, min(5.0, now_mono_s - self._prev_t))
        self._prev_t = now_mono_s
        target = self.target_dwell_s(profile)

        if paused:
            return self.snapshot(target)

        if person_present:
            self.last_seen_mono = now_mono_s

        if self.state == "idle":
            if person_present:
                self.state = "accumulating"
                # First detected tick contributes 0 elapsed seconds so full dwell is measured honestly
                self.present_acc_s = 0.0
                if target <= 0.0:
                    self.state = "active"
                    self.dwell_since_mono = now_mono_s
            else:
                self.present_acc_s = 0.0

        elif self.state == "accumulating":
            if person_present:
                self.present_acc_s += dt
            else:
                absent_for = now_mono_s - (self.last_seen_mono or now_mono_s)
                if absent_for > self.bridge_s:
                    self.state = "idle"
                    self.present_acc_s = 0.0
            if self.state == "accumulating" and self.present_acc_s >= target:
                self.state = "active"
                self.dwell_since_mono = now_mono_s

        elif self.state == "active":
            if not person_present:
                absent_for = now_mono_s - (self.last_seen_mono or now_mono_s)
                if absent_for > self.grace_s:
                    self.state = "idle"
                    self.present_acc_s = 0.0
                    self.dwell_since_mono = None

        return self.snapshot(target)

    def snapshot(self, target: float | None = None, profile: str = "normal") -> dict[str, Any]:
        tgt = self.target_dwell_s(profile) if target is None else float(target)
        allow = (self.state == "active") and (self.last_seen_mono is not None) and (
            self._prev_t is None or (self._prev_t - self.last_seen_mono) <= self.bridge_s
        )
        return {
            "state": self.state,
            "present_acc_s": round(self.present_acc_s, 2),
            "target_dwell_s": round(tgt, 2),
            "grace_s": self.grace_s,
            "allow_vlm": bool(allow),
        }
