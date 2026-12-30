from __future__ import annotations

"""Deterministic 1-second multimodal fusion, backfill and ad-report metrics.

Pure Python (no maix). All metrics are computed here, never by an LLM.
Attention fields are RGB face/gaze estimates, not infrared eye-tracking measurements.
"""

from collections import Counter
from dataclasses import dataclass
import copy
import math
from typing import Any, Iterable, Mapping


GAZE_ENUM = {"tv", "phone", "person", "away", "unclear", "tv_estimated"}
POSTURE_ENUM = {"sitting", "standing", "lying", "leaving", "unclear"}
EXPR_ENUM = {"neutral", "happy", "surprised", "frown", "sad", "unclear"}
NON_TV_GAZE = {"phone", "person", "away"}


@dataclass(frozen=True)
class FusionConfig:
    gaze_ttl_ms: int = 3500
    posture_ttl_ms: int = 3000
    expression_ttl_ms: int = 5000
    min_vlm_confidence: float = 0.6
    presence_hold_ms: int = 1500
    track_expire_ms: int = 2500
    backfill_window_s: int = 5
    non_tv_hysteresis_bins: int = 2
    phone_remember_ms: int = 4000
    co_viewing_min_people: int = 2
    phone_min_bins_for_pickup: int = 3
    leave_min_bins: int = 3
    reaction_min_s: float = 1.0
    posture_min_confidence: float = 0.45
    posture_hold_ttl_ms: int = 20500
    expression_hold_ttl_ms: int = 16500

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "FusionConfig":
        f = settings["fusion"]
        return cls(
            gaze_ttl_ms=int(float(f["gaze_ttl_s"]) * 1000),
            posture_ttl_ms=int(float(f["posture_ttl_s"]) * 1000),
            expression_ttl_ms=int(float(f["expression_ttl_s"]) * 1000),
            min_vlm_confidence=float(f["min_vlm_confidence"]),
            presence_hold_ms=int(f["presence_hold_ms"]),
            track_expire_ms=int(f["track_expire_ms"]),
            backfill_window_s=int(f["backfill_window_s"]),
            non_tv_hysteresis_bins=int(f["non_tv_hysteresis_bins"]),
            phone_remember_ms=int(float(f["phone_remember_s"]) * 1000),
            co_viewing_min_people=int(f["co_viewing_min_people"]),
            phone_min_bins_for_pickup=int(f["phone_min_bins_for_pickup"]),
            leave_min_bins=int(f["leave_min_bins"]),
            reaction_min_s=float(f["reaction_min_s"]),
            posture_min_confidence=float(f.get("posture_min_confidence", 0.45)),
            posture_hold_ttl_ms=int(float(f.get("posture_hold_ttl_s", 20.5)) * 1000),
            expression_hold_ttl_ms=int(float(f.get("expression_hold_ttl_s", 16.5)) * 1000),
        )


@dataclass(frozen=True)
class GeometrySample:
    viewer_key: str
    present: bool = True
    posture: str = "unclear"
    head_toward_tv: bool | None = None
    emotion_label: str | None = None
    emotion_conf: float = 0.0


@dataclass(frozen=True)
class VlmRecord:
    viewer_key: str
    target_mono_ms: float
    gaze_target: str = "unclear"
    posture: str = "unclear"
    activity: str = "watching_tv"
    expression: str = "unclear"
    confidence: float = 0.5
    present: bool = True


def _initial_viewer_state() -> dict[str, Any]:
    return {
        "stable_gaze": "unclear",
        "pending_gaze": None,
        "pending_count": 0,
        "last_phone_mono": None,
        "last_seen_geom_mono": None,
    }


