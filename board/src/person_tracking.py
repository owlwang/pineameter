from __future__ import annotations

"""Person tracking decoupled from sampling cadence: ByteTrack adapter, stable VID identity, per-second voting.

Pure stdlib at import time (no maix top-level imports). Hardware ByteTracker (`maix.tracker.ByteTracker`)
is imported lazily only when a board backend is constructed. All internal tracker clocks are caller-supplied
monotonic timestamps (ms), never wall-clock jumps.
"""

from typing import Any, Iterable, Mapping

from .fusion import GeometrySample

__all__ = [
    "StablePersonTracker",
    "TrackingBucketBuffer",
    "create_person_tracker",
]


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


class _MaixByteTrackBackend:
    """Thin adapter over maix.tracker.ByteTracker (board-only, lazy maix import)."""

    def __init__(
        self,
        *,
        max_lost_s: float = 2.5,
        tick_interval_s: float = 0.8,
        track_thresh: float = 0.45,
        high_thresh: float = 0.5,
        match_thresh: float = 0.8,
        max_history: int = 10,
        max_lost_buff_num: int | None = None,
    ):
        from maix import tracker as maix_tracker  # type: ignore

        self._mod = maix_tracker
        n_lost = (
            int(max_lost_buff_num)
            if max_lost_buff_num is not None
            else max(2, min(120, int(round(max_lost_s / max(0.05, float(tick_interval_s))))))
        )
        # ByteTracker signature: (max_lost_buff_num, track_thresh, high_thresh, match_thresh, max_history)
        self._bt = maix_tracker.ByteTracker(
            int(n_lost), float(track_thresh), float(high_thresh), float(match_thresh), int(max_history)
        )

    def update(self, boxes: list[tuple], now_mono_ms: float) -> list[dict[str, Any]]:
        Obj = self._mod.Object
        objs = [
            Obj(int(round(float(b[0]))), int(round(float(b[1]))), int(round(float(b[2]))), int(round(float(b[3]))), 0, float(b[4]))
            for b in boxes
        ]
        raw = self._bt.update(objs) or []
        out: list[dict[str, Any]] = []
        for t in raw:
            # ByteTracker returns BOTH tracked and lost trajectories in its list; only non-lost count here.
            if bool(getattr(t, "lost", True)):
                continue
            hist = getattr(t, "history", None)
            if not hist or len(hist) == 0:
                continue
            hb = hist[len(hist) - 1]
            out.append({
                "bid": int(t.id),
                "box": (float(hb.x), float(hb.y), float(hb.w), float(hb.h)),
                "score": float(getattr(t, "score", 0.0) or 0.0),
            })
        return out


