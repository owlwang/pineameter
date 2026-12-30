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


# 8 distinct household archetypes (probability distributions shared by history & live simulation)
ARCHETYPES: list[dict[str, Any]] = [
    {
        "key": "news_morning", "desc": "早间新闻习惯家庭",
        "ch_bias": {"cctv13": 7.5, "cctv1": 4.5, "city_life": 1.2},
        "peak_h": 7.8, "width_h": 1.5, "floor": 0.12, "peak_scale": 2.0, "blend": 0.85,
        "size_mult": 0.85, "phone_mult": 0.45, "lie_add": -0.03,
        "expr_boost": {"neutral": 1.6}, "posture_pref": "sitting",
    },
    {
        "key": "drama_evening", "desc": "晚间剧集偏好家庭",
        "ch_bias": {"dongfangtv": 6.0, "jiangsu_tv": 4.5, "cctv6": 2.8, "hunantv": 1.4},
        "peak_h": 20.3, "width_h": 2.0, "floor": 0.14, "peak_scale": 1.9, "blend": 0.85,
        "size_mult": 1.1, "phone_mult": 1.1, "lie_add": 0.08,
        "expr_boost": {}, "posture_pref": "mixed",
    },
    {
        "key": "sports_fan", "desc": "体育迷家庭",
        "ch_bias": {"cctv5": 11.0},
        "peak_h": 21.6, "width_h": 2.2, "floor": 0.12, "peak_scale": 1.8, "blend": 0.8,
        "size_mult": 1.2, "phone_mult": 0.65, "lie_add": 0.0,
        "expr_boost": {"happy": 1.7, "surprised": 1.6}, "posture_pref": "sitting",
    },
    {
        "key": "kids_family", "desc": "亲子动画时段家庭",
        "ch_bias": {"kids_tv": 12.0, "cctv1": 1.3},
        "peak_h": 17.8, "width_h": 1.3, "floor": 0.1, "peak_scale": 1.9, "blend": 0.88,
        "size_mult": 1.15, "phone_mult": 0.45, "lie_add": 0.02,
        "expr_boost": {"happy": 1.5, "surprised": 1.5}, "posture_pref": "sitting",
    },
    {
        "key": "variety_happy", "desc": "综艺娱乐开心家庭",
        "ch_bias": {"hunantv": 8.0, "zjtv": 4.5},
        "peak_h": 20.0, "width_h": 1.8, "floor": 0.12, "peak_scale": 1.8, "blend": 0.82,
        "size_mult": 1.2, "phone_mult": 0.9, "lie_add": 0.03,
        "expr_boost": {"happy": 2.2, "surprised": 1.4}, "posture_pref": "sitting",
    },
    {
        "key": "night_owl", "desc": "夜猫电影追剧家庭",
        "ch_bias": {"cctv6": 6.5, "dongfangtv": 3.0},
        "peak_h": 23.4, "width_h": 1.9, "floor": 0.1, "peak_scale": 1.7, "blend": 0.9,
        "size_mult": 0.8, "phone_mult": 0.8, "lie_add": 0.26,
        "expr_boost": {}, "posture_pref": "lying",
    },
    {
        "key": "daytime_phone", "desc": "白天客厅高手机分心家庭",
        "ch_bias": {"cctv1": 3.0, "city_life": 5.0, "cctv6": 2.5},
        "peak_h": 14.2, "width_h": 3.2, "floor": 0.2, "peak_scale": 1.8, "blend": 0.85,
        "size_mult": 1.05, "phone_mult": 2.6, "lie_add": 0.12,
        "expr_boost": {"neutral": 1.3}, "posture_pref": "mixed",
    },
    {
        "key": "light_viewer", "desc": "轻度低频收视家庭",
        "ch_bias": {"cctv1": 2.0, "cctv13": 2.0},
        "peak_h": 20.0, "width_h": 3.5, "floor": 0.08, "peak_scale": 0.85, "blend": 0.6,
        "size_mult": 0.55, "phone_mult": 1.2, "lie_add": 0.02,
        "expr_boost": {}, "posture_pref": "sitting",
    },
]


