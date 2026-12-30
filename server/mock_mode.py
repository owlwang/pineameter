"""Mock multi-household fleet generator for Center product demonstrations and local testing.

Pure stdlib. Never used unless explicitly started via `mock` CLI action or mock_mode=True.
Every household is assigned a distinct archetype (news-morning, drama-evening, sports-fan, kids-family,
variety-happy, night-owl, daytime-phone-heavy, light-viewer) so household profile pages show clear variety.
Historical rollups, recent raw facts and live store_batch streaming all share the same archetype parameters.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import random
import secrets
import threading
import time
from typing import Any

try:
    from .analytics import HH_CH_HOUR_COLS, HH_HOUR_COLS, ROLLUP_MIN_COLS
except ImportError:
    from analytics import HH_CH_HOUR_COLS, HH_HOUR_COLS, ROLLUP_MIN_COLS

MOCK_CHANNELS: list[tuple[str, str, str]] = [
    ("cctv1", "CCTV-1 综合", "general"),
    ("cctv13", "CCTV-13 新闻", "news"),
    ("cctv5", "CCTV-5 体育", "sports"),
    ("cctv6", "CCTV-6 电影", "movie"),
    ("hunantv", "湖南卫视", "variety"),
    ("zjtv", "浙江卫视", "variety"),
    ("dongfangtv", "东方卫视", "drama"),
    ("jiangsu_tv", "江苏卫视", "drama"),
    ("kids_tv", "少儿卡通频道", "kids"),
    ("city_life", "都市生活频道", "general"),
]
CH_NAME = {c[0]: c[1] for c in MOCK_CHANNELS}
CH_GENRE = {c[0]: c[2] for c in MOCK_CHANNELS}
CH_IDS = [c[0] for c in MOCK_CHANNELS]
UNLOCKED_MOCK = "__unlocked__"

MOCK_CITIES = ["北京", "上海", "广州", "深圳", "杭州", "成都", "武汉", "西安"]
# Staggered 2-minute ad breaks every 15 minutes per channel (8 ad minutes per hour per channel)
CH_AD_OFF = {cid: (i * 5 + 2) % 14 for i, (cid, _, _) in enumerate(MOCK_CHANNELS)}


def is_ad_ts(ts: int, channel_key: str | None) -> bool:
    if not channel_key or channel_key not in CH_AD_OFF:
        return False
    off = CH_AD_OFF[channel_key]
    m = (int(ts) // 60) % 15
    return m == off or m == off + 1


def _split_weights_int(total: int, weights: list[float]) -> list[int]:
    """Exact non-negative integer allocation summing to total, proportional to weights."""
    tot = float(sum(weights))
    n = len(weights)
    if n == 0:
        return []
    if total <= 0:
        return [0] * n
    if tot <= 0:
        base = total // n
        out = [base] * n
        for i in range(total - base * n):
            out[i] += 1
        return out
    raw = [total * float(w) / tot for w in weights]
    fl = [int(math.floor(v)) for v in raw]
    rem = int(total) - sum(fl)
    order = sorted(range(n), key=lambda i: -(raw[i] - fl[i]))
    for i in range(max(0, rem)):
        fl[order[i % n]] += 1
    return fl


# 8 distinct household archetypes (probability distributions shared by history & live simulation)
ARCHETYPES: list[dict[str, Any]] = [
    {
        "key": "news_morning", "desc": "早间新闻习惯家庭",
        "ch_bias": {"cctv13": 7.5, "cctv1": 4.5, "city_life": 1.2},
        "peak_h": 7.5, "width_h": 1.2, "floor": 0.08, "peak_scale": 1.1, "blend": 0.85,
        "size_mult": 0.85, "phone_mult": 0.45, "lie_add": -0.03,
        "expr_boost": {"neutral": 1.6}, "posture_pref": "sitting",
    },
    {
        "key": "drama_evening", "desc": "晚间剧集偏好家庭",
        "ch_bias": {"dongfangtv": 6.0, "jiangsu_tv": 4.5, "cctv6": 2.8, "hunantv": 1.4},
        "peak_h": 20.5, "width_h": 1.6, "floor": 0.08, "peak_scale": 1.6, "blend": 0.85,
        "size_mult": 1.1, "phone_mult": 1.1, "lie_add": 0.08,
        "expr_boost": {}, "posture_pref": "mixed",
    },
    {
        "key": "sports_fan", "desc": "体育迷家庭",
        "ch_bias": {"cctv5": 11.0},
        "peak_h": 21.0, "width_h": 1.7, "floor": 0.07, "peak_scale": 1.65, "blend": 0.8,
        "size_mult": 1.2, "phone_mult": 0.65, "lie_add": 0.0,
        "expr_boost": {"happy": 1.7, "surprised": 1.6}, "posture_pref": "sitting",
    },
    {
        "key": "kids_family", "desc": "亲子动画时段家庭",
        "ch_bias": {"kids_tv": 12.0, "cctv1": 1.3},
        "peak_h": 18.0, "width_h": 1.0, "floor": 0.05, "peak_scale": 1.0, "blend": 0.88,
        "size_mult": 1.15, "phone_mult": 0.45, "lie_add": 0.02,
        "expr_boost": {"happy": 1.5, "surprised": 1.5}, "posture_pref": "sitting",
    },
    {
        "key": "variety_happy", "desc": "综艺娱乐开心家庭",
        "ch_bias": {"hunantv": 8.0, "zjtv": 4.5},
        "peak_h": 20.3, "width_h": 1.5, "floor": 0.07, "peak_scale": 1.55, "blend": 0.82,
        "size_mult": 1.2, "phone_mult": 0.9, "lie_add": 0.03,
        "expr_boost": {"happy": 2.2, "surprised": 1.4}, "posture_pref": "sitting",
    },
    {
        "key": "night_owl", "desc": "夜猫电影追剧家庭",
        "ch_bias": {"cctv6": 6.5, "dongfangtv": 3.0},
        "peak_h": 23.2, "width_h": 1.5, "floor": 0.04, "peak_scale": 1.1, "blend": 0.9,
        "size_mult": 0.8, "phone_mult": 0.8, "lie_add": 0.26,
        "expr_boost": {}, "posture_pref": "lying",
    },
    {
        "key": "daytime_phone", "desc": "白天客厅高手机分心家庭",
        "ch_bias": {"cctv1": 3.0, "city_life": 5.0, "cctv6": 2.5},
        "peak_h": 14.2, "width_h": 2.6, "floor": 0.08, "peak_scale": 0.75, "blend": 0.85,
        "size_mult": 1.05, "phone_mult": 2.6, "lie_add": 0.12,
        "expr_boost": {"neutral": 1.3}, "posture_pref": "mixed",
    },
    {
        "key": "light_viewer", "desc": "轻度低频收视家庭",
        "ch_bias": {"cctv1": 2.0, "cctv13": 2.0},
        "peak_h": 20.0, "width_h": 2.8, "floor": 0.04, "peak_scale": 0.55, "blend": 0.6,
        "size_mult": 0.55, "phone_mult": 1.2, "lie_add": 0.02,
        "expr_boost": {}, "posture_pref": "sitting",
    },
]


def _cg(hour_f: float, mu: float, sig: float) -> float:
    """Smooth circular Gaussian on 24h clock (continuous across midnight and hour boundaries)."""
    d = abs((hour_f - mu) % 24.0)
    d = min(d, 24.0 - d)
    return math.exp(-(d * d) / (2.0 * sig * sig))


def _hour_weights(hour_f: float) -> dict[str, float]:
    h = float(hour_f) % 24.0
    return {
        "news": 0.7 + 4.5 * _cg(h, 7.5, 0.8) + 2.2 * _cg(h, 12.2, 0.7) + 2.5 * _cg(h, 19.0, 0.35) + 1.2 * _cg(h, 22.0, 0.6),
        "general": 1.5 + 1.6 * _cg(h, 7.8, 1.2) + 1.2 * _cg(h, 12.5, 1.2) + 0.8 * _cg(h, 19.0, 0.5) + 0.6 * _cg(h, 15.0, 2.5),
        "sports": 0.5 + 1.8 * _cg(h, 12.5, 0.8) + 2.4 * _cg(h, 18.5, 1.0) + 5.2 * _cg(h, 21.4, 1.1),
        "movie": 0.8 + 1.6 * _cg(h, 15.0, 2.0) + 2.4 * _cg(h, 22.4, 1.2) + 1.2 * _cg(h, 10.5, 1.5),
        "variety": 0.8 + 1.4 * _cg(h, 13.0, 1.8) + 4.6 * _cg(h, 20.4, 1.3) + 2.2 * _cg(h, 22.0, 1.0),
        "drama": 1.0 + 1.8 * _cg(h, 10.5, 1.8) + 1.8 * _cg(h, 14.5, 2.0) + 5.2 * _cg(h, 20.4, 1.5) + 3.0 * _cg(h, 22.5, 1.1),
        "kids": 0.06 + 0.8 * _cg(h, 7.8, 0.6) + 5.8 * _cg(h, 18.0, 0.75) + 0.5 * _cg(h, 12.3, 0.5),
    }


def _channel_weights(hour_f: float) -> dict[str, float]:
    h = float(hour_f) % 24.0
    gw = _hour_weights(h)
    out: dict[str, float] = {}
    for cid, _, genre in MOCK_CHANNELS:
        w = gw.get(genre, 1.0)
        if cid == "cctv13":
            w *= (1.0 + 3.0 * _cg(h, 7.5, 0.7) + 2.2 * _cg(h, 19.0, 0.3))
        elif cid == "cctv1":
            w *= (1.0 + 2.5 * _cg(h, 19.0, 0.3) + 1.2 * _cg(h, 12.3, 0.4))
        elif cid == "hunantv":
            w *= (1.0 + 2.0 * _cg(h, 20.3, 1.1))
        elif cid == "dongfangtv":
            w *= (1.0 + 1.2 * _cg(h, 20.4, 1.2))
        elif cid == "kids_tv":
            w *= (1.0 + 1.5 * _cg(h, 18.0, 0.7))
        elif cid == "cctv5":
            w *= (1.0 + 1.8 * _cg(h, 21.3, 1.0))
        out[cid] = w
    return out


def _global_audience_per_hh(hour_f: float) -> float:
    h = float(hour_f) % 24.0
    curve = (
        0.20
        + 0.42 * _cg(h, 7.7, 1.15)
        + 0.36 * _cg(h, 12.4, 1.4)
        + 0.42 * _cg(h, 18.0, 1.3)
        + 1.65 * _cg(h, 20.4, 1.65)
        - 0.21 * _cg(h, 3.2, 1.7)
    )
    return max(0.03, curve)


def _arch_activity_per_hh(arch: dict[str, Any], hour_f: float) -> float:
    """Target concurrent viewers per household (c_target) for this archetype at hour_f (smooth)."""
    d = _circular_dist(hour_f, float(arch["peak_h"]))
    own_curve = float(arch["floor"]) + float(arch["peak_scale"]) * math.exp(-(d * d) / (2.0 * float(arch["width_h"]) ** 2))
    b = float(arch["blend"])
    val = (1.0 - b) * _global_audience_per_hh(hour_f) + b * own_curve
    val *= float(arch["size_mult"])
    return max(0.015, min(3.2, val))


def _hh_occupancy_and_people(mean_c: float) -> tuple[float, float]:
    """Algebraic split of target concurrent viewers c_target into (occupancy fraction, co-viewers when on)."""
    ct = max(0.0, float(mean_c))
    people_on = 1.5 + min(2.0, ct * 2.2)
    occ = min(0.65, ct / people_on)
    return max(0.0, occ), people_on


def expected_fleet_viewers(hour_f: float, devices: int) -> float:
    return _global_audience_per_hh(hour_f) * max(1, int(devices))


def _circular_dist(h: float, center: float) -> float:
    d = abs((h - center) % 24.0)
    return min(d, 24.0 - d)


def _arch_activity_per_hh(arch: dict[str, Any], hour_f: float) -> float:
    """Target concurrent viewers per household (c_target) for this archetype at hour_f."""
    d = _circular_dist(hour_f, float(arch["peak_h"]))
    own_curve = float(arch["floor"]) + float(arch["peak_scale"]) * math.exp(-(d * d) / (2.0 * float(arch["width_h"]) ** 2))
    b = float(arch["blend"])
    val = (1.0 - b) * _global_audience_per_hh(hour_f) + b * own_curve
    if 1.0 <= hour_f < 5.5:
        val *= 0.35
    val *= float(arch["size_mult"])
    return max(0.015, min(3.2, val))


def _hh_occupancy_and_people(mean_c: float) -> tuple[float, float]:
    """Algebraic split of target concurrent viewers c_target into (occupancy fraction, co-viewers when on).

    occ * people_on == c_target (up to safety clamp), so synthetic history and raw sessions share
    the exact same expected concurrent audience without cap-induced plateaus.
    """
    ct = max(0.0, float(mean_c))
    people_on = 1.5 + min(2.0, ct * 2.2)
    occ = min(0.65, ct / people_on)
    return max(0.0, occ), people_on


def _norm_probs(items: list[tuple[str, float]]) -> dict[str, float]:
    tot = sum(max(0.0, w) for _, w in items) or 1.0
    return {k: max(0.0, w) / tot for k, w in items}


def _pick_weighted(rng: random.Random, probs: dict[str, float], keys_order: list[str]) -> str:
    u = rng.random()
    acc = 0.0
    for k in keys_order:
        acc += probs.get(k, 0.0)
        if u <= acc:
            return k
    return keys_order[-1]


class MockFleetSimulator:
    """Creates mock households/devices with distinct archetypes plus live real store_batch streaming."""

    def __init__(
        self,
        app: Any,
        households: int = 50,
        devices: int = 60,
        hours: int = 24,
        seed: int = 42,
        live: bool = True,
        interval_s: float = 2.0,
    ):
        self.app = app
        self.households_n = max(1, min(2000, int(households)))
        self.devices_n = max(1, min(5000, int(devices)))
        self.hours = max(1, min(168, int(hours)))
        self.seed = int(seed)
        self.live = bool(live)
        self.interval_s = max(0.5, float(interval_s))
        self._rng = random.Random(self.seed)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._devices: list[dict[str, Any]] = []
        self._dev_arch: dict[str, dict[str, Any]] = {}
        self._personas: dict[tuple[str, str], dict[str, float]] = {}
        self._hh_ch: dict[str, str] = {}  # household_id -> current channel
        self._hh_ch_ttl: dict[str, float] = {}  # household current channel remaining seconds
        self._hh_on: dict[str, bool] = {}
        self._hh_until: dict[str, int] = {}
        self._hh_mem: dict[str, list[int]] = {}
        self._v_brk_until: dict[tuple[str, int], int] = {}
        self._hh_unlock_until: dict[str, int] = {}
        self._next_live_ts: int | None = None
        self._person_keys_order = ["sitting", "standing", "lying", "unclear"]
        self._expr_keys_order = ["neutral", "happy", "surprised", "sad", "frown", "unclear"]
        self._em_memo: dict[tuple[str, str, bool], dict[str, float]] = {}
        self._pp_memo: dict[tuple[str, float], dict[str, float]] = {}

    # ---------------- Shared probabilistic model (history + live use identical functions) ----------------

    def _mean_concurrent_for_device(self, dev: dict[str, Any], hour_f: float) -> float:
        arch = self._dev_arch[dev["device_id"]]
        return _arch_activity_per_hh(arch, hour_f) * float(dev["size_factor"])

    def _channel_probs_for(self, dev: dict[str, Any], hour_f: float, prev_cid: str | None = None, ts: int | None = None) -> dict[str, float]:
        arch = self._dev_arch[dev["device_id"]]
        base_cw = _channel_weights(hour_f)
        cb = arch["ch_bias"]
        items = []
        for cid in CH_IDS:
            w = base_cw[cid] * float(cb.get(cid, 1.0))
            if prev_cid == cid:
                w *= 1.3
            if ts is not None and is_ad_ts(ts, cid):
                w *= 0.25  # viewers avoid switching into channels currently in an ad break
            items.append((cid, w))
        return _norm_probs(items)

    def _posture_probs(self, arch: dict[str, Any], hour_f: float) -> dict[str, float]:
        ck = (arch["key"], round(float(hour_f), 1))
        if ck in self._pp_memo:
            return self._pp_memo[ck]
        lying = 0.09 + (0.08 if hour_f >= 21.5 or hour_f < 7.0 else 0.0) + float(arch["lie_add"])
        lying = max(0.01, min(0.6, lying))
        sitting = max(0.2, 0.96 - lying - 0.035)
        standing = 0.035
        other = max(0.005, 1.0 - lying - sitting - standing)
        out_d = {"sitting": sitting, "standing": standing, "lying": lying, "unclear": other}
        self._pp_memo[(arch["key"], round(float(hour_f), 1))] = out_d
        return out_d

    def _expr_probs(self, arch: dict[str, Any], genre: str, is_ad: bool = False) -> dict[str, float]:
        mk = (arch["key"], genre, bool(is_ad))
        if mk in self._em_memo:
            return self._em_memo[mk]
        if genre == "variety":
            base = {"happy": 0.42, "surprised": 0.15, "neutral": 0.32, "frown": 0.04, "sad": 0.03, "unclear": 0.04}
        elif genre == "sports":
            base = {"happy": 0.30, "surprised": 0.21, "neutral": 0.36, "frown": 0.06, "sad": 0.04, "unclear": 0.03}
        elif genre == "kids":
            base = {"happy": 0.38, "surprised": 0.18, "neutral": 0.34, "frown": 0.03, "sad": 0.03, "unclear": 0.04}
        elif genre in ("drama", "movie"):
            base = {"neutral": 0.45, "happy": 0.14, "sad": 0.20, "surprised": 0.08, "frown": 0.09, "unclear": 0.04}
        else:
            base = {"neutral": 0.74, "happy": 0.08, "surprised": 0.03, "sad": 0.09, "frown": 0.03, "unclear": 0.03}
        boost = arch.get("expr_boost") or {}
        items = []
        for k in base:
            mult = float(boost.get(k, 1.0))
            if is_ad:
                if k in ("happy", "surprised"):
                    mult *= 0.45
                elif k == "neutral":
                    mult *= 1.35
            items.append((k, base[k] * mult))
        out_e = _norm_probs(items)
        self._em_memo[mk] = out_e
        return out_e

    def _draw_viewer_row(self, dev: dict[str, Any], ts: int, vi: int, ch_field: str | None, hour_f: float, is_ad: bool = False) -> dict[str, Any]:
        arch = self._dev_arch[dev["device_id"]]
        key = (dev["device_id"], f"V{vi}")
        posture = _pick_weighted(self._rng, self._posture_probs(arch, hour_f), self._person_keys_order)
        cid_for_genre = ch_field if ch_field in CH_GENRE else "cctv1"
        expr = _pick_weighted(self._rng, self._expr_probs(arch, CH_GENRE[cid_for_genre], is_ad=is_ad), self._expr_keys_order)

        ph_p = max(0.03, min(0.68, 0.16 * float(arch["phone_mult"]) + (0.16 if is_ad else 0.0)))
        away_p = 0.14 if is_ad else 0.08
        r = self._rng.random()
        if r < ph_p:
            gaze, facing = "phone", 0
        elif r < ph_p + away_p:
            gaze, facing = "away", 0
        elif r < ph_p + away_p + (0.30 if is_ad else 0.53):
            gaze, facing = "tv", 1
        elif r < ph_p + away_p + (0.30 if is_ad else 0.53) + (0.24 if is_ad else 0.32):
            gaze, facing = "tv_estimated", 1
        else:
            gaze, facing = "unclear", 0

        dist = round(float(self._personas[key]["dist_base"]) + self._rng.uniform(-0.2, 0.2), 2)
        return {
            "session_id": dev["session_id"],
            "ts_sec": int(ts),
            "viewer_key": f"V{vi}",
            "present": 1,
            "posture": posture,
            "facing_tv": facing,
            "gaze_target": gaze,
            "activity": "using_phone" if gaze == "phone" else "watching_tv",
            "expression": expr,
            "confidence": round(self._rng.uniform(0.55, 0.95), 3),
            "evidence_source": "mock_simulator",
            "channel_id": ch_field,
            "content_type": ("local_sound_active" if ch_field is None else ("ad" if is_ad else "program")),
            "creative_id": f"mock_ad_{(int(ts) // 120) % 8}" if is_ad else None,
            "audio_state": "SOUND_ON",
            "provisional": 0,
            "member_label": None,
            "distance_m": dist,
            "sound_activity": "环境有声",
        }

    def _pick_active_members(self, did: str, people_on: float) -> list[int]:
        k = max(1, min(4, int(round(people_on / 0.93 * self._rng.uniform(0.85, 1.15)))))
        cands = []
        for vi in range(1, 5):
            prop = float(self._personas[(did, f"V{vi}")]["pres_prop"])
            cands.append((self._rng.random() ** (1.0 / max(0.1, prop)), vi))
        cands.sort(reverse=True)
        return sorted(vi for _, vi in cands[:k])

    def _absent_row(self, dev: dict[str, Any], ts: int, vi: int, hour_f: float) -> dict[str, Any]:
        row = self._draw_viewer_row(dev, ts, vi, None, hour_f, is_ad=False)
        row.update({
            "present": 0,
            "facing_tv": 0,
            "gaze_target": "away",
            "posture": "unclear",
            "expression": "unclear",
            "activity": "other",
            "channel_id": None,
            "content_type": "silent",
            "creative_id": None,
            "audio_state": "SILENT",
            "distance_m": None,
        })
        return row

    def _step_household_state(self, hid: str, did0: str, ts: int, hour_f: float) -> None:
        """Per-second two-state Markov chain with exact stationary occupancy occ_l (no duration-cap distortion)."""
        dev0 = self._dev_by_id.get(did0) or self._devices[0]
        mean_c = self._mean_concurrent_for_device(dev0, hour_f)
        occ_l, people_on_l = _hh_occupancy_and_people(mean_c)
        occ_l = max(0.01, min(0.85, occ_l))

        on_mean = 2700.0 if (18.5 <= hour_f < 23.0) else (1500.0 if hour_f < 6.0 else 2100.0)
        p_on_off = 1.0 / on_mean
        p_off_on = (occ_l / max(0.01, 1.0 - occ_l)) * p_on_off

        if hid not in self._hh_on:
            # Stationary initial distribution so raw window starts in equilibrium with synthetic history
            self._hh_on[hid] = (self._rng.random() < occ_l)
            if self._hh_on[hid]:
                self._hh_mem[hid] = self._pick_active_members(did0, people_on_l)
            else:
                self._hh_mem[hid] = []
            self._hh_until[hid] = ts + 1
            return

        if self._hh_on[hid]:
            if self._rng.random() < p_on_off:
                self._hh_on[hid] = False
                self._hh_mem[hid] = []
        else:
            if self._rng.random() < p_off_on:
                self._hh_on[hid] = True
                self._hh_mem[hid] = self._pick_active_members(did0, people_on_l)
                for vi in range(1, 5):
                    self._v_brk_until[(did0, vi)] = 0
        self._hh_until[hid] = ts + 1

    def _gen_seconds_rows(self, start_s: int, span_s: int) -> dict[str, list[dict[str, Any]]]:
        """Session-based physical viewing model matching real board viewer_seconds semantics (present 0/1 rows)."""

        out: dict[str, list[dict[str, Any]]] = {d["device_id"]: [] for d in self._devices}
        min_on_hh = max(1, int(round(self.households_n * 0.04)))

        for ts in range(start_s, start_s + span_s):
            lt = time.localtime(ts)
            hour_f = lt.tm_hour + lt.tm_min / 60.0

            # Step 1: advance household session states once per household per second
            for hid in self._hh_ids:
                self._step_household_state(hid, self._hh_dev0[hid], ts, hour_f)

            # Enforce minimum active panel baseline (avoid whole-panel blackout minutes in small mock fleets)
            on_hhs = [h for h in self._hh_ids if self._hh_on.get(h)]
            if len(on_hhs) < min_on_hh:
                need = min_on_hh - len(on_hhs)
                off_sorted = sorted([h for h in self._hh_ids if not self._hh_on.get(h)], key=lambda h: int(self._hh_until.get(h, 0)))
                for h in off_sorted[:need]:
                    self._hh_on[h] = True
                    self._hh_until[h] = ts + self._rng.randint(900, 2400)
                    self._hh_mem[h] = self._pick_active_members(self._hh_dev0[h], 1.6)
                    self._v_brk_until[(self._hh_dev0[h], self._hh_mem[h][0])] = 0

            # Step 2: emit viewer rows per device for current session state
            for di, dev in enumerate(self._devices):
                did = dev["device_id"]
                hid = dev["household_id"]
                if not self._hh_on.get(hid, False):
                    if (ts + di) % 5 == 0:
                        out[did].append(self._absent_row(dev, ts, 1, hour_f))
                    continue

                cur = self._hh_ch.get(hid)
                in_ad_cur = cur is not None and is_ad_ts(ts, cur)
                decay = 5.0 if in_ad_cur else 1.0
                self._hh_ch_ttl[hid] = float(self._hh_ch_ttl.get(hid, 0.0)) - decay
                if cur is None or self._hh_ch_ttl[hid] <= 0:
                    cp = self._channel_probs_for(dev, hour_f, cur, ts=ts)
                    cur = _pick_weighted(self._rng, cp, CH_IDS)
                    self._hh_ch[hid] = cur
                    g = CH_GENRE[cur]
                    base_dwell = {"news": 900, "general": 1000, "sports": 2200, "movie": 2000, "variety": 1200, "drama": 1800, "kids": 1100}.get(g, 1200)
                    self._hh_ch_ttl[hid] = max(90.0, base_dwell * self._rng.uniform(0.5, 1.4))

                if ts < int(self._hh_unlock_until.get(hid, 0)):
                    ch_field = None
                else:
                    if self._rng.random() < 0.00035:
                        self._hh_unlock_until[hid] = ts + self._rng.randint(15, 45)
                        ch_field = None
                    else:
                        ch_field = cur
                ad_now = is_ad_ts(ts, ch_field)
                active_vis = list(self._hh_mem.get(hid) or [1])
                # Ensure at least one active viewer not simultaneously on a brief break in an ON household
                if active_vis and all(ts < int(self._v_brk_until.get((did, vi), 0)) for vi in active_vis):
                    self._v_brk_until[(did, active_vis[0])] = 0

                for vi in active_vis:
                    key = (did, vi)
                    brk_until = int(self._v_brk_until.get(key, 0))
                    if ts < brk_until:
                        if (ts + di + vi) % 5 == 0:
                            out[did].append(self._absent_row(dev, ts, vi, hour_f))
                        continue
                    p_brk = 1.0 / (420.0 if ad_now else 700.0)
                    if self._rng.random() < p_brk:
                        self._v_brk_until[key] = ts + self._rng.randint(12, 70)
                        if active_vis and all(ts < int(self._v_brk_until.get((did, v2), 0)) for v2 in active_vis):
                            # Roll back break on first viewer so household retains >=1 present viewer
                            self._v_brk_until[key] = 0
                        else:
                            continue
                    out[did].append(self._draw_viewer_row(dev, ts, vi, ch_field, hour_f, is_ad=ad_now))
        return out

    def _store_rows_via_api(self, rows_by_dev: dict[str, list[dict[str, Any]]]) -> None:
        for d in self._devices:
            rows = rows_by_dev.get(d["device_id"]) or []
            for i in range(0, len(rows), 400):
                chunk = rows[i:i + 400]
                payload = {
                    "batch_id": f"b_mock_{int(time.time()*1000)}_{secrets.token_hex(4)}",
                    "device_id": d["device_id"],
                    "tables": {"viewer_seconds": chunk},
                }
                body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), compresslevel=3)
                try:
                    self.app.store_batch({"device_id": d["device_id"], "household_id": d["household_id"]}, body, "gzip")
                except Exception:
                    pass

    # ---------------- Lifecycle ----------------

    def start(self) -> None:
        self._setup_entities_and_history()
        if self.live:
            self._thread = threading.Thread(target=self._live_loop, name="center-mock-fleet", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None

    def _setup_entities_and_history(self) -> None:
        t_now_ms = int(time.time() * 1000)
        now_s = int(time.time())
        hh_ids = [f"hh_mock_{i:04d}" for i in range(1, self.households_n + 1)]

        # Assign archetypes per HOUSEHOLD (round-robin through 8 archetypes for balanced variety)
        hh_arch_map = {hid: ARCHETYPES[i % len(ARCHETYPES)] for i, hid in enumerate(hh_ids)}
        hh_city_map = {hid: MOCK_CITIES[(i * 5 + 1) % len(MOCK_CITIES)] for i, hid in enumerate(hh_ids)}
        hh_members_map = {}
        for i, hid in enumerate(hh_ids):
            sm = float(hh_arch_map[hid]["size_mult"])
            base_n = 4 if sm >= 1.15 else (2 if sm <= 0.85 else 3)
            n_mem = max(1, min(5, base_n + (1 if (i % 7 == 0 and base_n < 4) else 0)))
            hh_members_map[hid] = [f"成员{j + 1}" for j in range(n_mem)]

        devs = []
        for i in range(1, self.devices_n + 1):
            did = f"dev_mock_{i:05d}"
            hh = hh_ids[(i - 1) % self.households_n]
            secret = f"mock_secret_{self.seed}_{i:05d}_abcdefgh"
            devs.append({
                "device_id": did,
                "household_id": hh,
                "device_uid": f"MOCK-SN-{i:06d}",
                "secret": secret,
                "secret_hash": hashlib.sha256(secret.encode()).hexdigest(),
                "session_id": f"sess_mock_{i:05d}",
                "size_factor": self._rng.uniform(0.85, 1.15),
            })
        self._devices = devs
        self._dev_by_id = {d['device_id']: d for d in devs}
        self._hh_ids = []
        self._hh_dev0 = {}
        for d in devs:
            h = d['household_id']
            if h not in self._hh_dev0:
                self._hh_ids.append(h)
                self._hh_dev0[h] = d['device_id']
        self._dev_arch = {d["device_id"]: hh_arch_map[d["household_id"]] for d in devs}
        for d in devs:
            for vi in range(1, 5):
                self._personas[(d["device_id"], f"V{vi}")] = {
                    "pres_prop": self._rng.uniform(0.3, 1.0),
                    "dist_base": self._rng.uniform(1.6, 3.4),
                }

        def _init_tx(conn):
            for hid in hh_ids:
                conn.execute(
                    "INSERT INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET location=excluded.location, members_json=excluded.members_json",
                    (hid, "模拟家庭-" + hid[-4:], hh_city_map[hid], "MOCK 模拟家庭", json.dumps(hh_members_map[hid], ensure_ascii=False), t_now_ms, t_now_ms),
                )
            for i, d in enumerate(devs):
                last_seen = t_now_ms - (15_000 if i % 20 < 17 else (300_000 if i % 20 < 19 else 7_200_000))
                conn.execute(
                    "INSERT OR IGNORE INTO devices(device_id,household_id,device_uid,secret_hash,app_version,firmware,created_at_ms,last_seen_ms,last_ip,last_stats_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (d["device_id"], d["household_id"], d["device_uid"], d["secret_hash"], "0.1.0-mock", "maixcam2-mock", t_now_ms - 86_400_000, last_seen, "10.99.0." + str((i % 250) + 2), '{"mock": true}'),
                )
            for cid, cname, genre in MOCK_CHANNELS:
                conn.execute(
                    "INSERT INTO channel_catalog(channel_key,channel_name,genre,updated_at_ms) VALUES (?,?,?,?) "
                    "ON CONFLICT(channel_key) DO UPDATE SET channel_name=excluded.channel_name, genre=excluded.genre, updated_at_ms=excluded.updated_at_ms",
                    (cid, cname, genre, t_now_ms),
                )
            return True

        self.app._submit_write(_init_tx)

        # Raw fact window aligned to whole hour boundary (contiguous with synthetic rollup history, zero overlap/gap)
        raw_start_s = ((now_s - 60 * 60) // 60) * 60
        hist_hours = max(int(self.hours), 48)
        hist_start_min = ((now_s - hist_hours * 3600) // 60) * 60
        self._seed_unified_history(hist_start_min, raw_start_s)
        self._seed_raw_facts(now_s, raw_start_s)

        # Initialize cursors to raw_start boundary: refresh clamped to first_fact bucket = raw_start_s so synthetic history untouched
        def _cursors_tx(conn):
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', ?)", (int(raw_start_s),))
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_hh_rollup_hour_done', ?)", (int(raw_start_s),))
            return True

        self.app._submit_write(_cursors_tx)
        self.app.analytics.refresh_rollups()

    def _seed_unified_history(self, start_min: int, raw_start_s: int) -> None:
        """Write household & minute rollups for minutes/hours < raw_start_s using the shared archetype model (vectorized per hour)."""
        rng = random.Random(self.seed + 991)
        start_hour = (start_min // 3600) * 3600

        # Fleet-average distributions precomputed once (exact per-household values still written to hh rollups)
        all_chs = CH_IDS + [UNLOCKED_MOCK]
        n_ch = len(all_chs)
        dev_weights_by_arch: dict[str, int] = {}
        for d in self._devices:
            k = self._dev_arch[d["device_id"]]["key"]
            dev_weights_by_arch[k] = dev_weights_by_arch.get(k, 0) + 1
        tot_dw = float(sum(dev_weights_by_arch.values()) or 1)
        arch_by_key = {a["key"]: a for a in ARCHETYPES}

        fleet_pp = {"sitting": 0.0, "standing": 0.0, "lying": 0.0, "unclear": 0.0}
        fleet_face_ratio = 0.0
        fleet_ph_ratio = 0.0
        for ak, w in dev_weights_by_arch.items():
            frac = w / tot_dw
            a = arch_by_key[ak]
            for pk, pv in self._posture_probs(a, 20.0).items():
                fleet_pp[pk] += pv * frac
            fleet_face_ratio += 0.62 * frac
            fleet_ph_ratio += min(0.5, 0.16 * float(a["phone_mult"])) * frac

        fleet_em: dict[tuple[int, bool], list[float]] = {}
        e_keys = ["neutral", "happy", "surprised", "sad", "frown", "unclear"]
        for ci, cid in enumerate(all_chs):
            g = CH_GENRE.get(cid, "general")
            for m_ad in (False, True):
                wv = [0.0] * len(e_keys)
                for ak, w in dev_weights_by_arch.items():
                    frac = w / tot_dw
                    em = self._expr_probs(arch_by_key[ak], g, is_ad=m_ad)
                    for ei, ek in enumerate(e_keys):
                        wv[ei] += em[ek] * frac
                fleet_em[(ci, m_ad)] = wv

        hh_hour_rows: list[tuple] = []
        hh_ch_rows: list[tuple] = []
        min_rows: list[tuple] = []

        for hour_ts in range(start_hour, raw_start_s, 3600):
            if hour_ts >= raw_start_s:
                break
            hour_f_mid = time.localtime(hour_ts + 1800).tm_hour + 0.5

            # Precompute continuous per-minute channel probabilities & ad flags for this hour
            adflag_by_ci: list[list[bool]] = [[False] * 60 for _ in range(n_ch)]
            hf_m_list: list[float] = []
            base_cw_m: list[dict[str, float]] = []
            for m in range(60):
                m_ts = hour_ts + m * 60
                lt_m = time.localtime(m_ts)
                hf_m = lt_m.tm_hour + lt_m.tm_min / 60.0
                hf_m_list.append(hf_m)
                base_cw_m.append(_channel_weights(hf_m))
                for ci, cid in enumerate(all_chs):
                    adflag_by_ci[ci][m] = bool(cid != UNLOCKED_MOCK and is_ad_ts(m_ts, cid))

            # Joint (channel, minute) weights per archetype WITHOUT minute-sum normalization:
            # total weight of minute m equals intensity I(hf_m), so minute totals follow smooth curve (no flat hourly plateaus).
            cell_w_by_arch: dict[str, list[float]] = {}
            inten_by_arch: dict[str, list[float]] = {}
            for ak, a_dict in arch_by_key.items():
                cb = a_dict["ch_bias"]
                flat_w: list[float] = []
                inten_list: list[float] = [_arch_activity_per_hh(a_dict, hf) for hf in hf_m_list]
                inten_list = [max(0.005, v) for v in inten_list]
                ch_m = [[0.0] * 60 for _ in range(n_ch)]
                for m in range(60):
                    hf_m = hf_m_list[m]
                    inten_m = max(0.005, _arch_activity_per_hh(a_dict, hf_m))
                    cw = base_cw_m[m]
                    raw = [cw[cid] * float(cb.get(cid, 1.0)) for cid in CH_IDS]
                    s_raw = sum(raw) or 1.0
                    probs = [(v / s_raw) * 0.985 for v in raw]
                    probs.append(0.015)
                    for ci in range(n_ch):
                        ad_factor = 0.55 if adflag_by_ci[ci][m] else 1.0
                        ch_m[ci][m] = inten_m * probs[ci] * ad_factor
                for ci in range(n_ch):
                    flat_w.extend(ch_m[ci])
                cell_w_by_arch[ak] = flat_w
                inten_by_arch[ak] = inten_list

            min_vps = [[0] * 60 for _ in range(n_ch)]
            hh_ch_acc: dict[tuple[str, str], int] = {}

            for d in self._devices:
                did = d["device_id"]
                hid = d["household_id"]
                arch = self._dev_arch[did]
                mean_c = self._mean_concurrent_for_device(d, hour_f_mid)

                occ, people_on = _hh_occupancy_and_people(mean_c)
                act_s = max(0, min(3600, int(3600.0 * occ * rng.uniform(0.9, 1.1))))
                if act_s <= 0:
                    continue
                # Hour total person-seconds integrates continuous minute intensity I(hf_m) (integral-consistent with spread weights)
                pps_int = sum(inten_by_arch[arch["key"]]) * 60.0 * float(d["size_factor"])
                pps = max(act_s, int(round(pps_int * rng.uniform(0.96, 1.04))))

                # Joint exact allocation of hour pps across (channel, minute) cells -> smooth curves, zero hour-boundary steps
                alloc_flat = _split_weights_int(pps, cell_w_by_arch[arch["key"]])
                ch_floor = {}
                for ci in range(n_ch):
                    seg = alloc_flat[ci * 60:(ci + 1) * 60]
                    s_seg = sum(seg)
                    if ci < len(CH_IDS):
                        ch_floor[all_chs[ci]] = s_seg
                    grid_row = min_vps[ci]
                    for m in range(60):
                        grid_row[m] += seg[m]
                unlocked_vps = alloc_flat[len(CH_IDS) * 60:(len(CH_IDS) + 1) * 60]
                unlocked_vps_sum = sum(unlocked_vps)
                unlocked_vps = unlocked_vps_sum

                face_s = int(pps * 0.62)
                phone_s = int(pps * min(0.5, 0.16 * float(arch["phone_mult"])))
                pp_map = self._posture_probs(arch, hour_f_mid)
                sitting = int(pps * pp_map["sitting"])
                standing = int(pps * pp_map["standing"])
                lying = int(pps * pp_map["lying"])
                post_o = max(0, pps - sitting - standing - lying)

                ex_agg = {k: 0.0 for k in self._expr_keys_order}
                for cid in CH_IDS:
                    em = self._expr_probs(arch, CH_GENRE[cid])
                    for k in self._expr_keys_order:
                        ex_agg[k] += ch_floor[cid] * em[k]
                avg_em = self._expr_probs(arch, "general")
                for k in self._expr_keys_order:
                    ex_agg[k] += unlocked_vps * avg_em[k]
                e_vals = {k: int(ex_agg[k]) for k in self._expr_keys_order}
                e_vals["neutral"] = max(0, e_vals["neutral"] + (pps - sum(e_vals.values())))
                happy, neu, sur, sad, frw, expr_o = (e_vals[k] for k in ("happy", "neutral", "surprised", "sad", "frown", "unclear"))

                d_cnt = int(pps * 0.95)
                d_sum = round(d_cnt * float(self._personas[(did, "V1")]["dist_base"]), 1)
                top_cid = max(CH_IDS, key=lambda c: ch_floor[c]) if pps > 0 else ""

                hh_hour_rows.append((
                    hid, hour_ts, pps, act_s, face_s, phone_s, d_sum, d_cnt,
                    sitting, standing, lying, post_o, happy, neu, sur, sad, frw, expr_o, top_cid,
                ))
                for cid in CH_IDS:
                    vc = ch_floor[cid]
                    if vc > 0:
                        hh_ch_rows.append((hid, hour_ts, cid, vc, act_s))


            # Emit one minute rollup row per (minute, channel) per hour
            for ci in range(n_ch):
                cid = all_chs[ci]
                grid_row = min_vps[ci]
                adf_row = adflag_by_ci[ci]
                em_base_w = fleet_em[(ci, False)]
                em_ad_w = fleet_em[(ci, True)]
                for m in range(60):
                    vm = int(grid_row[m])
                    if vm <= 0:
                        continue
                    m_ts = hour_ts + m * 60
                    m_ad = adf_row[m]
                    face_m = max(0, min(vm, int(round(vm * fleet_face_ratio))))
                    ph_m = max(0, min(vm, int(round(vm * fleet_ph_ratio * (1.8 if m_ad else 1.0)))))
                    gtv_m = max(0, min(vm, int(round(vm * (0.30 if m_ad else 0.54)))))
                    sit_m = max(0, min(vm, int(round(vm * fleet_pp["sitting"]))))
                    std_m = max(0, min(vm - sit_m, int(round(vm * fleet_pp["standing"]))))
                    lie_m = max(0, min(vm - sit_m - std_m, int(round(vm * fleet_pp["lying"]))))
                    po_m = vm - sit_m - std_m - lie_m
                    e_alloc = _split_weights_int(vm, em_ad_w if m_ad else em_base_w)
                    avg_p = vm / 60.0
                    vps = vm
                    min_rows.append((
                        m_ts, cid, vps, face_m, gtv_m, ph_m,
                        round(vm * 0.95 * 2.5, 2), int(round(vm * 0.95)),
                        sit_m, std_m, lie_m, po_m,
                        e_alloc[1], e_alloc[0], e_alloc[2], e_alloc[3], e_alloc[4], e_alloc[5],
                        max(1, min(self.devices_n * 2, int(round(avg_p * 1.3)))),
                        max(1, min(self.households_n, int(round(avg_p / 2.0 + 0.2)))),
                        max(1, min(self.devices_n, int(round(avg_p / 1.7 + 0.2)))),
                        round(max(1.0, avg_p) * 1.15, 1),
                        vm if m_ad else 0, 0 if m_ad else vm,
                        gtv_m if m_ad else 0, 0 if m_ad else gtv_m,
                    ))

        def _tx(conn):
            for i in range(0, len(hh_hour_rows), 4000):
                conn.executemany(f"INSERT OR REPLACE INTO rollup_hh_hour ({','.join(HH_HOUR_COLS)}) VALUES ({','.join(['?']*19)})", hh_hour_rows[i:i+4000])
            for i in range(0, len(hh_ch_rows), 5000):
                conn.executemany(f"INSERT OR REPLACE INTO rollup_hh_channel_hour ({','.join(HH_CH_HOUR_COLS)}) VALUES (?,?,?,?,?)", hh_ch_rows[i:i+5000])
            for i in range(0, len(min_rows), 4000):
                conn.executemany(f"INSERT OR REPLACE INTO rollup_minute_channel ({','.join(ROLLUP_MIN_COLS)}) VALUES ({','.join(['?']*len(ROLLUP_MIN_COLS))})", min_rows[i:i+4000])
            return True

        self.app._submit_write(_tx)

    def _seed_raw_facts(self, now_s: int, raw_start_s: int) -> None:
        # Initialize household channel & session state before generating contiguous raw window
        self._hh_ch = {}
        self._hh_ch_ttl = {}
        self._hh_on = {}
        self._hh_until = {}
        self._hh_mem = {}
        self._v_brk_until = {}
        self._hh_unlock_until = {}
        span = max(60, now_s - raw_start_s)
        rows_by_dev = self._gen_seconds_rows(raw_start_s, span)
        fact_cols = "device_id,session_id,ts_sec,viewer_key,household_id,channel_key,content_type,present,facing_tv,posture,gaze_target,expression,member_label,distance_m"

        cut_ts = int(now_s) - 120
        last120_rows: dict[str, list[dict[str, Any]]] = {}
        batch_inserts: list[tuple] = []
        for d in self._devices:
            did, hid = d["device_id"], d["household_id"]
            rlist = rows_by_dev.pop(did, [])
            tail_rows = [r for r in rlist if int(r["ts_sec"]) >= cut_ts]
            if not tail_rows and rlist:
                # Guarantee non-empty store_batch coverage even for tiny mock fleets in a quiet hour
                tail_rows = rlist[-min(len(rlist), 400):]
            last120_rows[did] = tail_rows
            local_tuples = tuple(
                (
                    did, r["session_id"], int(r["ts_sec"]), r["viewer_key"], hid, (r["channel_id"] or UNLOCKED_MOCK),
                    r["content_type"], int(r["present"]), int(r["facing_tv"]),
                    r["posture"], r["gaze_target"], r["expression"], None, r["distance_m"],
                )
                for r in rlist
            )
            batch_inserts.append(local_tuples)

        def _bulk_tx(conn):
            total_n = 0
            for tup_list in batch_inserts:
                for i in range(0, len(tup_list), 10000):
                    chunk = tup_list[i:i + 10000]
                    conn.executemany(f"INSERT OR REPLACE INTO fact_viewer_second ({fact_cols}) VALUES ({','.join(['?']*14)})", chunk)
                    total_n += len(chunk)
            return total_n

        self.app._submit_write(_bulk_tx)
        self._store_rows_via_api(last120_rows)
        t_ms = int(time.time() * 1000)
        def _seen_init(conn):
            for i, d in enumerate(self._devices):
                if i % 20 < 17:
                    conn.execute("UPDATE devices SET last_seen_ms=? WHERE device_id=?", (t_ms, d["device_id"]))
            return True
        self.app._submit_write(_seen_init)
        self._next_live_ts = int(now_s)

    def _send_live_seconds(self, now_s: int, span_s: int = 2) -> None:
        end_ts = int(now_s) + 1
        start_ts = int(self._next_live_ts) if self._next_live_ts is not None else end_ts - max(1, int(round(span_s)))
        if end_ts <= start_ts:
            return
        rows_by_dev = self._gen_seconds_rows(start_ts, end_ts - start_ts)
        self._next_live_ts = end_ts
        self._store_rows_via_api(rows_by_dev)

        def _seen_tx(conn):
            t_ms = int(time.time() * 1000)
            for i, d in enumerate(self._devices):
                if i % 20 < 17:
                    conn.execute("UPDATE devices SET last_seen_ms=? WHERE device_id=?", (t_ms, d["device_id"]))
            return True

        try:
            self.app._submit_write(_seen_tx)
        except Exception:
            pass

    def _live_loop(self) -> None:
        tick = 0
        while not self._stop.wait(self.interval_s):
            try:
                now_s = int(time.time())
                tick += 1
                self._send_live_seconds(now_s, max(1, int(round(self.interval_s))))
                if tick % 15 == 0:
                    seg_rows = []
                    for idx, d in enumerate(self._devices[::4]):
                        hid = d["household_id"]
                        cid = self._hh_ch.get(hid) or "cctv1"
                        seg_end_s = now_s - 20
                        ad_seg = is_ad_ts(seg_end_s, cid)
                        end_ms = seg_end_s * 1000
                        start_ms = end_ms - 30_000
                        seg_rows.append({
                            "segment_id": f"seg_mock_{int(end_ms)}_{d['device_id'][-5:]}",
                            "session_id": d["session_id"],
                            "channel_id": cid,
                            "channel_name": CH_NAME.get(cid, cid),
                            "genre": CH_GENRE.get(cid, "general"),
                            "content_type": "ad" if ad_seg else "program",
                            "creative_id": f"mock_ad_{(seg_end_s // 120) % 8}" if ad_seg else None,
                            "title": "模拟广告片段" if ad_seg else f"模拟节目片段 · {CH_NAME.get(cid, cid)}",
                            "brand": "示例品牌" if ad_seg else None,
                            "start_ts_ms": start_ms,
                            "end_ts_ms": end_ms,
                            "end_reason": "ad_end" if ad_seg else "segment_end",
                            "score": 0.92,
                            "source": "mock_simulator",
                        })
                    payload = {
                        "batch_id": f"b_mseg_{int(time.time()*1000)}_{secrets.token_hex(4)}",
                        "device_id": self._devices[0]["device_id"],
                        "tables": {"playback_segments": seg_rows[:100]},
                    }
                    body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                    try:
                        self.app.store_batch({"device_id": self._devices[0]["device_id"], "household_id": self._devices[0]["household_id"]}, body, "gzip")
                    except Exception:
                        pass
            except Exception:
                continue