class _PythonTwoStageBackend:
    """Deterministic pure-Python two-stage IoU + constant-velocity predictor (Mac tests / non-maix fallback).

    Mirrors ByteTracker's key policy: low-confidence boxes can continue existing tracks but never spawn new IDs.
    Lifecycle is expressed in wall/monotonic seconds (max_lost_s), NOT frame counts, so tick rate never changes semantics.
    """

    def __init__(
        self,
        *,
        max_lost_s: float = 2.5,
        tick_interval_s: float = 0.8,
        track_thresh: float = 0.45,
        high_thresh: float = 0.5,
        match_thresh: float = 0.8,
        max_lost_ms: float | None = None,
        iou_min: float | None = None,
        **_unused,
    ):
        self.max_lost_ms = float(max_lost_ms if max_lost_ms is not None else max_lost_s * 1000.0)
        self.track_thresh = float(track_thresh)
        self.high_thresh = float(high_thresh)
        # map match_thresh (1 - iou distance threshold in ByteTrack convention) to IoU floor
        self.iou_min = float(iou_min if iou_min is not None else max(0.05, min(0.5, 1.0 - float(match_thresh))))
        self._next_bid = 1
        self._tracks: list[dict[str, Any]] = []

    def _predict_box(self, tr: dict[str, Any], now_ms: float) -> tuple[float, float, float, float]:
        dt_s = max(0.0, min(5.0, (now_ms - tr["last_ms"]) / 1000.0))
        x, y, w, h = tr["box"]
        return (x + tr["vx"] * dt_s, y + tr["vy"] * dt_s, w, h)

    def update(self, boxes: list[tuple], now_mono_ms: float) -> list[dict[str, Any]]:
        now = float(now_mono_ms)
        # Expire tracks that have not been seen for longer than max_lost_ms
        self._tracks = [t for t in self._tracks if (now - t["last_ms"]) <= self.max_lost_ms]
        dets = [
            (float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4]))
            for b in boxes
        ]
        matched_track_ids: set[int] = set()
        matched_det_idx: set[int] = set()

        # Stage 1: high-confidence detections (>= track_thresh) against existing tracks
        for stg_min_score in (self.track_thresh, -1.0):
            for ti, tr in enumerate(self._tracks):
                if ti in matched_track_ids:
                    continue
                pred = self._predict_box(tr, now)
                best_j = -1
                best_ov = self.iou_min
                for j, d in enumerate(dets):
                    if j in matched_det_idx:
                        continue
                    if stg_min_score >= 0 and d[4] < stg_min_score:
                        continue
                    if stg_min_score < 0 and d[4] >= self.track_thresh:
                        continue  # low-score pass only handles boxes below track_thresh
                    ov = _iou(pred, (d[0], d[1], d[2], d[3]))
                    if ov >= best_ov:
                        best_ov = ov
                        best_j = j
                if best_j >= 0:
                    d = dets[best_j]
                    dt_s = max(1e-3, (now - tr["last_ms"]) / 1000.0)
                    old_cx, old_cy = tr["box"][0] + tr["box"][2] / 2.0, tr["box"][1] + tr["box"][3] / 2.0
                    new_cx, new_cy = d[0] + d[2] / 2.0, d[1] + d[3] / 2.0
                    vx_inst, vy_inst = (new_cx - old_cx) / dt_s, (new_cy - old_cy) / dt_s
                    tr["vx"] = 0.5 * tr["vx"] + 0.5 * vx_inst if tr.get("has_v", False) else vx_inst
                    tr["vy"] = 0.5 * tr["vy"] + 0.5 * vy_inst if tr.get("has_v", False) else vy_inst
                    tr["has_v"] = True
                    tr["box"] = (d[0], d[1], d[2], d[3])
                    tr["last_ms"] = now
                    tr["score"] = d[4]
                    tr["fresh"] = True
                    matched_track_ids.add(ti)
                    matched_det_idx.add(best_j)

        # New tracks ONLY from detections meeting high_thresh
        for j, d in enumerate(dets):
            if j in matched_det_idx or d[4] < self.high_thresh:
                continue
            tr = {
                "bid": self._next_bid,
                "box": (d[0], d[1], d[2], d[3]),
                "vx": 0.0,
                "vy": 0.0,
                "has_v": False,
                "last_ms": now,
                "score": d[4],
                "fresh": True,
            }
            self._next_bid += 1
            self._tracks.append(tr)

        return [
            {"bid": int(t["bid"]), "box": tuple(t["box"]), "score": float(t["score"])}
            for t in self._tracks
            if now - t["last_ms"] < 1e-6
        ]


