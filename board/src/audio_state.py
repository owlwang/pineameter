from __future__ import annotations

"""Deterministic audio fingerprint segmentation and query rate-limit scheduler.

Pure Python (no maix, no sleeping, no network): all time arrives via method arguments.
Intervals are measured on monotonic milliseconds; segment timestamps are wall milliseconds.
"""

from dataclasses import dataclass
from typing import Any, Mapping

from .acr_client import ChannelMatch, CustomFileMatch, IdentifyOutcome


STATE_SILENT = "SILENT_MUTED"
STATE_SEARCHING = "SEARCHING"
STATE_PROGRAM = "CHANNEL_LOCKED_PROGRAM"
STATE_AD = "AD_CONFIRMED"
STATE_UNKNOWN = "UNKNOWN_CONTENT"
STATE_UNVERIFIED = "UNVERIFIED"


@dataclass(frozen=True)
class SegmenterConfig:
    silence_rms_threshold: float = 350.0
    silence_timeout_ms: int = 4500
    window_seconds: float = 7.5
    boundary_window_seconds: float = 5.5
    lcd_steady_interval_ms: int = 12000
    lcd_change_interval_ms: int = 4000
    avr_search_interval_ms: int = 4000
    avr_ad_active_interval_ms: int = 4000
    boundary_probe_before_end_ms: int = 3000
    boundary_probe_after_end_ms: int = 5000
    boundary_probe_interval_ms: int = 2500
    predicted_end_grace_ms: int = 3000
    min_score: float = 60.0
    channel_switch_hits: int = 2
    ambiguous_score_gap: float = 5.0
    min_segment_ms: int = 500
    max_queries_per_minute: int = 36

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "SegmenterConfig":
        a = settings["audio"]
        f = settings["fingerprint"]
        return cls(
            silence_rms_threshold=float(a["silence_rms_threshold"]),
            silence_timeout_ms=int(round(float(a["silence_timeout_s"]) * 1000)),
            window_seconds=float(a["window_seconds"]),
            boundary_window_seconds=float(a["boundary_window_seconds"]),
            lcd_steady_interval_ms=int(float(f["lcd_steady_interval_s"]) * 1000),
            lcd_change_interval_ms=int(float(f["lcd_change_interval_s"]) * 1000),
            avr_search_interval_ms=int(float(f["avr_search_interval_s"]) * 1000),
            avr_ad_active_interval_ms=int(float(f["avr_ad_active_interval_s"]) * 1000),
            boundary_probe_before_end_ms=int(float(f["boundary_probe_before_end_s"]) * 1000),
            boundary_probe_after_end_ms=int(float(f.get("boundary_probe_after_end_s", 5.0)) * 1000),
            boundary_probe_interval_ms=int(float(f["boundary_probe_interval_s"]) * 1000),
            predicted_end_grace_ms=int(float(f["predicted_end_grace_s"]) * 1000),
            min_score=float(f["min_score"]),
            channel_switch_hits=int(f["channel_switch_hits"]),
            ambiguous_score_gap=float(f["ambiguous_score_gap"]),
            min_segment_ms=int(f["min_segment_ms"]),
            max_queries_per_minute=int(f["max_queries_per_minute"]),
        )


@dataclass(frozen=True)
class QueryPlan:
    project: str  # "none" | "avr" | "lcd" | "both"
    window_seconds: float
    reason: str

    @property
    def wants_avr(self) -> bool:
        return self.project in ("avr", "both")

    @property
    def wants_lcd(self) -> bool:
        return self.project in ("lcd", "both")


class CreativeRegistry:
    """Local metadata cache keyed by non-empty acrid / audio_id (never index empty strings)."""

    def __init__(self, entries: list[Mapping[str, Any]] | None = None):
        self._by_acrid: dict[str, dict[str, Any]] = {}
        self._by_audio_id: dict[str, dict[str, Any]] = {}
        for entry in entries or []:
            e = dict(entry)
            acrid = str(e.get("acrid") or e.get("acr_id") or "").strip()
            aid = str(e.get("audio_id") or "").strip()
            if acrid:
                self._by_acrid[acrid] = e
            if aid:
                self._by_audio_id[aid] = e

    def lookup(self, m: CustomFileMatch) -> dict[str, Any] | None:
        if m.acrid and m.acrid in self._by_acrid:
            return self._by_acrid[m.acrid]
        if m.audio_id and m.audio_id in self._by_audio_id:
            return self._by_audio_id[m.audio_id]
        return None