class FusionEngine:
    """Replays affected second bins on late VLM arrival using stored state snapshots.

    Backfill is exact and order-independent: for affected seconds [s, max_closed], we restore
    the hysteresis snapshot at s-1 and replay forward in ascending ts_sec order.
    """

    def __init__(self, cfg: FusionConfig):
        self.cfg = cfg
        self._history: dict[str, list[VlmRecord]] = {}
        self._geom_by_ts: dict[int, dict[str, GeometrySample]] = {}
        self._content_by_ts: dict[int, dict[str, Any]] = {}
        self._closed_ts: set[int] = set()
        self._provisional_by_ts: dict[int, bool] = {}
        self._snapshots: dict[int, dict[str, dict[str, Any]]] = {}
        self._rows: dict[tuple[int, str], dict[str, Any]] = {}

    def ingest_geometry(self, ts_sec: int, samples: Iterable[GeometrySample], replace: bool = False) -> None:
        ts = int(ts_sec)
        if replace or ts not in self._geom_by_ts:
            self._geom_by_ts[ts] = {}
        bucket = self._geom_by_ts[ts]
        for s in samples:
            bucket[s.viewer_key] = s

    def _best_vlm_at(self, viewer_key: str, center_mono_ms: float) -> tuple[VlmRecord | None, float]:
        hist = self._history.get(viewer_key)
        if not hist:
            return None, math.inf
        max_lookback = max(self.cfg.gaze_ttl_ms, self.cfg.posture_ttl_ms, self.cfg.expression_ttl_ms) + 2000.0
        # Most recent record not meaningfully newer than bin center (+200ms tolerance)
        causal = [r for r in hist if r.target_mono_ms <= center_mono_ms + 200.0 and (center_mono_ms - r.target_mono_ms) <= max_lookback]
        if causal:
            rec = causal[-1]
            age = max(0.0, center_mono_ms - rec.target_mono_ms)
            return rec, age
        # Otherwise earliest near-future record within 2s (e.g., first observation just after midpoint)
        near_future = [r for r in hist if 0.0 <= (r.target_mono_ms - center_mono_ms) <= 2000.0]
        if near_future:
            rec = near_future[0]
            return rec, 0.0
        return None, math.inf

    def _latest_concrete_vlm(
        self,
        viewer_key: str,
        center_mono_ms: float,
        field: str,
        ttl_ms: int,
        min_conf: float,
        valid_set: set[str],
    ) -> VlmRecord | None:
        """Find most recent PRESENT VLM record (<= center+200ms) whose `field` is concrete & confident.

        Unlike `_best_vlm_at` (which returns only the newest record and ignores it if that one
        says `unclear`), this walks back to the last usable value for a single field so a brief
        motion-induced `unclear` answer does not wipe out a valid prior posture/expression.
        Never holds `leaving` or `present=False` records.
        """
        hist = self._history.get(viewer_key)
        if not hist:
            return None
        for r in reversed(hist):
            if r.target_mono_ms > center_mono_ms + 200.0:
                continue
            age = center_mono_ms - r.target_mono_ms
            if age < -200.0:
                continue
            if age > ttl_ms:
                break  # hist sorted ascending -> older records only exceed ttl further
            if not r.present or r.confidence < min_conf:
                continue
            val = getattr(r, field, None)
            if isinstance(val, str) and val in valid_set and val != "unclear" and val != "leaving":
                return r
        return None

    def _compute_one_second(
        self,
        ts_sec: int,
        state: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        center_mono = float(ts_sec * 1000 + 500)
        geom_map = self._geom_by_ts.get(ts_sec, {})
        candidate_keys = set(geom_map.keys())
        # Include VLM-only keys with recent fresh record
        for vk in list(self._history.keys()):
            rec, _ = self._best_vlm_at(vk, center_mono)
            if rec is not None and rec.present and (center_mono - rec.target_mono_ms) <= self.cfg.presence_hold_ms:
                candidate_keys.add(vk)

        out: dict[str, dict[str, Any]] = {}
        content = self._content_by_ts.get(ts_sec, {})
        for vk in sorted(candidate_keys):
            st = state.setdefault(vk, _initial_viewer_state())
            g = geom_map.get(vk)
            if g is not None and g.present:
                st["last_seen_geom_mono"] = center_mono

            rec, age_ms = self._best_vlm_at(vk, center_mono)
            min_conf = self.cfg.min_vlm_confidence

            gaze_fresh = rec is not None and age_ms <= self.cfg.gaze_ttl_ms and rec.confidence >= min_conf and rec.gaze_target in GAZE_ENUM and rec.gaze_target != "unclear"
            posture_fresh = rec is not None and age_ms <= self.cfg.posture_ttl_ms and rec.confidence >= min(min_conf, self.cfg.posture_min_confidence) and rec.posture in POSTURE_ENUM and rec.posture != "unclear"
            expr_fresh = rec is not None and age_ms <= self.cfg.expression_ttl_ms and rec.confidence >= min_conf and rec.expression in EXPR_ENUM and rec.expression != "unclear"
            activity_fresh = rec is not None and age_ms <= self.cfg.gaze_ttl_ms and rec.confidence >= min_conf and bool(rec.activity)

            # Presence
            geom_present = bool(g.present) if g is not None else False
            last_seen = st["last_seen_geom_mono"]
            within_hold = last_seen is not None and (center_mono - last_seen) <= self.cfg.presence_hold_ms
            vlm_present_fresh = rec is not None and rec.present and age_ms <= self.cfg.presence_hold_ms and rec.posture != "leaving"
            present = geom_present or (vlm_present_fresh and (within_hold if g is not None or last_seen is not None else True))

            # Raw gaze and hysteresis
            phone_recent = st["last_phone_mono"] is not None and (center_mono - st["last_phone_mono"]) <= self.cfg.phone_remember_ms
            if gaze_fresh and rec is not None:
                raw_gaze = rec.gaze_target
            elif (g.head_toward_tv if g is not None else None) is True and not phone_recent:
                raw_gaze = "tv_estimated"
            else:
                raw_gaze = "unclear"

            if raw_gaze == "phone":
                st["last_phone_mono"] = center_mono

            if raw_gaze in NON_TV_GAZE:
                if st["stable_gaze"] == raw_gaze:
                    st["pending_gaze"] = None
                    st["pending_count"] = 0
                elif st["pending_gaze"] == raw_gaze:
                    st["pending_count"] += 1
                    if st["pending_count"] >= self.cfg.non_tv_hysteresis_bins:
                        st["stable_gaze"] = raw_gaze
                        st["pending_gaze"] = None
                        st["pending_count"] = 0
                else:
                    st["pending_gaze"] = raw_gaze
                    st["pending_count"] = 1
            elif raw_gaze in ("tv", "tv_estimated"):
                st["stable_gaze"] = raw_gaze
                st["pending_gaze"] = None
                st["pending_count"] = 0
            else:
                st["stable_gaze"] = "unclear"
                st["pending_gaze"] = None
                st["pending_count"] = 0

            gaze_target = st["stable_gaze"]
            facing_strict = bool(present and gaze_target == "tv")
            facing_loose = bool(present and gaze_target in ("tv", "tv_estimated"))

            min_posture_conf = min(min_conf, self.cfg.posture_min_confidence)
            used_vlm_hold = False
            hold_conf = None

            # Departure is never masked by hold: fresh explicit leaving takes effect immediately.
            leaving_fresh = rec is not None and age_ms <= self.cfg.gaze_ttl_ms and rec.confidence >= min_conf and rec.posture == "leaving"
            if leaving_fresh and rec is not None:
                posture = "leaving"
            elif posture_fresh and rec is not None:
                posture = rec.posture
            elif g is not None and g.posture in ("sitting", "standing", "lying"):
                # Current-frame local pose prior sees real posture change -> prefer over older held VLM
                posture = g.posture
            else:
                held_p = self._latest_concrete_vlm(vk, center_mono, "posture", self.cfg.posture_hold_ttl_ms, min_posture_conf, POSTURE_ENUM) if present else None
                if held_p is not None:
                    posture = held_p.posture
                    used_vlm_hold = True
                    hold_conf = held_p.confidence
                else:
                    posture = (g.posture if g is not None and g.posture in POSTURE_ENUM else "unclear")
            if posture == "leaving" and present:
                present = False

            if expr_fresh and rec is not None:
                expression = rec.expression
            elif g is not None and g.emotion_label in EXPR_ENUM and g.emotion_label != "unclear" and g.emotion_conf >= 0.5:
                expression = str(g.emotion_label)
            else:
                held_e = self._latest_concrete_vlm(vk, center_mono, "expression", self.cfg.expression_hold_ttl_ms, min_conf, EXPR_ENUM) if present else None
                if held_e is not None:
                    expression = held_e.expression
                    used_vlm_hold = True
                    if hold_conf is None:
                        hold_conf = held_e.confidence
                else:
                    expression = "unclear"

            activity = rec.activity if (activity_fresh and rec is not None) else ("using_phone" if gaze_target == "phone" else "watching_tv" if gaze_target == "tv" else "other")

            if gaze_fresh or posture_fresh or expr_fresh:
                evidence_source = "vlm" if (gaze_fresh and rec is not None and age_ms <= self.cfg.gaze_ttl_ms) else "mixed"
                conf = rec.confidence if rec is not None else 0.5
            elif used_vlm_hold:
                evidence_source = "vlm_hold"
                conf = float(hold_conf if hold_conf is not None else 0.5)
            else:
                evidence_source = "geometry_fallback"
                conf = 0.55

            row = {
                "ts_sec": int(ts_sec),
                "viewer_key": vk,
                "present": bool(present),
                "posture": posture,
                "facing_tv": facing_strict,
                "facing_tv_loose": facing_loose,
                "gaze_target": gaze_target,
                "activity": activity,
                "expression": expression,
                "confidence": round(max(0.0, min(1.0, float(conf))), 4),
                "evidence_source": evidence_source,
                "provisional": True,
                "channel_id": content.get("channel_id"),
                "content_type": content.get("content_type", "unknown_content"),
                "creative_id": content.get("creative_id"),
                "audio_state": content.get("audio_state", "UNVERIFIED"),
            }
            out[vk] = row
        return out

    def close_second(self, ts_sec: int, content: Mapping[str, Any]) -> list[dict[str, Any]]:
        ts = int(ts_sec)
        self._content_by_ts[ts] = dict(content)
        self._closed_ts.add(ts)
        self._provisional_by_ts[ts] = True
        prev_state = copy.deepcopy(self._snapshots.get(ts - 1, {}))
        rows_map = self._compute_one_second(ts, prev_state)
        self._snapshots[ts] = copy.deepcopy(prev_state)
        out = []
        for vk, row in rows_map.items():
            row["provisional"] = True
            self._rows[(ts, vk)] = row
            out.append(dict(row))
        # Prune very old snapshots/history (>10 min retained for reports via SQLite anyway)
        cutoff = ts - 600
        for old_ts in [t for t in self._snapshots if t < cutoff]:
            del self._snapshots[old_ts]
            self._content_by_ts.pop(old_ts, None)
            self._geom_by_ts.pop(old_ts, None)
        return out

    def ingest_vlm(self, records: Iterable[VlmRecord]) -> set[int]:
        rec_list = list(records)
        if not rec_list:
            return set()
        affected_closed: set[int] = set()
        min_ts = min(int(r.target_mono_ms // 1000) for r in rec_list) - 1
        max_ts = max(int(r.target_mono_ms // 1000) for r in rec_list) + 1

        for r in rec_list:
            hist = self._history.setdefault(r.viewer_key, [])
            hist.append(r)
            hist.sort(key=lambda x: x.target_mono_ms)
            # Keep at most recent 120 records per viewer (plenty for multi-second backfill)
            if len(hist) > 120:
                del hist[:-120]

        if self._closed_ts:
            hi_closed = max(self._closed_ts)
            replay_start = min_ts
            end_replay = min(hi_closed, max_ts)
            if replay_start <= end_replay and self._closed_ts:
                state = copy.deepcopy(self._snapshots.get(replay_start - 1, {}))
                for ts in range(replay_start, end_replay + 1):
                    if ts not in self._closed_ts:
                        # Ensure gap bins have a consistent snapshot chain
                        self._snapshots[ts] = copy.deepcopy(state)
                        continue
                    rows_map = self._compute_one_second(ts, state)
                    self._snapshots[ts] = copy.deepcopy(state)
                    prov = self._provisional_by_ts.get(ts, False)
                    for vk, row in rows_map.items():
                        row["provisional"] = prov
                        self._rows[(ts, vk)] = row
                    affected_closed.add(ts)
        return affected_closed

    def mark_sealed_up_to(self, ts_sec_exclusive: int) -> None:
        bound = int(ts_sec_exclusive)
        for ts in list(self._provisional_by_ts.keys()):
            if ts < bound and self._provisional_by_ts[ts]:
                self._provisional_by_ts[ts] = False
                for (t, _vk), row in self._rows.items():
                    if t == ts:
                        row["provisional"] = False

    def collect_rows(self, up_to_ts_exclusive: int | None = None) -> list[dict[str, Any]]:
        out = []
        for (ts, _vk), row in sorted(self._rows.items()):
            if up_to_ts_exclusive is None or ts < up_to_ts_exclusive:
                out.append(dict(row))
        return out

    def rows_for_segment(self, segment: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        start_ts = int(segment["start_ts_ms"])
        end_ts = int(segment["end_ts_ms"]) if segment.get("end_ts_ms") is not None else start_ts
        s_sec = int(math.floor(start_ts / 1000.0))
        e_sec = int(math.ceil(end_ts / 1000.0))
        rows = [dict(r) for (ts, _vk), r in sorted(self._rows.items()) if s_sec <= ts < e_sec]
        baseline = [
            dict(r) for (ts, _vk), r in sorted(self._rows.items())
            if (start_ts - 15000) // 1000 <= ts < (start_ts - 5000) // 1000
        ]
        return rows, baseline



def _replay_rows_for_ablation(events: list[Mapping[str, Any]], use_vlm: bool, cfg: "FusionConfig"):
    """Deterministic replay for ablation (same inputs, identical per-second close loop)."""
    eng = FusionEngine(cfg)
    geom_by_sec: dict[int, list[GeometrySample]] = {}
    vlm_by_sec: dict[int, list[VlmRecord]] = {}
    content_by_sec: dict[int, dict[str, Any]] = {}
    all_ts: set[int] = set()

    for e in events:
        t = e.get("type")
        if t == "geom":
            ts = int(e["ts_sec"])
            all_ts.add(ts)
            geom_by_sec.setdefault(ts, []).append(
                GeometrySample(
                    viewer_key=str(e["viewer_key"]),
                    present=bool(e.get("present", True)),
                    posture=str(e.get("posture", "unclear")),
                    head_toward_tv=e.get("head_toward_tv") if isinstance(e.get("head_toward_tv"), bool) else None,
                    emotion_label=e.get("emotion_label"),
                    emotion_conf=float(e.get("emotion_conf", 0.0)),
                )
            )
            if isinstance(e.get("content"), dict):
                content_by_sec[ts] = dict(e["content"])
        elif t == "vlm" and use_vlm:
            target_ms = float(e["target_ms"])
            ts = int(target_ms // 1000)
            all_ts.add(ts)
            vlm_by_sec.setdefault(ts, []).append(
                VlmRecord(
                    viewer_key=str(e["viewer_key"]),
                    target_mono_ms=target_ms,
                    gaze_target=str(e.get("gaze_target", "unclear")),
                    posture=str(e.get("posture", "unclear")),
                    activity=str(e.get("activity", "watching_tv")),
                    expression=str(e.get("expression", "unclear")),
                    confidence=float(e.get("confidence", 0.5)),
                    present=bool(e.get("present", True)),
                )
            )
    if not all_ts:
        return [], None, None, None
    min_ts, max_ts = min(all_ts), max(all_ts)
    default_content = {"channel_id": None, "content_type": "local_sound_active", "creative_id": None, "audio_state": "LOCAL_SOUND"}
    for ts in range(min_ts, max_ts + 1):
        if ts in geom_by_sec:
            eng.ingest_geometry(ts, geom_by_sec[ts])
        if use_vlm and ts in vlm_by_sec:
            eng.ingest_vlm(vlm_by_sec[ts])
        eng.close_second(ts, content_by_sec.get(ts, default_content))
    rows = eng.collect_rows()
    seg = {"start_ts_ms": min_ts * 1000, "end_ts_ms": (max_ts + 1) * 1000, "creative_id": None, "title": f"ablation_{use_vlm}"}
    metrics = compute_ad_report(seg, rows, cfg=cfg)
    return rows, metrics, min_ts, max_ts


def _ablation_label_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pres = [r for r in rows if r.get("present")]
    n = len(pres)
    if not n:
        return {
            "present_person_s": 0, "facing_tv_person_s": 0, "phone_person_s": 0,
            "known_gaze_pct": 0.0, "known_posture_pct": 0.0, "known_expr_pct": 0.0,
        }
    facing = sum(1 for r in pres if r.get("facing_tv"))
    phone = sum(1 for r in pres if r.get("gaze_target") == "phone")
    kg = sum(1 for r in pres if r.get("gaze_target") != "unclear")
    kp = sum(1 for r in pres if r.get("posture") != "unclear")
    ke = sum(1 for r in pres if r.get("expression") != "unclear")
    return {
        "present_person_s": n,
        "facing_tv_person_s": facing,
        "phone_person_s": phone,
        "known_gaze_pct": round(kg * 100.0 / n, 2),
        "known_posture_pct": round(kp * 100.0 / n, 2),
        "known_expr_pct": round(ke * 100.0 / n, 2),
    }


def compute_vlm_contribution(events: Iterable[Mapping[str, Any]], cfg: "FusionConfig | None" = None) -> dict[str, Any]:
    """Controlled counterfactual comparison: same recorded inputs, use_vlm=False vs use_vlm=True.

    Pure local compute (zero cloud LLM calls). Returns compact summary (safe for /api/state).
    """
    cfg = cfg or FusionConfig()
    ev = list(events)
    if not ev:
        return {"ok": False, "error": "该时间窗口内没有录制事件可用于回放"}
    rows_off, m_off, min_ts, max_ts = _replay_rows_for_ablation(ev, False, cfg)
    rows_on, m_on, _, _ = _replay_rows_for_ablation(ev, True, cfg)
    if not rows_off and not rows_on:
        return {"ok": False, "error": "回放未产生有效秒级记录"}

    off_map = {(int(r["ts_sec"]), str(r["viewer_key"])): r for r in rows_off}
    on_map = {(int(r["ts_sec"]), str(r["viewer_key"])): r for r in rows_on}
    keys = sorted(set(off_map.keys()) | set(on_map.keys()))
    gaze_diff = posture_diff = expr_diff = present_diff = 0
    for k in keys:
        a = off_map.get(k, {})
        b = on_map.get(k, {})
        if a.get("gaze_target") != b.get("gaze_target"):
            gaze_diff += 1
        if a.get("posture") != b.get("posture"):
            posture_diff += 1
        if a.get("expression") != b.get("expression"):
            expr_diff += 1
        if bool(a.get("present")) != bool(b.get("present")):
            present_diff += 1

    s_off = _ablation_label_stats(rows_off)
    s_on = _ablation_label_stats(rows_on)
    delta = {
        "present_person_s": s_on["present_person_s"] - s_off["present_person_s"],
        "facing_tv_person_s": s_on["facing_tv_person_s"] - s_off["facing_tv_person_s"],
        "phone_person_s": s_on["phone_person_s"] - s_off["phone_person_s"],
        "known_gaze_pp": round(s_on["known_gaze_pct"] - s_off["known_gaze_pct"], 2),
        "known_posture_pp": round(s_on["known_posture_pct"] - s_off["known_posture_pct"], 2),
        "known_expr_pp": round(s_on["known_expr_pct"] - s_off["known_expr_pct"], 2),
        "attention_rate_diff": round(float((m_on or {}).get("attention_rate_est", 0.0)) - float((m_off or {}).get("attention_rate_est", 0.0)), 4),
    }
    return {
        "ok": True,
        "span_seconds": int((max_ts or 0) - (min_ts or 0) + 1),
        "min_ts": min_ts, "max_ts": max_ts,
        "events_total": len(ev),
        "vlm_events": sum(1 for e in ev if e.get("type") == "vlm"),
        "geom_events": sum(1 for e in ev if e.get("type") == "geom"),
        "off": {**s_off, "attention_rate_est": (m_off or {}).get("attention_rate_est", 0.0)},
        "on": {**s_on, "attention_rate_est": (m_on or {}).get("attention_rate_est", 0.0)},
        "delta": delta,
        "diff_cells": {
            "gaze_changed": gaze_diff, "posture_changed": posture_diff,
            "expr_changed": expr_diff, "present_changed": present_diff,
            "union_viewer_seconds": len(keys),
        },
    }


def _overlap_weight(ts_sec: int, start_ms: int, end_ms: int) -> float:
    a = max(start_ms, ts_sec * 1000)
    b = min(end_ms, (ts_sec + 1) * 1000)
    return max(0.0, (b - a) / 1000.0)


def _bool_runs(flags: list[tuple[int, bool]]) -> list[tuple[int, int]]:
    """Given sorted [(ts_sec, flag)], return list of (start_ts, length_bins) for flag==True runs."""
    runs: list[tuple[int, int]] = []
    cur_start: int | None = None
    cur_len = 0
    prev_ts: int | None = None
    for ts, f in flags:
        if f:
            if cur_start is not None and prev_ts is not None and ts == prev_ts + 1:
                cur_len += 1
            else:
                if cur_start is not None:
                    runs.append((cur_start, cur_len))
                cur_start = ts
                cur_len = 1
        else:
            if cur_start is not None:
                runs.append((cur_start, cur_len))
            cur_start = None
            cur_len = 0
        prev_ts = ts
    if cur_start is not None:
        runs.append((cur_start, cur_len))
    return runs


def compute_ad_report(
    segment: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]],
    baseline_rows: Iterable[Mapping[str, Any]] | None = None,
    cfg: FusionConfig | None = None,
) -> dict[str, Any]:
    cfg = cfg or FusionConfig()
    start_ms = int(segment["start_ts_ms"])
    end_ms = int(segment["end_ts_ms"] if segment.get("end_ts_ms") is not None else start_ms)
    duration_s = max(0.0, (end_ms - start_ms) / 1000.0)

    by_ts_viewer: dict[tuple[int, str], Mapping[str, Any]] = {}
    for r in rows:
        ts = int(r["ts_sec"])
        w = _overlap_weight(ts, start_ms, end_ms)
        if w <= 0:
            continue
        by_ts_viewer[(ts, str(r["viewer_key"]))] = r

    ts_list = sorted({ts for (ts, _vk) in by_ts_viewer.keys()})
    viewers = sorted({vk for (_ts, vk) in by_ts_viewer.keys()})

    per_viewer: dict[str, Any] = {}
    viewer_metrics_raw: dict[str, dict[str, float]] = {}

    base_by_viewer: dict[str, list[str]] = {}
    for br in baseline_rows or []:
        ex = br.get("expression")
        if ex in EXPR_ENUM and ex != "unclear":
            base_by_viewer.setdefault(str(br["viewer_key"]), []).append(str(ex))

    for vk in viewers:
        vrows = sorted(
            [(ts, by_ts_viewer[(ts, vk)]) for ts in ts_list if (ts, vk) in by_ts_viewer],
            key=lambda x: x[0],
        )
        presence_s = 0.0
        onscreen_strict_s = 0.0
        facing_loose_s = 0.0
        phone_s = 0.0
        weighted_presence = 0.0

        phone_flags: list[tuple[int, bool]] = []
        present_flags: list[tuple[int, bool]] = []
        for ts, r in vrows:
            w = _overlap_weight(ts, start_ms, end_ms)
            p = bool(r.get("present"))
            if p:
                presence_s += w
                weighted_presence += 1.0 * w
            if p and r.get("gaze_target") == "tv":
                onscreen_strict_s += w
            if p and (bool(r.get("facing_tv_loose")) or r.get("gaze_target") in ("tv", "tv_estimated")):
                facing_loose_s += w
            is_phone = (r.get("gaze_target") == "phone" or r.get("activity") == "using_phone")
            if is_phone:
                phone_s += w
            phone_flags.append((ts, bool(is_phone)))
            present_flags.append((ts, p))

        phone_runs = [ln for (_st, ln) in _bool_runs(phone_flags) if ln >= cfg.phone_min_bins_for_pickup]
        pickup_count = len(phone_runs)

        # Leave / return: transitions preceded/followed by sustained absence runs
        true_flags = [(ts, bool(f)) for ts, f in present_flags]
        absence_runs = []
        # Compute runs of False bounded by True before (for leave) or after (for return)
        leave_count = 0
        return_count = 0
        present_vals = [f for (_t, f) in true_flags]
        i = 0
        n = len(present_vals)
        while i < n:
            if not present_vals[i]:
                j = i
                while j < n and not present_vals[j]:
                    j += 1
                run_len = j - i
                has_before_true = i > 0 and present_vals[i - 1]
                has_after_true = j < n and present_vals[j]
                if has_before_true and run_len >= cfg.leave_min_bins:
                    leave_count += 1
                    if has_after_true:
                        return_count += 1
                i = j
            else:
                i += 1
        _ = absence_runs

        # Reactions relative to baseline
        base_expr = "neutral"
        if vk in base_by_viewer and base_by_viewer[vk]:
            base_expr = Counter(base_by_viewer[vk]).most_common(1)[0][0]

        # Group reaction runs by contiguous seconds and unchanged label, then score each run
        seq_items: list[tuple[int, Mapping[str, Any], float]] = [
            (ts, r, _overlap_weight(ts, start_ms, end_ms)) for ts, r in vrows
        ]
        groups: list[list[tuple[int, Mapping[str, Any], float, str]]] = []
        cur_group: list[tuple[int, Mapping[str, Any], float, str]] = []
        for item in seq_items:
            ts, r, _w = item
            ex = str(r.get("expression", "unclear"))
            is_react = ex in EXPR_ENUM and ex != "unclear" and ex != base_expr
            if is_react:
                if cur_group and (ts != cur_group[-1][0] + 1 or ex != cur_group[0][3]):
                    groups.append(cur_group)
                    cur_group = []
                cur_group.append((ts, r, item[2], ex))
            else:
                if cur_group:
                    groups.append(cur_group)
                    cur_group = []
        if cur_group:
            groups.append(cur_group)

        reaction_events: list[dict[str, Any]] = []
        for grp in groups:
            dur = sum(g[2] for g in grp)
            if dur >= cfg.reaction_min_s:
                mean_conf = sum(float(g[1].get("confidence", 0.5)) for g in grp) / len(grp)
                st_ms = max(start_ms, grp[0][0] * 1000)
                reaction_events.append(
                    {
                        "viewer_key": vk,
                        "label": grp[0][3],
                        "start_s": round((st_ms - start_ms) / 1000.0, 3),
                        "duration_s": round(dur, 3),
                        "confidence": round(mean_conf, 4),
                        "_rank": mean_conf * dur,
                    }
                )

        reaction_events.sort(key=lambda e: (-e["_rank"], e["start_s"], e["label"]))
        clean_moments = [
            {k: v for k, v in ev.items() if k != "_rank"} for ev in reaction_events[:5]
        ]

        vlm_supported_s = 0.0
        fallback_s = 0.0
        audio_unverified_s = 0.0
        for ts, r in vrows:
            w = _overlap_weight(ts, start_ms, end_ms)
            if r.get("evidence_source") in ("vlm", "mixed"):
                vlm_supported_s += w
            else:
                fallback_s += w
            if r.get("audio_state") in ("SILENT_MUTED", "UNVERIFIED", "SWITCHING"):
                audio_unverified_s += w

        presence_pct = (presence_s / duration_s) if duration_s > 0 else 0.0
        ar_est = (onscreen_strict_s / presence_s) if presence_s > 0 else 0.0
        f_loose_rate = (facing_loose_s / presence_s) if presence_s > 0 else 0.0
        viewer_metrics_raw[vk] = {
            "presence_s": presence_s,
            "onscreen_strict_s": onscreen_strict_s,
            "facing_loose_s": facing_loose_s,
            "ge2_strict": 1.0 if onscreen_strict_s >= 2.0 else 0.0,
            "ge2_loose": 1.0 if facing_loose_s >= 2.0 else 0.0,
            "vlm_supported_s": vlm_supported_s,
            "fallback_s": fallback_s,
            "audio_unverified_s": audio_unverified_s,
            "covered_s": sum(_overlap_weight(ts, start_ms, end_ms) for ts in ts_list if (ts, vk) in by_ts_viewer),
        }

        per_viewer[vk] = {
            "presence_s": round(presence_s, 3),
            "presence_pct": round(presence_pct, 4),
            "onscreen_s_strict": round(onscreen_strict_s, 3),
            "attention_rate_est": round(ar_est, 4),
            "facing_s_loose": round(facing_loose_s, 3),
            "face_to_screen_rate_loose": round(f_loose_rate, 4),
            "phone_s": round(phone_s, 3),
            "phone_pickup_count": pickup_count,
            "leave_count": leave_count,
            "return_count": return_count,
            "baseline_expression": base_expr,
            "reaction_moments": clean_moments,
        }

    total_covered_s = sum(v["covered_s"] for v in viewer_metrics_raw.values())
    per_sec_counts = []
    co_view_s = 0.0
    for ts in ts_list:
        cnt = sum(
            1 for (t, _vk) in by_ts_viewer if t == ts and bool(by_ts_viewer[(t, _vk)].get("present"))
        )
        per_sec_counts.append(cnt)
        w = _overlap_weight(ts, start_ms, end_ms)
        if cnt >= cfg.co_viewing_min_people:
            co_view_s += w

    n_viewers = len(viewers)
    attentive_strict_share = (
        sum(v["ge2_strict"] for v in viewer_metrics_raw.values()) / n_viewers if n_viewers else 0.0
    )
    attentive_loose_share = (
        sum(v["ge2_loose"] for v in viewer_metrics_raw.values()) / n_viewers if n_viewers else 0.0
    )

    ar_rates = [v["onscreen_strict_s"] / v["presence_s"] for v in viewer_metrics_raw.values() if v["presence_s"] > 0]
    mean_ar_est = sum(ar_rates) / len(ar_rates) if ar_rates else 0.0

    vlm_cov = (sum(v["vlm_supported_s"] for v in viewer_metrics_raw.values()) / total_covered_s) if total_covered_s > 0 else 0.0
    fb_pct = (sum(v["fallback_s"] for v in viewer_metrics_raw.values()) / total_covered_s) if total_covered_s > 0 else 0.0
    audio_unv = (sum(v["audio_unverified_s"] for v in viewer_metrics_raw.values()) / total_covered_s) if total_covered_s > 0 else 0.0

    return {
        "creative_id": segment.get("creative_id"),
        "title": segment.get("title"),
        "brand": segment.get("brand"),
        "channel_id": segment.get("channel_id"),
        "start_ts_ms": start_ms,
        "end_ts_ms": end_ms,
        "duration_s": round(duration_s, 3),
        "avg_present_count": round((sum(per_sec_counts) / len(per_sec_counts)), 4) if per_sec_counts else 0.0,
        "peak_present_count": max(per_sec_counts) if per_sec_counts else 0,
        "co_viewing_rate": round(co_view_s / duration_s, 4) if duration_s > 0 else 0.0,
        "attention_rate_est": round(mean_ar_est, 4),
        "attentive_ge2s_share_strict": round(attentive_strict_share, 4),
        "attentive_ge2s_share_loose": round(attentive_loose_share, 4),
        "phone_pickup_count": sum(p["phone_pickup_count"] for p in per_viewer.values()),
        "phone_seconds_total": round(sum(p["phone_s"] for p in per_viewer.values()), 3),
        "viewers": per_viewer,
        "quality": {
            "vlm_coverage_pct": round(vlm_cov, 4),
            "geometry_fallback_pct": round(fb_pct, 4),
            "audio_unverified_pct": round(audio_unv, 4),
        },
    }