class StablePersonTracker:
    """Stable V1..Vn assignment over any tracking backend with quarantine before VID reuse.

    Guarantees:
    - A VID stays bound to the same backend track across brief dropouts (present_hold_s).
    - Two overlapping tracks never share a VID; output is deduplicated by VID.
    - Once a VID goes inactive, it cannot be handed to a *different* backend track until
      vid_reuse_cooldown_s has elapsed (prevents V1/V2 identity swaps when boxes resize).
    """

    def __init__(
        self,
        backend: Any = "auto",
        *,
        max_tracks: int = 6,
        present_hold_s: float = 2.0,
        vid_reuse_cooldown_s: float = 10.0,
        **backend_kw,
    ):
        self.max_tracks = max(1, int(max_tracks))
        self.present_hold_s = max(0.1, float(present_hold_s))
        self.vid_reuse_cooldown_s = max(0.0, float(vid_reuse_cooldown_s))
        self.backend_name = "custom"
        if backend in (None, "auto", "bytetrack"):
            try:
                self._backend = _MaixByteTrackBackend(**backend_kw)
                self.backend_name = "bytetrack"
            except Exception:
                if backend == "bytetrack":
                    raise
                self._backend = _PythonTwoStageBackend(**backend_kw)
                self.backend_name = "python_two_stage_fallback"
        elif backend == "python":
            self._backend = _PythonTwoStageBackend(**backend_kw)
            self.backend_name = "python_two_stage"
        else:
            self._backend = backend
            self.backend_name = type(backend).__name__

        self._bid_to_vid: dict[int, str] = {}
        self._vid_to_bid: dict[str, int] = {}
        self._vid_info: dict[str, dict[str, Any]] = {}
        self._vid_retired_ms: dict[str, float] = {}

    @staticmethod
    def _sort_key(vid: str) -> int:
        try:
            return int(str(vid)[1:])
        except Exception:
            return 999

    def update(self, boxes: Iterable[tuple], now_mono_ms: int | float) -> list[dict[str, Any]]:
        now = float(now_mono_ms)
        norm_boxes = [(float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4])) for b in boxes]
        raw = self._backend.update(norm_boxes, now) or []

        seen_bids: set[int] = set()
        matched_vids: set[str] = set()
        for item in raw:
            try:
                bid = int(item["bid"])
            except Exception:
                continue
            if bid in seen_bids:
                continue
            seen_bids.add(bid)
            box = tuple(float(v) for v in item["box"])
            score = float(item.get("score", 0.0) or 0.0)

            vid = self._bid_to_vid.get(bid)
            if vid is None:
                for k in range(1, self.max_tracks + 1):
                    cand = f"V{k}"
                    if cand in self._vid_to_bid:
                        continue  # currently owned (active or within hold)
                    retired_ms = self._vid_retired_ms.get(cand)
                    if retired_ms is not None and (now - retired_ms) < self.vid_reuse_cooldown_s * 1000.0:
                        continue  # quarantine before reusing for a new physical target
                    vid = cand
                    self._bid_to_vid[bid] = vid
                    self._vid_to_bid[vid] = bid
                    self._vid_retired_ms.pop(cand, None)
                    break
                if vid is None:
                    continue  # all VIDs occupied or quarantined -> skip instead of stealing someone's ID

            self._vid_info[vid] = {
                "box": box,
                "score": score,
                "last_match_ms": now,
                "hold_until_ms": now + self.present_hold_s * 1000.0,
            }
            matched_vids.add(vid)

        # Expire held VIDs past present_hold_s -> free backend binding, start VID reuse quarantine
        for vid in list(self._vid_info.keys()):
            info = self._vid_info[vid]
            if now > float(info["hold_until_ms"]):
                bid = self._vid_to_bid.pop(vid, None)
                if bid is not None and self._bid_to_vid.get(bid) == vid:
                    self._bid_to_vid.pop(bid, None)
                self._vid_retired_ms[vid] = now
                del self._vid_info[vid]

        # Prune very old quarantine history to bound memory
        prune_before = now - max(60000.0, self.vid_reuse_cooldown_s * 4000.0)
        for v in list(self._vid_retired_ms.keys()):
            if self._vid_retired_ms[v] < prune_before:
                del self._vid_retired_ms[v]

        out: list[dict[str, Any]] = []
        for vid in sorted(self._vid_info.keys(), key=self._sort_key):
            info = self._vid_info[vid]
            if now > float(info["hold_until_ms"]):
                continue
            out.append({
                "id": vid,
                "bt_id": self._vid_to_bid.get(vid),
                "box": tuple(info["box"]),
                "score": round(float(info["score"]), 4),
                "matched_now": vid in matched_vids,
                "last_match_mono_ms": info["last_match_ms"],
            })
        return out


def create_person_tracker(cfg: Mapping[str, Any] | None = None, backend: Any = "auto") -> StablePersonTracker:
    c = dict(cfg or {})
    bt_cfg = dict(c.get("bytetrack") or {}) if isinstance(c.get("bytetrack"), Mapping) else {}
    max_tracks = int(c.get("max_tracks", 6))
    return StablePersonTracker(
        backend=backend,
        max_tracks=max_tracks,
        present_hold_s=float(c.get("present_hold_s", 2.0)),
        vid_reuse_cooldown_s=float(c.get("vid_reuse_cooldown_s", 10.0)),
        max_lost_s=float(c.get("max_lost_s", 2.5)),
        tick_interval_s=float(c.get("tick_interval_s", 0.8)),
        track_thresh=float(bt_cfg.get("track_thresh", 0.45)),
        high_thresh=float(bt_cfg.get("high_thresh", 0.5)),
        match_thresh=float(bt_cfg.get("match_thresh", 0.8)),
        max_history=int(bt_cfg.get("max_history", 10)),
    )


