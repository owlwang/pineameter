"""Mock multi-household fleet generator for Center product demonstrations and local testing.

Pure stdlib. Never used unless explicitly started via `mock` CLI action or mock_mode=True.
All generated entities are visibly labeled MOCK; historical pre-seed writes into a SEPARATE mock data dir
by default so real production databases are never polluted.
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

# channel_key, display name, genre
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

# Expression & posture fields use exact taxonomy from fusion.py
POSTURES = ["sitting", "standing", "lying", "unclear"]
EXPRESSIONS = ["neutral", "happy", "surprised", "sad", "frown", "unclear"]


def _hour_weights(hour_f: float) -> dict[str, float]:
    """Genre weights by time of day (models prime time, news morning, kids after-school, late-night drop)."""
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

def _audience_scale(hour_f: float) -> float:
    """Expected concurrent viewers per household by time of day (smooth, realistic peaks)."""
    curve = (
        0.48
        + 0.22 * math.exp(-((hour_f - 8.0) ** 2) / 3.0)
        + 0.30 * math.exp(-((hour_f - 12.5) ** 2) / 5.0)
        + 0.42 * math.exp(-((hour_f - 17.5) ** 2) / 4.0)
        + 0.95 * math.exp(-((hour_f - 20.2) ** 2) / 6.5)
    )
    if 0.0 <= hour_f < 5.5:
        curve *= 0.16  # deep night sleep trough
    elif 5.5 <= hour_f < 6.8:
        curve *= 0.45
    elif hour_f >= 22.0:
        curve *= max(0.45, 1.0 - (hour_f - 22.0) * 0.28)
    return max(0.05, curve)


def expected_fleet_viewers(hour_f: float, devices: int) -> float:
    """Single source of truth for expected simultaneous viewers across the whole mock fleet."""
    return _audience_scale(hour_f) * max(1, int(devices))


def _expr_draw(rng: random.Random, genre: str) -> str:
    if genre in ("variety",):
        opts = [("happy", 42), ("surprised", 15), ("neutral", 32), ("frown", 4), ("sad", 3), ("unclear", 4)]
    elif genre in ("sports",):
        opts = [("happy", 30), ("surprised", 21), ("neutral", 36), ("frown", 6), ("sad", 4), ("unclear", 3)]
    elif genre in ("kids",):
        opts = [("happy", 38), ("surprised", 18), ("neutral", 34), ("frown", 3), ("sad", 3), ("unclear", 4)]
    elif genre in ("drama", "movie"):
        opts = [("neutral", 45), ("happy", 14), ("sad", 20), ("surprised", 8), ("frown", 9), ("unclear", 4)]
    else:
        opts = [("neutral", 74), ("happy", 8), ("surprised", 3), ("sad", 9), ("frown", 3), ("unclear", 3)]
    r = rng.uniform(0, sum(w for _, w in opts))
    acc = 0.0
    for k, w in opts:
        acc += w
        if r <= acc:
            return k
    return "neutral"


def _posture_draw(rng: random.Random, hour_f: float, pref: str) -> str:
    lying_p = 0.15 if hour_f >= 21.5 or hour_f < 7.0 else 0.07
    if pref == "lying":
        lying_p += 0.35
    r = rng.random()
    if r < lying_p:
        return "lying"
    if r < lying_p + 0.03:
        return "standing"
    if r < 0.98:
        return "sitting"
    return "unclear"


def _gaze_draw(rng: random.Random, genre: str, phone_aff: float) -> tuple[str, int]:
    phone_p = phone_aff * (0.7 if genre in ("variety", "sports", "kids") else 1.15)
    r = rng.random()
    if r < phone_p:
        return "phone", 0
    if r < phone_p + 0.06:
        return "person", 0
    if r < phone_p + 0.20:
        return "away", 0
    if r < phone_p + 0.58:
        return "tv", 1
    if r < phone_p + 0.88:
        return "tv_estimated", 1
    return "unclear", 0


class MockFleetSimulator:
    """Creates mock households/devices, historical data and a live batch-producing thread."""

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
        self._personas: dict[tuple[str, str], dict[str, float | str]] = {}
        self._hh_ch: list[str] = []  # current channel per device index
        self._hh_dwell_left: list[float] = []
        self._ch_dwell_base = {"news": 900, "general": 1000, "sports": 2400, "movie": 2100, "variety": 1200, "drama": 1900, "kids": 1100}

    def _pick_channel(self, hour_f: float, prev: str | None = None) -> str:
        weights = []
        for cid, _, _ in MOCK_CHANNELS:
            w = _channel_weights(hour_f)[cid]
            if prev == cid:
                w *= 1.25  # stickiness
            weights.append((cid, w))
        tot = sum(w for _, w in weights)
        x = self._rng.uniform(0, tot)
        acc = 0.0
        for cid, w in weights:
            acc += w
            if x <= acc:
                return cid
        return weights[-1][0]

    def _gen_viewer_rows(self, now_s: int, span_s: int) -> dict[str, list[dict[str, Any]]]:
        """Generate `span_s` seconds of viewer_seconds rows per mock device for [now_s-span_s, now_s)."""
        out: dict[str, list[dict[str, Any]]] = {d["device_id"]: [] for d in self._devices}
        n_dev = len(self._devices)
        start_s = now_s - span_s
        for ts in range(start_s, now_s):
            hour_f = time.localtime(ts).tm_hour + time.localtime(ts).tm_min / 60.0
            scale = _audience_scale(hour_f)
            for idx, dev in enumerate(self._devices):
                did = dev["device_id"]
                # Channel switching (Markov per-second hazard)
                self._hh_dwell_left[idx] -= 1.0
                if self._hh_dwell_left[idx] <= 0:
                    self._hh_ch[idx] = self._pick_channel(hour_f, self._hh_ch[idx])
                    genre = CH_GENRE[self._hh_ch[idx]]
                    self._hh_dwell_left[idx] = max(90.0, self._ch_dwell_base.get(genre, 1200) * self._rng.uniform(0.5, 1.4))
                ch = self._hh_ch[idx]
                genre = CH_GENRE[ch]
                # Small fraction of time channel not yet locked
                ch_field = None if self._rng.random() < 0.04 else ch

                # Expected concurrent viewers in this household follows the shared curve exactly
                lam = scale * self._hh_size_factor[idx]
                max_v = 4
                wsum = sum(float(self._personas[(did, f"V{j}")]["pres_prop"]) + 0.4 for j in range(1, max_v + 1))
                for vi in range(1, max_v + 1):
                    key = (did, f"V{vi}")
                    w_i = float(self._personas[key]["pres_prop"]) + 0.4
                    prob = min(0.92, lam * (w_i / max(1e-6, wsum)))
                    if self._rng.random() >= prob:
                        continue
                    pr = self._personas[key]
                    posture = _posture_draw(self._rng, hour_f, str(pr["posture_pref"]))
                    gaze, facing = _gaze_draw(self._rng, genre, float(pr["phone_aff"]))
                    expr = _expr_draw(self._rng, genre)
                    dist = round(float(pr["dist_base"]) + self._rng.uniform(-0.2, 0.2), 2)
                    # Create once per timestamp/viewer below cleanly
                    row = {
                        "session_id": dev["session_id"],
                        "ts_sec": ts,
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
                    out[did].append(row)
        return out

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
        now_ms_v = int(time.time() * 1000)
        now_s = int(time.time())
        hh_ids = [f"hh_mock_{i:04d}" for i in range(1, self.households_n + 1)]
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
            })
        self._devices = devs
        self._hh_size_factor = [self._rng.uniform(0.85, 1.15) for _ in devs]
        self._hh_ch = [self._pick_channel(time.localtime(now_s - 3600).tm_hour) for _ in devs]
        self._hh_dwell_left = [self._rng.uniform(30, 1500) for _ in devs]
        for d in devs:
            for vi in range(1, 5):
                self._personas[(d["device_id"], f"V{vi}")] = {
                    "pres_prop": self._rng.uniform(0.2, 1.0),
                    "posture_pref": "lying" if self._rng.random() < 0.25 else "sitting",
                    "phone_aff": self._rng.uniform(0.12, 0.42),
                    "dist_base": self._rng.uniform(1.6, 3.4),
                }

        def _init_tx(conn):
            t_now = int(time.time() * 1000)
            for hid in hh_ids:
                name = "模拟家庭-" + hid[-4:]
                conn.execute(
                    "INSERT OR IGNORE INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                    (hid, name, "MOCK-示例城市", "MOCK 模拟家庭", json.dumps(["成人A", "成人B", "儿童"]), t_now, t_now),
                )
            for i, d in enumerate(devs):
                last_seen = t_now - (15_000 if i % 20 < 17 else (300_000 if i % 20 < 19 else 7_200_000))
                conn.execute(
                    "INSERT OR IGNORE INTO devices(device_id,household_id,device_uid,secret_hash,app_version,firmware,created_at_ms,last_seen_ms,last_ip,last_stats_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (d["device_id"], d["household_id"], d["device_uid"], d["secret_hash"], "0.1.0-mock", "maixcam2-mock", t_now - 86_400_000, last_seen, "10.99.0." + str((i % 250) + 2), '{"mock": true}'),
                )
            for cid, cname, _ in MOCK_CHANNELS:
                conn.execute(
                    "INSERT OR REPLACE INTO channel_catalog(channel_key,channel_name,updated_at_ms) VALUES (?,?,?)",
                    (cid, cname, t_now),
                )
            return True

        self.app._submit_write(_init_tx)

        # Seed 24h minute rollups for older history (strictly older than raw-window overlap margin)
        raw_span_s = 40 * 60  # last 40 minutes at full per-second resolution
        raw_start_s = ((now_s - raw_span_s) // 60) * 60
        synth_end_min = raw_start_s  # contiguous with raw fact start: zero gaps, zero overlap

        self._seed_synthetic_rollups(now_s - self.hours * 3600, synth_end_min)
        self._seed_raw_facts_and_real_batches(now_s, raw_start_s)

    def _seed_synthetic_rollups(self, start_ts: int, end_min: int) -> None:
        """Deterministic per-minute aggregates for older history (fast, no millions of rows)."""
        s_min = (int(start_ts) // 60) * 60
        if s_min >= end_min:
            return
        rng = random.Random(self.seed + 777)
        cols = ("minute_ts,channel_key,viewer_person_s,facing_person_s,gaze_tv_person_s,phone_gaze_person_s,"
                "dist_sum,dist_cnt,p_sit,p_stand,p_lie,p_post_other,"
                "e_happy,e_neutral,e_surp,e_sad,e_frown,e_expr_other,"
                "viewers_distinct,household_cnt,device_cnt,peak_concurrent")

        # Group channels by genre for speed
        ch_by_genre: dict[str, list[str]] = {}
        for cid, _, g in MOCK_CHANNELS:
            ch_by_genre.setdefault(g, []).append(cid)

        def _tx(conn):
            buf = []
            for m_ts in range(s_min, end_min, 60):
                hour_f = time.localtime(m_ts).tm_hour + time.localtime(m_ts).tm_min / 60.0
                cw = _channel_weights(hour_f)
                w_sum = sum(cw.values()) or 1.0
                scale = expected_fleet_viewers(hour_f, self.devices_n)  # exact shared mean concurrent viewers across fleet
                for cid, cname, g in MOCK_CHANNELS:
                    vps = max(0, int(scale * 60.0 * (cw[cid] / w_sum) * rng.uniform(0.88, 1.12)))
                    if vps <= 0:
                        continue
                    avg_p = max(1.0, vps / 60.0)
                    def split_pct(pcts):
                        vals = [int(vps * p) for p in pcts]
                        vals[0] += vps - sum(vals)
                        return vals
                    sitting, standing, lying, post_o = split_pct((0.84, 0.04, 0.10, 0.02))
                    ph_p = 0.22 if g in ("drama", "general", "news") else 0.14
                    gaze_tv_p = 0.52 if g not in ("sports", "kids") else 0.65
                    facing_s = int(vps * (gaze_tv_p + 0.14))
                    gaze_tv_s = int(vps * gaze_tv_p)
                    phone_s = int(vps * ph_p)
                    happy, neu, sur, sad, frw, expr_o = {
                        "variety": split_pct((0.42, 0.32, 0.15, 0.03, 0.04, 0.04)),
                        "sports": split_pct((0.30, 0.36, 0.21, 0.04, 0.06, 0.03)),
                        "kids": split_pct((0.38, 0.34, 0.18, 0.03, 0.03, 0.04)),
                        "drama": split_pct((0.14, 0.45, 0.08, 0.20, 0.09, 0.04)),
                        "movie": split_pct((0.14, 0.45, 0.08, 0.20, 0.09, 0.04)),
                    }.get(g, split_pct((0.08, 0.74, 0.03, 0.09, 0.03, 0.03)))
                    d_cnt = int(vps * 0.95)
                    d_sum = round(d_cnt * 2.6, 1)
                    v_dist = max(1, min(self.devices_n * 2, int(avg_p * 1.4)))
                    h_cnt = max(1, min(self.households_n, int(avg_p / 2.2)))
                    dev_cnt = max(1, min(self.devices_n, h_cnt))
                    pk = max(1.0, round(avg_p * rng.uniform(1.05, 1.3), 1))
                    buf.append((
                        int(m_ts), cid, vps, facing_s, gaze_tv_s, phone_s, d_sum, d_cnt,
                        sitting, standing, lying, post_o,
                        happy, neu, sur, sad, frw, expr_o,
                        v_dist, h_cnt, dev_cnt, pk,
                    ))
                    if len(buf) >= 4000:
                        conn.executemany(f"INSERT OR REPLACE INTO rollup_minute_channel ({cols}) VALUES ({','.join(['?']*22)})", buf)
                        buf.clear()
            if buf:
                conn.executemany(f"INSERT OR REPLACE INTO rollup_minute_channel ({cols}) VALUES ({','.join(['?']*22)})", buf)
            return True

        self.app._submit_write(_tx)

    def _seed_raw_facts_and_real_batches(self, now_s: int, raw_start_s: int) -> None:
        """Bulk-insert last ~40 min into fact_viewer_second and also send last 3 min via real store_batch."""
        # Generate with chunk state resets per chunk to keep continuity simple
        self._hh_dwell_left = [self._rng.uniform(30, 1500) for _ in self._devices]
        rows_by_dev = self._gen_viewer_rows(now_s, now_s - raw_start_s)
        fact_cols = "device_id,session_id,ts_sec,viewer_key,household_id,channel_key,content_type,present,facing_tv,posture,gaze_target,expression,member_label,distance_m"

        def _bulk_tx(conn):
            flat = []
            for d in self._devices:
                did, hid = d["device_id"], d["household_id"]
                for r in rows_by_dev[did]:
                    ch = r["channel_id"] or "__unlocked__"
                    flat.append((
                        did, r["session_id"], int(r["ts_sec"]), r["viewer_key"], hid, ch,
                        r["content_type"], int(r["present"]), int(r["facing_tv"]),
                        r["posture"], r["gaze_target"], r["expression"], None, r["distance_m"],
                    ))
            # insert in slices inside same transaction (fast, single commit)
            for i in range(0, len(flat), 10000):
                conn.executemany(f"INSERT OR REPLACE INTO fact_viewer_second ({fact_cols}) VALUES ({','.join(['?']*14)})", flat[i:i + 10000])
            return len(flat)

        self.app._submit_write(_bulk_tx)

        # Also send last 3 minutes through real store_batch so records/batches/counters are populated genuinely
        self._send_live_seconds(now_s, 180)

    def _send_live_seconds(self, now_s: int, span_s: int = 2) -> None:
        # For live thread we advance only fresh seconds, not replay overlapping rng state
        rows_by_dev = self._gen_viewer_rows(now_s, span_s)
        for d in self._devices:
            rows = rows_by_dev[d["device_id"]]
            if not rows:
                continue
            # Compress batch smaller than max_rows_per_table by splitting into chunks of 500 rows
            for i in range(0, len(rows), 500):
                chunk = rows[i:i + 500]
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
                # Emit new rows for last interval seconds (approx 2s window)
                self._send_live_seconds(now_s, max(1, int(round(self.interval_s))))
                # Every ~30s emit closed playback_segments (short ad segments) so segment table & catalog also grow via real ingest
                if tick % 15 == 0:
                    seg_rows = []
                    for d in self._devices[::4]:
                        cid = self._hh_ch[self._devices.index(d)] if d in self._devices else self._hh_ch[0]
                        end_ms = (now_s - 30) * 1000
                        start_ms = end_ms - 30_000
                        seg_rows.append({
                            "segment_id": f"seg_mock_{int(end_ms)}_{d['device_id'][-5:]}",
                            "session_id": d["session_id"],
                            "channel_id": cid,
                            "channel_name": CH_NAME.get(cid, cid),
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