def _hour_weights(hour_f: float) -> dict[str, float]:
    w = {"general": 1.2, "news": 1.0, "sports": 0.8, "movie": 1.0, "variety": 1.1, "drama": 1.2, "kids": 0.2}
    if 6.5 <= hour_f < 9.0:
        w.update({"news": 4.2, "general": 3.0, "sports": 0.5, "variety": 0.4, "drama": 0.6, "movie": 0.5})
    elif 9.0 <= hour_f < 12.0:
        w.update({"news": 1.8, "general": 2.0, "drama": 1.6, "movie": 1.4})
    elif 12.0 <= hour_f < 14.0:
        w.update({"news": 2.6, "general": 2.4, "drama": 1.8, "movie": 1.6})
    elif 14.0 <= hour_f < 17.0:
        w.update({"drama": 2.0, "movie": 2.2, "variety": 1.5, "news": 0.8})
    elif 17.0 <= hour_f < 19.0:
        w.update({"kids": 5.5, "general": 2.6, "news": 2.2, "variety": 1.2})
    elif 19.0 <= hour_f < 22.0:
        w.update({"drama": 5.0, "variety": 4.5, "movie": 2.8, "general": 2.2, "news": 1.5, "sports": 2.6, "kids": 0.5})
    elif 22.0 <= hour_f < 23.5:
        w.update({"drama": 3.2, "movie": 3.2, "variety": 2.6, "sports": 1.8, "kids": 0.2, "news": 0.8})
    else:
        w.update({"movie": 1.6, "drama": 1.4, "news": 0.8, "general": 0.8, "variety": 0.9, "sports": 0.4, "kids": 0.05})
    return w


def _channel_weights(hour_f: float) -> dict[str, float]:
    gw = _hour_weights(hour_f)
    out: dict[str, float] = {}
    for cid, _, genre in MOCK_CHANNELS:
        w = gw.get(genre, 1.0)
        if cid == "cctv13" and 6.5 <= hour_f <= 8.8:
            w *= 5.0
        elif cid == "cctv1" and 6.5 <= hour_f <= 8.8:
            w *= 2.2
        if cid == "cctv1" and 11.8 <= hour_f <= 13.4:
            w *= 3.6
        if cid == "kids_tv" and 16.8 <= hour_f <= 18.8:
            w *= 2.4
        if cid == "hunantv" and 19.4 <= hour_f <= 21.5:
            w *= 3.4
        elif cid == "dongfangtv" and 19.4 <= hour_f <= 21.5:
            w *= 1.6
        elif cid == "cctv1" and 18.9 <= hour_f <= 19.6:
            w *= 4.5
        if cid == "cctv5" and 21.6 <= hour_f <= 23.6:
            w *= 5.2
        out[cid] = w
    return out


def _global_audience_per_hh(hour_f: float) -> float:
    curve = (
        0.48
        + 0.22 * math.exp(-((hour_f - 8.0) ** 2) / 3.0)
        + 0.30 * math.exp(-((hour_f - 12.5) ** 2) / 5.0)
        + 0.42 * math.exp(-((hour_f - 17.5) ** 2) / 4.0)
        + 0.95 * math.exp(-((hour_f - 20.2) ** 2) / 6.5)
    )
    if 0.0 <= hour_f < 5.5:
        curve *= 0.16
    elif 5.5 <= hour_f < 6.8:
        curve *= 0.45
    elif hour_f >= 22.0:
        curve *= max(0.45, 1.0 - (hour_f - 22.0) * 0.28)
    return max(0.05, curve)


def expected_fleet_viewers(hour_f: float, devices: int) -> float:
    return _global_audience_per_hh(hour_f) * max(1, int(devices))


def _circular_dist(h: float, center: float) -> float:
    d = abs((h - center) % 24.0)
    return min(d, 24.0 - d)


def _arch_activity_per_hh(arch: dict[str, Any], hour_f: float) -> float:
    d = _circular_dist(hour_f, float(arch["peak_h"]))
    own_curve = float(arch["floor"]) + float(arch["peak_scale"]) * math.exp(-(d * d) / (2.0 * float(arch["width_h"]) ** 2))
    b = float(arch["blend"])
    val = (1.0 - b) * _global_audience_per_hh(hour_f) + b * own_curve
    # Deep night global damping still applies partially so midnight doesn't blow up day-focused archetypes
    if 1.0 <= hour_f < 5.5:
        val *= 0.35
    val *= float(arch["size_mult"])
    return max(0.02, min(1.95, val))