class TrackingBucketBuffer:
    """Per-second geometry voting (presence/gaze) + same-second label merge + bounded cross-second carry.

    Replaces unbounded zero-order hold where a single snapshot from t=100s filled seconds 101..104.
    """

    def __init__(self, vote_ratio: float = 0.5, backfill_max_s: int = 1):
        self.vote_ratio = max(0.05, min(1.0, float(vote_ratio)))
        self.backfill_max_s = max(0, min(3, int(backfill_max_s)))
        self._bins: dict[int, dict[str, list[GeometrySample]]] = {}
        self._extras: dict[int, dict[str, dict]] = {}
        self._last_seen_sec: dict[str, int] = {}

    @staticmethod
    def _as_gsample(x: Any) -> GeometrySample | None:
        if isinstance(x, GeometrySample):
            return x
        if isinstance(x, Mapping):
            try:
                return GeometrySample(
                    viewer_key=str(x.get("viewer_key") or x.get("id")),
                    present=bool(x.get("present", True)),
                    posture=str(x.get("posture") or "unclear"),
                    head_toward_tv=(None if x.get("head_toward_tv") is None else bool(x.get("head_toward_tv"))),
                    emotion_label=(None if x.get("emotion_label") is None else str(x.get("emotion_label"))),
                    emotion_conf=float(x.get("emotion_conf") or 0.0),
                )
            except Exception:
                return None
        return None

    def record(self, ts_sec: int, samples: Iterable[Any], extra: Mapping[str, Any] | None = None) -> None:
        ts = int(ts_sec)
        bucket = self._bins.setdefault(ts, {})
        present_now: set[str] = set()
        for raw in samples or []:
            g = self._as_gsample(raw)
            if g is None:
                continue
            bucket.setdefault(g.viewer_key, []).append(g)
            if g.present:
                self._last_seen_sec[g.viewer_key] = ts
                present_now.add(g.viewer_key)
        if extra:
            eb = self._extras.setdefault(ts, {})
            for vk, e in extra.items():
                if isinstance(e, Mapping):
                    eb[str(vk)] = dict(e)

        cutoff = ts - 30
        for old in [k for k in self._bins if k < cutoff]:
            self._bins.pop(old, None)
        for old in [k for k in self._extras if k < cutoff]:
            self._extras.pop(old, None)
        for vk in list(self._last_seen_sec.keys()):
            if self._last_seen_sec[vk] < cutoff:
                del self._last_seen_sec[vk]

    def _consensus(self, ts: int, vid: str) -> GeometrySample | None:
        obs = self._bins.get(int(ts), {}).get(vid)
        if not obs:
            return None
        n = len(obs)
        n_present = sum(1 for o in obs if o.present)
        present = (n_present / float(n)) >= self.vote_ratio

        hv = [bool(o.head_toward_tv) for o in obs if o.head_toward_tv is not None]
        ht: bool | None = None
        if hv:
            n_true = sum(1 for x in hv if x)
            ht = True if (n_true / float(len(hv))) >= self.vote_ratio else False

        posture = "unclear"
        emo_lb = None
        emo_cf = 0.0
        for o in reversed(obs):
            if posture == "unclear" and o.posture and o.posture != "unclear":
                posture = str(o.posture)
            if emo_lb is None and o.emotion_label:
                emo_lb = str(o.emotion_label)
                emo_cf = float(o.emotion_conf or 0.0)
            if posture != "unclear" and emo_lb is not None:
                break

        return GeometrySample(
            viewer_key=str(vid),
            present=bool(present),
            posture=posture,
            head_toward_tv=ht,
            emotion_label=emo_lb,
            emotion_conf=round(emo_cf, 4),
        )

    def samples_for_second(self, ts_sec: int) -> list[GeometrySample]:
        ts = int(ts_sec)
        cur_vids = set(self._bins.get(ts, {}).keys())
        out: list[GeometrySample] = []
        for vid in cur_vids:
            c = self._consensus(ts, vid)
            if c is not None:
                out.append(c)

        # Bounded carry (at most backfill_max_s missing seconds, and only from confirmed-present consensus)
        if self.backfill_max_s > 0:
            for vid in list(self._last_seen_sec.keys()):
                if vid in cur_vids:
                    continue
                last_s = self._last_seen_sec.get(vid)
                if last_s is None or not (0 < ts - last_s <= self.backfill_max_s):
                    continue
                prev_c = self._consensus(last_s, vid)
                if prev_c is not None and prev_c.present:
                    out.append(prev_c)

        out.sort(key=lambda g: StablePersonTracker._sort_key(g.viewer_key))
        return out

    def extra_for_second(self, ts_sec: int) -> dict[str, dict]:
        ts = int(ts_sec)
        if ts in self._extras:
            return dict(self._extras[ts])
        for k in range(1, self.backfill_max_s + 1):
            prev = self._extras.get(ts - k)
            if prev:
                return dict(prev)
        return {}