class ContentSegmenter:
    def __init__(self, cfg: SegmenterConfig, registry: CreativeRegistry | None = None):
        self.cfg = cfg
        self.registry = registry or CreativeRegistry([])
        self.state = STATE_SEARCHING
        self.channel_id: str | None = None
        self.channel_name: str | None = None
        self.channel_ambiguous = False
        self.ambiguous_candidates: list[dict[str, Any]] = []

        self._closed: list[dict[str, Any]] = []
        self._active: dict[str, Any] | None = None
        self._segment_seq = 0

        self._silence_since_mono: int | None = None
        self._last_audible_wall_ms: int | None = None
        self._silent_start_wall_ms: int | None = None
        self._force_after_silence = False

        self._last_lcd_mono: int | None = None
        self._last_avr_mono: int | None = None
        self._last_lcd_wall_ms: int | None = None
        self._pending_channel_id: str | None = None
        self._pending_channel_hits = 0
        self._avr_miss_count = 0
        self._query_events: list[tuple[int, int]] = []

    # -------------------- internal helpers --------------------

    def _next_seg_id(self) -> str:
        self._segment_seq += 1
        return f"seg_{self._segment_seq}"

    def _open_segment(
        self,
        content_type: str,
        start_ts_ms: int,
        audio_state: str,
        source: str,
        creative_id: str | None = None,
        title: str | None = None,
        brand: str | None = None,
        score: float | None = None,
        start_offset_ms: int | None = None,
        predicted_end_wall_ms: int | None = None,
        start_method: str = "",
    ) -> None:
        self._active = {
            "segment_id": self._next_seg_id(),
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "content_type": content_type,
            "creative_id": creative_id,
            "title": title,
            "brand": brand,
            "start_ts_ms": int(start_ts_ms),
            "end_ts_ms": None,
            "start_offset_ms": start_offset_ms,
            "end_reason": None,
            "score": score,
            "source": source,
            "audio_state": audio_state,
            "predicted_end_wall_ms": predicted_end_wall_ms,
            "start_method": start_method,
        }

    def _close_active(self, end_ts_ms: int | None, reason: str, apply_min_duration: bool = True) -> None:
        seg = self._active
        if seg is None:
            return
        end = int(end_ts_ms if end_ts_ms is not None else seg["start_ts_ms"])
        if end < seg["start_ts_ms"]:
            end = seg["start_ts_ms"]
        if apply_min_duration and (end - seg["start_ts_ms"]) < self.cfg.min_segment_ms:
            self._active = None
            return
        seg["end_ts_ms"] = end
        seg["end_reason"] = reason
        seg["channel_id"] = seg["channel_id"] if seg["channel_id"] is not None else self.channel_id
        seg["channel_name"] = seg["channel_name"] or self.channel_name
        self._closed.append(dict(seg))
        self._active = None

    def _open_program_from_channel(self, start_wall_ms: int, source: str = "acr_lcd") -> None:
        self._open_segment(
            content_type="program",
            start_ts_ms=start_wall_ms,
            audio_state=STATE_PROGRAM if self.state != STATE_UNKNOWN else STATE_UNKNOWN,
            source=source,
        )

    def _prune_queries(self, now_mono_ms: int) -> None:
        cutoff = now_mono_ms - 60000
        self._query_events = [(t, c) for (t, c) in self._query_events if t >= cutoff]

    def _used_quota(self, now_mono_ms: int) -> int:
        self._prune_queries(now_mono_ms)
        return sum(c for (_, c) in self._query_events)

    def queries_used_last_minute(self, now_mono_ms: int) -> int:
        return self._used_quota(now_mono_ms)

    # -------------------- public event inputs --------------------

    def pop_closed_segments(self) -> list[dict[str, Any]]:
        out = self._closed
        self._closed = []
        return out

    def on_audio_level(self, rms: float, now_mono_ms: int, now_wall_ms: int) -> None:
        if rms >= self.cfg.silence_rms_threshold:
            self._silence_since_mono = None
            self._last_audible_wall_ms = int(now_wall_ms)
            if self.state == STATE_SILENT:
                if self._silent_start_wall_ms is not None:
                    sil_end = max(self._silent_start_wall_ms, int(now_wall_ms))
                    if sil_end - self._silent_start_wall_ms >= self.cfg.min_segment_ms:
                        self._closed.append(
                            {
                                "segment_id": self._next_seg_id(),
                                "channel_id": self.channel_id,
                                "channel_name": self.channel_name,
                                "content_type": "silent",
                                "creative_id": None,
                                "title": None,
                                "brand": None,
                                "start_ts_ms": self._silent_start_wall_ms,
                                "end_ts_ms": sil_end,
                                "start_offset_ms": None,
                                "end_reason": "audio_resumed",
                                "score": None,
                                "source": "energy_gate",
                                "audio_state": STATE_SILENT,
                                "predicted_end_wall_ms": None,
                                "start_method": "",
                            }
                        )
                self._silent_start_wall_ms = None
                self.state = STATE_SEARCHING
                self._force_after_silence = True
                # Reset query timers so post-silence audio is queried immediately once allowed by quota
                self._last_avr_mono = None
                self._last_lcd_mono = None
        else:
            if self._silence_since_mono is None:
                self._silence_since_mono = int(now_mono_ms)
            if self.state != STATE_SILENT and (int(now_mono_ms) - self._silence_since_mono) >= self.cfg.silence_timeout_ms:
                last_aud = self._last_audible_wall_ms if self._last_audible_wall_ms is not None else int(now_wall_ms)
                self._close_active(end_ts_ms=last_aud, reason="silence")
                self.state = STATE_SILENT
                self._silent_start_wall_ms = int(last_aud)

    def tick(self, now_mono_ms: int, novelty: bool = False) -> QueryPlan:
        if self.state == STATE_SILENT:
            return QueryPlan("none", 0.0, "silent_no_query")

        now = int(now_mono_ms)
        win_ad = self.state == STATE_AD
        in_boundary_window = False
        boundary_due = False
        if self._active is not None and self._active.get("predicted_end_wall_ms") is not None:
            # wall-clock predicted end compared via approximate offset from latest wall time when known
            ref_wall = self._last_audible_wall_ms
            if ref_wall is not None:
                pred = int(self._active["predicted_end_wall_ms"])
                if pred - self.cfg.boundary_probe_before_end_ms <= ref_wall <= pred + self.cfg.boundary_probe_after_end_ms:
                    in_boundary_window = True
                    avr_interval = self.cfg.boundary_probe_interval_ms
                else:
                    avr_interval = self.cfg.avr_ad_active_interval_ms
            else:
                avr_interval = self.cfg.avr_ad_active_interval_ms
        elif win_ad:
            avr_interval = self.cfg.avr_ad_active_interval_ms
        elif novelty:
            avr_interval = self.cfg.lcd_change_interval_ms
        else:
            avr_interval = self.cfg.avr_search_interval_ms

        avr_due = self._last_avr_mono is None or (now - self._last_avr_mono) >= int(avr_interval)
        lcd_interval = self.cfg.lcd_steady_interval_ms if self.channel_id else self.cfg.lcd_change_interval_ms
        lcd_due = self._last_lcd_mono is None or (now - self._last_lcd_mono) >= int(lcd_interval)

        if novelty and self._last_avr_mono is not None and (now - self._last_avr_mono) >= self.cfg.lcd_change_interval_ms:
            avr_due = True

        forced = self._force_after_silence
        want_avr = bool(avr_due or forced)
        want_lcd = bool(lcd_due or forced)
        self._force_after_silence = False

        if not want_avr and not want_lcd:
            return QueryPlan("none", self.cfg.window_seconds, "interval_not_due")

        # Choose preferred projects and enforce rolling 60s query quota (1 unit per project request)
        avail = self.cfg.max_queries_per_minute - self._used_quota(now)
        if avail <= 0:
            return QueryPlan("none", self.cfg.window_seconds, "quota_throttled")

        avr_priority_first = win_ad or self.channel_id is not None or self.state == STATE_SEARCHING
        picked: list[str] = []
        order = ["avr", "lcd"] if avr_priority_first else ["lcd", "avr"]
        for p in order:
            wanted = want_avr if p == "avr" else want_lcd
            if wanted and len(picked) < avail:
                picked.append(p)

        if not picked:
            return QueryPlan("none", self.cfg.window_seconds, "quota_throttled")

        if "avr" in picked:
            self._last_avr_mono = now
        if "lcd" in picked:
            self._last_lcd_mono = now

        project = "both" if len(picked) == 2 else picked[0]
        window_s = self.cfg.boundary_window_seconds if (win_ad and in_boundary_window) else self.cfg.window_seconds
        reason = "boundary_probe" if in_boundary_window else ("force_after_silence" if forced else ("novelty_trigger" if novelty else "scheduled"))
        return QueryPlan(project=project, window_seconds=window_s, reason=reason)

    def on_lcd_result(self, now_wall_ms: int, outcome: IdentifyOutcome) -> None:
        self._last_lcd_wall_ms = int(now_wall_ms)
        if not outcome.ok or not outcome.channels:
            return
        valid = [c for c in outcome.channels if c.score is None or c.score >= self.cfg.min_score]
        if not valid:
            return
        best = valid[0]
        # Ambiguity detection: two distinct channel IDs within score gap
        second = next((c for c in valid[1:] if c.acrid != best.acrid), None)
        if second is not None and (best.score or 100.0) - (second.score or 100.0) <= self.cfg.ambiguous_score_gap:
            self.channel_ambiguous = True
            self.ambiguous_candidates = [
                {"acrid": c.acrid, "title": c.title, "score": c.score} for c in valid[:2]
            ]
            if self.channel_id is None:
                # Do not arbitrarily pick one when never confirmed and ambiguous
                return
        else:
            self.channel_ambiguous = False
            self.ambiguous_candidates = []

        if self.channel_id is None:
            # First lock: accept best non-ambiguous (or sticky) channel directly
            self.channel_id = best.acrid
            self.channel_name = best.title
            self._pending_channel_id = None
            self._pending_channel_hits = 0
            if self.state != STATE_AD and self._active is None and self.state != STATE_SILENT:
                self.state = STATE_PROGRAM
                self._open_program_from_channel(int(now_wall_ms), source="acr_lcd")
            return

        if best.acrid == self.channel_id:
            self.channel_name = best.title or self.channel_name
            self._pending_channel_id = None
            self._pending_channel_hits = 0
            return

        # Different channel candidate: require consecutive hits to switch
        if self._pending_channel_id == best.acrid:
            self._pending_channel_hits += 1
        else:
            self._pending_channel_id = best.acrid
            self._pending_channel_hits = 1

        if self._pending_channel_hits >= self.cfg.channel_switch_hits:
            self._close_active(end_ts_ms=int(now_wall_ms), reason="channel_switch")
            self.channel_id = best.acrid
            self.channel_name = best.title
            self._pending_channel_id = None
            self._pending_channel_hits = 0
            self._avr_miss_count = 0
            self.state = STATE_PROGRAM
            if self.state != STATE_SILENT:
                self._open_program_from_channel(int(now_wall_ms), source="acr_lcd")

    def on_avr_result(
        self,
        now_wall_ms: int,
        outcome: IdentifyOutcome,
        sample_start_wall_ms: int,
        sample_duration_ms: int,
    ) -> None:
        now_w = int(now_wall_ms)
        if not outcome.ok or not outcome.custom_files:
            self._avr_miss_count += 1
            self._maybe_close_ad_on_miss(now_w)
            return

        m: CustomFileMatch = outcome.custom_files[0]
        meta = self.registry.lookup(m) or {}
        kind = str(meta.get("kind") or "ad")
        cid = str(meta.get("creative_id") or m.acrid or m.audio_id or m.title)
        title = str(meta.get("title") or m.title or cid)
        brand = meta.get("brand")
        dur_raw = meta.get("duration_s")
        dur_s = float(dur_raw) if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw > 0 else None

        start_est, method = m.estimate_start_wall_ms(int(sample_start_wall_ms), int(round(sample_duration_ms)))
        if method != "db_sample_offsets":
            # Fallback offset estimates are less exact; clamp only to non-future sanity
            start_est = min(start_est, now_w + 500)
        start_offset_ms = m.db_begin_ms

        self._avr_miss_count = 0

        if kind == "ad":
            pred_end = (int(round(start_est + dur_s * 1000))) if dur_s is not None else None
            if self.state == STATE_AD and self._active is not None and self._active.get("creative_id") == cid:
                if m.score is not None:
                    prev_score = self._active.get("score")
                    self._active["score"] = m.score if prev_score is None else max(prev_score, m.score)
                if self._active.get("predicted_end_wall_ms") is None and pred_end is not None:
                    self._active["predicted_end_wall_ms"] = pred_end
                return

            prev_was_ad = self.state == STATE_AD
            boundary = start_est if self._active is not None else now_w
            if self._active is not None:
                boundary = max(self._active["start_ts_ms"], min(boundary, now_w))
            self._close_active(end_ts_ms=boundary, reason="matched_next" if prev_was_ad else "ad_start")
            self.state = STATE_AD
            self._open_segment(
                content_type="ad",
                start_ts_ms=start_est,
                audio_state=STATE_AD,
                source="acr_avr",
                creative_id=cid,
                title=title,
                brand=brand if isinstance(brand, str) else None,
                score=m.score,
                start_offset_ms=start_offset_ms,
                predicted_end_wall_ms=pred_end,
                start_method=method,
            )
            return

        # Custom non-ad content (e.g., program theme/signature identified)
        boundary = start_est if self._active is not None else now_w
        if self._active is not None:
            boundary = max(self._active["start_ts_ms"], min(boundary, now_w))
        self._close_active(end_ts_ms=boundary, reason="program_match")
        self.state = STATE_PROGRAM
        self._open_segment(
            content_type="program",
            start_ts_ms=start_est,
            audio_state=STATE_PROGRAM,
            source="acr_avr",
            creative_id=cid,
            title=title,
            brand=None,
            score=m.score,
            start_offset_ms=start_offset_ms,
            start_method=method,
        )

    def _maybe_close_ad_on_miss(self, now_wall_ms: int) -> None:
        if self.state != STATE_AD or self._active is None:
            return
        pred = self._active.get("predicted_end_wall_ms")
        close_at: int | None = None
        reason = ""
        if pred is not None:
            if now_wall_ms >= pred + self.cfg.predicted_end_grace_ms or (self._avr_miss_count >= 2 and now_wall_ms >= pred):
                close_at = int(pred)
                reason = "predicted_end"
        elif self._avr_miss_count >= 5:
            close_at = now_wall_ms
            reason = "unmatched_change"
        if close_at is None:
            return
        boundary = max(self._active["start_ts_ms"], min(close_at, now_wall_ms))
        self._close_active(end_ts_ms=boundary, reason=reason)
        self.state = STATE_PROGRAM if self.channel_id else STATE_SEARCHING
        self._open_segment(
            content_type="program" if self.channel_id else "unknown_content",
            start_ts_ms=boundary,
            audio_state=self.state,
            source="segmenter_transition",
        )

    def status_snapshot(self) -> dict[str, Any]:
        active_view = None
        if self._active is not None:
            active_view = {k: v for k, v in self._active.items() if k != "predicted_end_wall_ms"}
            active_view["predicted_end_wall_ms"] = self._active.get("predicted_end_wall_ms")
        return {
            "audio_state": self.state,
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "channel_ambiguous": self.channel_ambiguous,
            "ambiguous_candidates": list(self.ambiguous_candidates),
            "active_segment": active_view,
        }