def _hh_occupancy_and_people(mean_c: float) -> tuple[float, float]:
    """Given target concurrent intensity mean_c, return (occupancy_fraction, avg_people_when_on).

    Designed so expected concurrent viewers = occupancy * people_on stays realistic:
    light households ~1-2h/day active, typical households ~3-4.5h/day, co-viewing size ~1.8-3 people.
    """
    occ = max(0.01, min(0.42, (max(0.0, mean_c) ** 1.15) * 0.26))
    people_on = max(1.2, min(3.2, 0.75 + (mean_c ** 0.6) * 1.9)) if occ > 0.015 else 1.5
    return occ, people_on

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
        self._person_keys_order = ["sitting", "standing", "lying", "unclear"]
        self._expr_keys_order = ["neutral", "happy", "surprised", "sad", "frown", "unclear"]

    # ---------------- Shared probabilistic model (history + live use identical functions) ----------------

    def _mean_concurrent_for_device(self, dev: dict[str, Any], hour_f: float) -> float:
        arch = self._dev_arch[dev["device_id"]]
        return _arch_activity_per_hh(arch, hour_f) * float(dev["size_factor"])

    def _channel_probs_for(self, dev: dict[str, Any], hour_f: float, prev_cid: str | None = None) -> dict[str, float]:
        arch = self._dev_arch[dev["device_id"]]
        base_cw = _channel_weights(hour_f)
        cb = arch["ch_bias"]
        items = []
        for cid in CH_IDS:
            w = base_cw[cid] * float(cb.get(cid, 1.0))
            if prev_cid == cid:
                w *= 1.3
            items.append((cid, w))
        return _norm_probs(items)

    def _posture_probs(self, arch: dict[str, Any], hour_f: float) -> dict[str, float]:
        lying = 0.09 + (0.08 if hour_f >= 21.5 or hour_f < 7.0 else 0.0) + float(arch["lie_add"])
        lying = max(0.01, min(0.6, lying))
        sitting = max(0.2, 0.96 - lying - 0.035)
        standing = 0.035
        other = max(0.005, 1.0 - lying - sitting - standing)
        return {"sitting": sitting, "standing": standing, "lying": lying, "unclear": other}

    def _expr_probs(self, arch: dict[str, Any], genre: str) -> dict[str, float]:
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
        return _norm_probs([(k, base[k] * float(boost.get(k, 1.0))) for k in base])

    def _draw_viewer_row(self, dev: dict[str, Any], ts: int, vi: int, ch_field: str | None, hour_f: float) -> dict[str, Any]:
        arch = self._dev_arch[dev["device_id"]]
        key = (dev["device_id"], f"V{vi}")
        posture = _pick_weighted(self._rng, self._posture_probs(arch, hour_f), self._person_keys_order)
        # Channel genre if unlocked use previous genre fallback
        cid_for_genre = ch_field if ch_field in CH_GENRE else "cctv1"
        expr = _pick_weighted(self._rng, self._expr_probs(arch, CH_GENRE[cid_for_genre]), self._expr_keys_order)

        # Gaze: phone based on archetype phone_mult
        ph_p = max(0.03, min(0.65, 0.16 * float(arch["phone_mult"])))
        r = self._rng.random()
        if r < ph_p:
            gaze, facing = "phone", 0
        elif r < ph_p + 0.08:
            gaze, facing = "away", 0
        elif r < ph_p + 0.53:
            gaze, facing = "tv", 1
        elif r < ph_p + 0.85:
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
            "content_type": "program",
            "creative_id": None,
            "audio_state": "SOUND_ON",
            "provisional": 0,
            "member_label": None,
            "distance_m": dist,
            "sound_activity": "环境有声",
        }

    def _gen_seconds_rows(self, start_s: int, span_s: int) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {d["device_id"]: [] for d in self._devices}
        for ts in range(start_s, start_s + span_s):
            lt = time.localtime(ts)
            hour_f = lt.tm_hour + lt.tm_min / 60.0
            for dev in self._devices:
                did = dev["device_id"]
                hid = dev["household_id"]
                # Household channel switching state machine (per second per household)
                cur = self._hh_ch.get(hid)
                self._hh_ch_ttl[hid] = float(self._hh_ch_ttl.get(hid, 0.0)) - 1.0
                if cur is None or self._hh_ch_ttl[hid] <= 0:
                    cp = self._channel_probs_for(dev, hour_f, cur)
                    cur = _pick_weighted(self._rng, cp, CH_IDS)
                    self._hh_ch[hid] = cur
                    g = CH_GENRE[cur]
                    base_dwell = {"news": 900, "general": 1000, "sports": 2200, "movie": 2000, "variety": 1200, "drama": 1800, "kids": 1100}.get(g, 1200)
                    # Archetype bias keeps them on preferred channels longer
                    self._hh_ch_ttl[hid] = max(90.0, base_dwell * self._rng.uniform(0.5, 1.4))

                base_c = self._mean_concurrent_for_device(dev, hour_f)
                occ_l, people_on_l = _hh_occupancy_and_people(base_c)
                mean_c = occ_l * people_on_l  # expected concurrent viewers in household
                weights = [float(self._personas[(did, f"V{j}")]["pres_prop"]) + 0.5 for j in range(1, 5)]
                wsum = sum(weights)
                ch_field = None if self._rng.random() < 0.04 else cur
                for vi, w_i in enumerate(weights, start=1):
                    prob = min(0.85, mean_c * (w_i / wsum))
                    if self._rng.random() < prob:
                        out[did].append(self._draw_viewer_row(dev, ts, vi, ch_field, hour_f))
        return out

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
                    "INSERT OR IGNORE INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                    (hid, "模拟家庭-" + hid[-4:], "MOCK-示例城市", "MOCK 模拟家庭", json.dumps(["成人A", "成人B"]), t_now_ms, t_now_ms),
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
        raw_start_s = ((now_s - 45 * 60) // 3600) * 3600
        hist_start_min = ((now_s - self.hours * 3600) // 60) * 60
        self._seed_unified_history(hist_start_min, raw_start_s)
        self._seed_raw_facts(now_s, raw_start_s)

        # Initialize cursors to raw_start boundary: refresh clamped to first_fact bucket = raw_start_s so synthetic history untouched
        def _cursors_tx(conn):
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', ?)", (int(raw_start_s),))
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_hh_rollup_hour_done', ?)", (int(raw_start_s),))
            return True

        self.app._submit_write(_cursors_tx)

    def _seed_unified_history(self, start_min: int, raw_start_s: int) -> None:
        """Write all four rollup tables for minutes/hours < raw_start_s using the shared archetype model."""
        rng = random.Random(self.seed + 991)
        start_hour = (start_min // 3600) * 3600

        hh_hour_rows: list[tuple] = []
        hh_ch_rows: list[tuple] = []
        min_acc: dict[tuple[int, str], dict[str, float]] = {}

        for hour_ts in range(start_hour, raw_start_s, 3600):
            if hour_ts >= raw_start_s:
                break
            hour_f_mid = time.localtime(hour_ts + 1800).tm_hour + 0.5
            for d in self._devices:
                did = d["device_id"]
                hid = d["household_id"]
                arch = self._dev_arch[did]
                mean_c = self._mean_concurrent_for_device(d, hour_f_mid)
                ch_probs = self._channel_probs_for(d, hour_f_mid)
                unlocked_p = 0.035
                tot_cp = sum(ch_probs.values()) or 1.0
                norm_cp = {cid: (ch_probs[cid] / tot_cp) * (1.0 - unlocked_p) for cid in CH_IDS}

                occ, people_on = _hh_occupancy_and_people(mean_c)
                act_s = max(0, min(3600, int(3600.0 * occ * rng.uniform(0.9, 1.1))))
                if act_s <= 0:
                    continue
                pps = max(act_s, int(act_s * people_on * rng.uniform(0.94, 1.06)))

                # Exact integer channel shares summing to present_person_s (largest remainder)
                raw_ch_v = {cid: pps * norm_cp[cid] for cid in CH_IDS}
                ch_floor = {cid: int(math.floor(v)) for cid, v in raw_ch_v.items()}
                rem_r = pps - sum(ch_floor.values())
                order_c = sorted(CH_IDS, key=lambda c: -(raw_ch_v[c] - ch_floor[c]))
                for i in range(rem_r):
                    ch_floor[order_c[i % len(order_c)]] += 1
                unlocked_vps = max(0, pps - sum(ch_floor.values()))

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

                # Spread channel vps across 60 minutes of this hour via exact cumulative integer split
                for cid in CH_IDS + [UNLOCKED_MOCK]:
                    vc = ch_floor[cid] if cid != UNLOCKED_MOCK else unlocked_vps
                    if vc <= 0:
                        continue
                    share_pps = vc / float(pps)
                    cum_bounds = [int(round((m / 60.0) * vc)) for m in range(61)]
                    cum_bounds[-1] = vc
                    # Spread posture/emotion proportionally with integer cumulative splits too
                    def split_cum(total_val: int) -> list[int]:
                        b = [int(round((m / 60.0) * total_val)) for m in range(61)]
                        b[-1] = total_val
                        return b
                    cb_sit = split_cum(int(round(sitting * share_pps)))
                    cb_std = split_cum(int(round(standing * share_pps)))
                    cb_lie = split_cum(int(round(lying * share_pps)))
                    cb_hap = split_cum(int(round(happy * share_pps)))
                    cb_neu = split_cum(int(round(neu * share_pps)))
                    cb_sur = split_cum(int(round(sur * share_pps)))
                    cb_sad = split_cum(int(round(sad * share_pps)))
                    cb_frw = split_cum(int(round(frw * share_pps)))
                    cb_face = split_cum(int(round(face_s * share_pps)))
                    cb_ph = split_cum(int(round(phone_s * share_pps)))

                    for m in range(60):
                        m_ts = hour_ts + m * 60
                        vm = cum_bounds[m + 1] - cum_bounds[m]
                        if vm <= 0:
                            continue
                        key = (m_ts, cid)
                        acc = min_acc.get(key)
                        if acc is None:
                            acc = {"m_ts": m_ts, "ch": cid, "vps": 0, "face": 0, "gtv": 0, "ph": 0, "dsum": 0.0, "dcnt": 0,
                                   "ps": 0, "pst": 0, "pl": 0, "po": 0, "eh": 0, "en": 0, "es": 0, "esa": 0, "ef": 0,
                                   "hh_set": set(), "dev_set": set(), "pk": 0.0}
                            min_acc[key] = acc
                        acc["vps"] += vm
                        acc["face"] += (cb_face[m + 1] - cb_face[m])
                        acc["gtv"] += int(round(vm * 0.52))
                        acc["ph"] += (cb_ph[m + 1] - cb_ph[m])
                        acc["dsum"] += (d_sum * share_pps * (vm / float(vc)))
                        acc["dcnt"] += int(round((d_cnt * share_pps) * (vm / float(vc))))
                        s_d = (cb_sit[m + 1] - cb_sit[m])
                        t_d = (cb_std[m + 1] - cb_std[m])
                        l_d = (cb_lie[m + 1] - cb_lie[m])
                        acc["ps"] += s_d
                        acc["pst"] += t_d
                        acc["pl"] += l_d
                        acc["po"] += max(0, vm - s_d - t_d - l_d)
                        acc["eh"] += (cb_hap[m + 1] - cb_hap[m])
                        acc["en"] += (cb_neu[m + 1] - cb_neu[m])
                        acc["es"] += (cb_sur[m + 1] - cb_sur[m])
                        acc["esa"] += (cb_sad[m + 1] - cb_sad[m])
                        acc["ef"] += (cb_frw[m + 1] - cb_frw[m])
                        acc["hh_set"].add(hid)
                        acc["dev_set"].add(did)

        min_rows = []
        for key in sorted(min_acc.keys()):
            acc = min_acc[key]
            vps = int(acc["vps"])
            if vps <= 0:
                continue
            avg_p = max(1.0, vps / 60.0)
            vd = max(1, min(self.devices_n * 2, int(round(avg_p * 1.25))))
            min_rows.append((
                int(acc["m_ts"]), acc["ch"], vps, int(acc["face"]), int(acc["gtv"]), int(acc["ph"]),
                round(float(acc["dsum"]), 2), int(acc["dcnt"]),
                int(acc["ps"]), int(acc["pst"]), int(acc["pl"]), int(acc["po"]),
                int(acc["eh"]), int(acc["en"]), int(acc["es"]), int(acc["esa"]), int(acc["ef"]),
                max(0, vps - int(acc["eh"]) - int(acc["en"]) - int(acc["es"]) - int(acc["esa"]) - int(acc["ef"])),
                vd, len(acc["hh_set"]), len(acc["dev_set"]), round(avg_p * 1.15, 1),
            ))

        def _tx(conn):
            for i in range(0, len(hh_hour_rows), 4000):
                conn.executemany(f"INSERT OR REPLACE INTO rollup_hh_hour ({','.join(HH_HOUR_COLS)}) VALUES ({','.join(['?']*19)})", hh_hour_rows[i:i+4000])
            for i in range(0, len(hh_ch_rows), 5000):
                conn.executemany(f"INSERT OR REPLACE INTO rollup_hh_channel_hour ({','.join(HH_CH_HOUR_COLS)}) VALUES (?,?,?,?,?)", hh_ch_rows[i:i+5000])
            for i in range(0, len(min_rows), 4000):
                conn.executemany(f"INSERT OR REPLACE INTO rollup_minute_channel ({','.join(ROLLUP_MIN_COLS)}) VALUES ({','.join(['?']*22)})", min_rows[i:i+4000])
            return True

        self.app._submit_write(_tx)

    def _seed_raw_facts(self, now_s: int, raw_start_s: int) -> None:
        # Initialize household channel state before generating contiguous raw window
        self._hh_ch = {}
        self._hh_ch_ttl = {}
        span = max(60, now_s - raw_start_s)
        rows_by_dev = self._gen_seconds_rows(raw_start_s, span)
        fact_cols = "device_id,session_id,ts_sec,viewer_key,household_id,channel_key,content_type,present,facing_tv,posture,gaze_target,expression,member_label,distance_m"

        flat = []
        for d in self._devices:
            did, hid = d["device_id"], d["household_id"]
            for r in rows_by_dev[did]:
                ch = r["channel_id"] or UNLOCKED_MOCK
                flat.append((
                    did, r["session_id"], int(r["ts_sec"]), r["viewer_key"], hid, ch,
                    r["content_type"], int(r["present"]), int(r["facing_tv"]),
                    r["posture"], r["gaze_target"], r["expression"], None, r["distance_m"],
                ))

        def _bulk_tx(conn):
            for i in range(0, len(flat), 10000):
                conn.executemany(f"INSERT OR REPLACE INTO fact_viewer_second ({fact_cols}) VALUES ({','.join(['?']*14)})", flat[i:i + 10000])
            return len(flat)

        self.app._submit_write(_bulk_tx)
        # Also send last 2 minutes via real store_batch so records/batches/counters populated genuinely
        self._send_live_seconds(now_s, 120)

    def _send_live_seconds(self, now_s: int, span_s: int = 2) -> None:
        rows_by_dev = self._gen_seconds_rows(now_s - span_s, span_s)
        for d in self._devices:
            rows = rows_by_dev[d["device_id"]]
            if not rows:
                continue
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
                        end_ms = (now_s - 20) * 1000
                        start_ms = end_ms - 30_000
                        seg_rows.append({
                            "segment_id": f"seg_mock_{int(end_ms)}_{d['device_id'][-5:]}",
                            "session_id": d["session_id"],
                            "channel_id": cid,
                            "channel_name": CH_NAME.get(cid, cid),
                            "genre": CH_GENRE.get(cid, "general"),
                            "content_type": "ad",
                            "creative_id": f"mock_ad_{(tick // 15) % 7}",
                            "title": "模拟广告片段",
                            "brand": "示例品牌",
                            "start_ts_ms": start_ms,
                            "end_ts_ms": end_ms,
                            "end_reason": "ad_end",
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


