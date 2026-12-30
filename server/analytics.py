"""Center business analytics: channel share, live leaderboard, time-slot heatmap, audience profile.

Pure stdlib. No imports from center_server (avoids circular imports; operates on injected CenterApp).
Data model:
  - fact_viewer_second: structured per-second viewer rows (written inside the same batch ingest transaction).
  - rollup_minute_channel: idempotent per-minute pre-aggregates, recomputed by DELETE+INSERT per window
    so late-arriving or replaced fact rows never double-count aggregates.
  - channel_catalog: channel_key -> human display name learned from uploaded playback_segments (or seeded).
"""

from __future__ import annotations

import csv
import io
from array import array
from bisect import bisect_right
import json
import sqlite3
import threading
import time
from typing import Any, Mapping

UNLOCKED_KEY = "__unlocked__"
UNLOCKED_LABEL = "未锁定频道/本地声场"

ANALYTICS_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS fact_viewer_second (
    device_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    ts_sec INTEGER NOT NULL,
    viewer_key TEXT NOT NULL,
    household_id TEXT NOT NULL,
    channel_key TEXT NOT NULL DEFAULT '__unlocked__',
    content_type TEXT NOT NULL DEFAULT '',
    present INTEGER NOT NULL DEFAULT 0,
    facing_tv INTEGER NOT NULL DEFAULT 0,
    posture TEXT NOT NULL DEFAULT 'unclear',
    gaze_target TEXT NOT NULL DEFAULT 'unclear',
    expression TEXT NOT NULL DEFAULT 'unclear',
    member_label TEXT,
    distance_m REAL,
    PRIMARY KEY (device_id, session_id, ts_sec, viewer_key)
);
CREATE TABLE IF NOT EXISTS rollup_minute_channel (
    minute_ts INTEGER NOT NULL,
    channel_key TEXT NOT NULL,
    viewer_person_s INTEGER NOT NULL DEFAULT 0,
    facing_person_s INTEGER NOT NULL DEFAULT 0,
    gaze_tv_person_s INTEGER NOT NULL DEFAULT 0,
    phone_gaze_person_s INTEGER NOT NULL DEFAULT 0,
    dist_sum REAL NOT NULL DEFAULT 0,
    dist_cnt INTEGER NOT NULL DEFAULT 0,
    p_sit INTEGER NOT NULL DEFAULT 0,
    p_stand INTEGER NOT NULL DEFAULT 0,
    p_lie INTEGER NOT NULL DEFAULT 0,
    p_post_other INTEGER NOT NULL DEFAULT 0,
    e_happy INTEGER NOT NULL DEFAULT 0,
    e_neutral INTEGER NOT NULL DEFAULT 0,
    e_surp INTEGER NOT NULL DEFAULT 0,
    e_sad INTEGER NOT NULL DEFAULT 0,
    e_frown INTEGER NOT NULL DEFAULT 0,
    e_expr_other INTEGER NOT NULL DEFAULT 0,
    viewers_distinct INTEGER NOT NULL DEFAULT 0,
    household_cnt INTEGER NOT NULL DEFAULT 0,
    device_cnt INTEGER NOT NULL DEFAULT 0,
    peak_concurrent REAL NOT NULL DEFAULT 0,
    ad_person_s INTEGER NOT NULL DEFAULT 0,
    prog_person_s INTEGER NOT NULL DEFAULT 0,
    ad_gaze_tv_person_s INTEGER NOT NULL DEFAULT 0,
    prog_gaze_tv_person_s INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (minute_ts, channel_key)
);
CREATE TABLE IF NOT EXISTS channel_catalog (
    channel_key TEXT PRIMARY KEY,
    channel_name TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rollup_hh_hour (
    household_id TEXT NOT NULL,
    hour_ts INTEGER NOT NULL,
    present_person_s INTEGER NOT NULL DEFAULT 0,
    active_seconds INTEGER NOT NULL DEFAULT 0,
    facing_person_s INTEGER NOT NULL DEFAULT 0,
    phone_gaze_person_s INTEGER NOT NULL DEFAULT 0,
    dist_sum REAL NOT NULL DEFAULT 0,
    dist_cnt INTEGER NOT NULL DEFAULT 0,
    p_sit INTEGER NOT NULL DEFAULT 0,
    p_stand INTEGER NOT NULL DEFAULT 0,
    p_lie INTEGER NOT NULL DEFAULT 0,
    p_post_other INTEGER NOT NULL DEFAULT 0,
    e_happy INTEGER NOT NULL DEFAULT 0,
    e_neutral INTEGER NOT NULL DEFAULT 0,
    e_surp INTEGER NOT NULL DEFAULT 0,
    e_sad INTEGER NOT NULL DEFAULT 0,
    e_frown INTEGER NOT NULL DEFAULT 0,
    e_expr_other INTEGER NOT NULL DEFAULT 0,
    top_channel_key TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (household_id, hour_ts)
);
CREATE TABLE IF NOT EXISTS rollup_hh_channel_hour (
    household_id TEXT NOT NULL,
    hour_ts INTEGER NOT NULL,
    channel_key TEXT NOT NULL,
    viewer_person_s INTEGER NOT NULL DEFAULT 0,
    active_seconds INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (household_id, hour_ts, channel_key)
);
"""

# Note: no semicolons inside SQL comments below (INDEXES_SQL is split on ';').
ANALYTICS_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_fact_vs_ts_ch ON fact_viewer_second(ts_sec, channel_key)
;
CREATE INDEX IF NOT EXISTS idx_fact_vs_ch_ts ON fact_viewer_second(channel_key, ts_sec)
;
CREATE INDEX IF NOT EXISTS idx_rollup_minute ON rollup_minute_channel(minute_ts)
;
CREATE INDEX IF NOT EXISTS idx_rollup_hh_ch_hh ON rollup_hh_channel_hour(household_id, hour_ts)
;
CREATE INDEX IF NOT EXISTS idx_rollup_hh_hour_ts ON rollup_hh_hour(hour_ts)
;
CREATE INDEX IF NOT EXISTS idx_fact_vs_ts_present ON fact_viewer_second(ts_sec, present)
;
"""

HH_HOUR_COLS = (
    "household_id", "hour_ts", "present_person_s", "active_seconds", "facing_person_s",
    "phone_gaze_person_s", "dist_sum", "dist_cnt", "p_sit", "p_stand", "p_lie", "p_post_other",
    "e_happy", "e_neutral", "e_surp", "e_sad", "e_frown", "e_expr_other", "top_channel_key",
)
HH_CH_HOUR_COLS = ("household_id", "hour_ts", "channel_key", "viewer_person_s", "active_seconds")
ROLLUP_MIN_COLS = (
    "minute_ts", "channel_key", "viewer_person_s", "facing_person_s", "gaze_tv_person_s", "phone_gaze_person_s",
    "dist_sum", "dist_cnt", "p_sit", "p_stand", "p_lie", "p_post_other",
    "e_happy", "e_neutral", "e_surp", "e_sad", "e_frown", "e_expr_other",
    "viewers_distinct", "household_cnt", "device_cnt", "peak_concurrent",
    "ad_person_s", "prog_person_s", "ad_gaze_tv_person_s", "prog_gaze_tv_person_s",
)

AD_CTYPES_SQL = "('ad','ad_confirmed','local_ad','commercial')"
PROG_CTYPES_SQL = "('program','channel_locked_program','local_sound_active','local_program','show')"

GENRE_ZH = {
    "news": "新闻资讯", "drama": "电视剧", "variety": "综艺娱乐", "sports": "体育赛事",
    "kids": "少儿动画", "movie": "电影", "general": "综合频道", "": "未分类",
}

DAYPART_DEFS = [
    ("morning", "早间（06-09点）", 6, 9),
    ("midday", "午间（11-14点）", 11, 14),
    ("afternoon", "下午（14-17点）", 14, 17),
    ("prime", "晚间黄金档（19-22点）", 19, 22),
    ("night", "深夜（22-02点）", 22, 26),
]

POSTURE_KEYS = (("p_sit", "sitting"), ("p_stand", "standing"), ("p_lie", "lying"), ("p_post_other", "other"))
EXPR_KEYS = (
    ("e_happy", "happy"), ("e_neutral", "neutral"), ("e_surp", "surprised"),
    ("e_sad", "sad"), ("e_frown", "frown"), ("e_expr_other", "other"),
)
POSTURE_ZH = {"sitting": "坐姿", "standing": "站立", "lying": "躺卧", "other": "其它/不明"}
EXPR_ZH = {"happy": "开心", "neutral": "平静", "surprised": "惊讶", "sad": "低落/悲伤", "frown": "皱眉/专注", "other": "其它/不明"}


def as01(v: Any) -> int:
    if v is True:
        return 1
    if v is False or v is None:
        return 0
    if isinstance(v, (int, float)):
        return 1 if v != 0 else 0
    s = str(v).strip().lower()
    return 1 if s in ("1", "true", "yes", "on") else 0


def fact_row_tuple(device_id: str, household_id: str, row: Mapping[str, Any]) -> tuple | None:
    try:
        ts_sec = int(row["ts_sec"])
    except Exception:
        return None
    vk = str(row.get("viewer_key") or "").strip()
    if not vk or ts_sec <= 0:
        return None
    ch_raw = row.get("channel_id")
    ch_key = str(ch_raw).strip()[:80] if ch_raw is not None and str(ch_raw).strip() else UNLOCKED_KEY
    sess = str(row.get("session_id") or "")[:64]
    dist = row.get("distance_m")
    try:
        d_f = float(dist) if dist is not None else None
        if d_f is not None and not (0.05 <= d_f <= 50.0):
            d_f = None
    except Exception:
        d_f = None
    ml = row.get("member_label")
    ml_s = str(ml)[:40] if ml is not None and str(ml).strip() else None
    return (
        str(device_id),
        sess,
        ts_sec,
        vk[:40],
        str(household_id),
        ch_key,
        str(row.get("content_type") or "")[:32],
        as01(row.get("present")),
        as01(row.get("facing_tv")),
        str(row.get("posture") or "unclear")[:24],
        str(row.get("gaze_target") or "unclear")[:24],
        str(row.get("expression") or "unclear")[:24],
        ml_s,
        d_f,
    )


def allocate_100_pct(pairs: list[tuple[str, float]]) -> dict[str, float]:
    """Largest-remainder allocation so rounded percentage points sum to exactly 100.00."""
    clean = [(str(k), max(0.0, float(v))) for k, v in pairs]
    tot = sum(v for _, v in clean)
    if not clean:
        return {}
    if tot <= 0:
        return {k: 0.0 for k, _ in clean}
    import math as _m
    raw = [(k, (v * 10000.0) / tot) for k, v in clean]
    floors = {k: int(_m.floor(r)) for k, r in raw}
    rem = 10000 - sum(floors.values())
    order = sorted(raw, key=lambda kv: -(kv[1] - _m.floor(kv[1])))
    for i in range(int(rem)):
        floors[order[i % len(order)][0]] += 1
    return {k: round(v / 100.0, 2) for k, v in floors.items()}


def pct(n: float, d: float) -> float:
    return round(n / d * 100.0, 2) if d and d > 0 else 0.0


def _top_dist(rows_sums: Mapping[str, float], label_map: Mapping[str, str], denom: float, n: int = 2) -> list[dict[str, Any]]:
    items = []
    for k, v in rows_sums.items():
        if v > 0 and denom > 0:
            items.append({"key": k, "label": label_map.get(k, k), "pct": pct(v, denom)})
    items.sort(key=lambda x: -x["pct"])
    return items[:n]


class AnalyticsManager:
    """Business analytics queries over fact + rollup tables (called on CenterApp)."""

    def __init__(self, app: Any):
        self.app = app
        self._rollup_lock = threading.Lock()
        self._last_refresh_mono = 0.0

    # ---------------- Channel catalog ----------------

    def labels_map(self, conn: sqlite3.Connection | None = None) -> dict[str, str]:
        own = conn is None
        if own:
            with self.app._db(write=False) as c:
                rows = c.execute("SELECT channel_key, channel_name FROM channel_catalog").fetchall()
        else:
            rows = conn.execute("SELECT channel_key, channel_name FROM channel_catalog").fetchall()
        m = {r[0]: r[1] for r in rows}
        m[UNLOCKED_KEY] = UNLOCKED_LABEL
        return m

    def label_for(self, ch_key: str, labels: Mapping[str, str]) -> str:
        if ch_key == UNLOCKED_KEY:
            return UNLOCKED_LABEL
        if labels.get(ch_key):
            return labels[ch_key]
        return f"频道 {ch_key[-8:]}" if len(ch_key) > 10 else f"频道 {ch_key}"

    # ---------------- Rollup maintenance (single writer, idempotent recompute) ----------------

    def _fact_rev(self) -> int:
        with self.app._db(write=False) as conn:
            r = conn.execute("SELECT v FROM server_counters WHERE k='analytics_fact_rev'").fetchone()
            return int(r[0]) if r else 0

    def refresh_rollups(self, force: bool = False) -> None:
        if self.app._closed:
            return
        with self._rollup_lock:
            rev_now = self._fact_rev()
            now_m = time.monotonic()
            last_rev = getattr(self, "_last_rollup_rev", -1)
            last_hh_rev = getattr(self, "_last_hh_rollup_rev", -1)
            last_mono = getattr(self, "_last_refresh_mono", 0.0)
            need_min = force or rev_now != last_rev or (now_m - last_mono) >= 5.0
            need_hh = force or rev_now != last_hh_rev or (now_m - getattr(self, "_last_hh_refresh_mono", 0.0)) >= 5.0

            if need_min:
                t_deadline = now_m + 3.0
                for _ in range(40):
                    more = self._refresh_chunk(force=force)
                    self._last_refresh_mono = time.monotonic()
                    if not more or time.monotonic() > t_deadline:
                        break
                self._last_rollup_rev = self._fact_rev()

            if need_hh:
                t_deadline2 = time.monotonic() + 3.0
                for _ in range(40):
                    more_h = self._refresh_hh_chunk(force=force)
                    self._last_hh_refresh_mono = time.monotonic()
                    if not more_h or time.monotonic() > t_deadline2:
                        break
                self._last_hh_rollup_rev = self._fact_rev()

    def _refresh_chunk(self, force: bool = False) -> bool:
        """Recompute minute rollups idempotently (including current partial minute from fact)."""

        def _tx(conn: sqlite3.Connection) -> bool:
            now_s = int(time.time())
            cur_min_end = (now_s // 60) * 60 + 60
            r_done = conn.execute("SELECT v FROM server_counters WHERE k='analytics_rollup_minute_done'").fetchone()
            done_min = int(r_done[0]) if r_done else 0
            bounds = conn.execute("SELECT MIN(ts_sec), MAX(ts_sec) FROM fact_viewer_second").fetchone()
            if not bounds or bounds[1] is None:
                return False
            first_min = (int(bounds[0]) // 60) * 60
            last_fact_min = (int(bounds[1]) // 60) * 60
            target_end = min(cur_min_end, last_fact_min + 60)

            if force or done_min <= 0:
                start_min = max(first_min, min(done_min if done_min > 0 else target_end, target_end) - 15 * 60) if (force and done_min > 0) else (
                    first_min if (done_min <= 0 and target_end - first_min <= 6 * 3600) else max(first_min, target_end - 6 * 3600)
                )
            elif done_min < target_end - 60 * 60:
                # Catching up a large backlog: advance sequentially without overlap (idempotent windows)
                start_min = max(first_min, done_min)
            else:
                # Steady-state refresh: overlap last 15 minutes for late arrivals
                start_min = max(first_min, min(done_min, target_end) - 15 * 60)
            chunk_end = min(target_end, start_min + 30 * 60)
            if chunk_end <= start_min:
                conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', ?)", (int(max(done_min, target_end)),))
                return False

            s_sec, e_sec = int(start_min), int(chunk_end)
            conn.execute("DELETE FROM rollup_minute_channel WHERE minute_ts >= ? AND minute_ts < ?", (s_sec, e_sec))

            rows = conn.execute(
                f"""
                SELECT
                    CAST(f.ts_sec / 60 AS INTEGER) * 60 AS minute_ts,
                    f.channel_key AS channel_key,
                    SUM(CASE WHEN f.present=1 THEN 1 ELSE 0 END) AS vps,
                    SUM(CASE WHEN f.present=1 AND f.facing_tv=1 THEN 1 ELSE 0 END) AS fps,
                    SUM(CASE WHEN f.present=1 AND f.gaze_target='tv' THEN 1 ELSE 0 END) AS gtvs,
                    SUM(CASE WHEN f.present=1 AND f.gaze_target='phone' THEN 1 ELSE 0 END) AS pps,
                    SUM(CASE WHEN f.present=1 AND f.distance_m IS NOT NULL THEN f.distance_m ELSE 0 END) AS dsum,
                    SUM(CASE WHEN f.present=1 AND f.distance_m IS NOT NULL THEN 1 ELSE 0 END) AS dcnt,
                    SUM(CASE WHEN f.present=1 AND f.posture='sitting' THEN 1 ELSE 0 END) AS p_sit,
                    SUM(CASE WHEN f.present=1 AND f.posture='standing' THEN 1 ELSE 0 END) AS p_stand,
                    SUM(CASE WHEN f.present=1 AND f.posture='lying' THEN 1 ELSE 0 END) AS p_lie,
                    SUM(CASE WHEN f.present=1 AND f.posture NOT IN ('sitting','standing','lying') THEN 1 ELSE 0 END) AS p_oth,
                    SUM(CASE WHEN f.present=1 AND f.expression='happy' THEN 1 ELSE 0 END) AS e_hap,
                    SUM(CASE WHEN f.present=1 AND f.expression='neutral' THEN 1 ELSE 0 END) AS e_neu,
                    SUM(CASE WHEN f.present=1 AND f.expression='surprised' THEN 1 ELSE 0 END) AS e_sur,
                    SUM(CASE WHEN f.present=1 AND f.expression='sad' THEN 1 ELSE 0 END) AS e_sad,
                    SUM(CASE WHEN f.present=1 AND f.expression='frown' THEN 1 ELSE 0 END) AS e_frw,
                    SUM(CASE WHEN f.present=1 AND f.expression NOT IN ('happy','neutral','surprised','sad','frown') THEN 1 ELSE 0 END) AS e_oth,
                    COUNT(DISTINCT CASE WHEN f.present=1 THEN f.device_id || '|' || f.session_id || '|' || f.viewer_key END) AS vdist,
                    COUNT(DISTINCT CASE WHEN f.present=1 THEN f.household_id END) AS hcnt,
                    COUNT(DISTINCT CASE WHEN f.present=1 THEN f.device_id END) AS dcnt_dev,
                    SUM(CASE WHEN f.present=1 AND f.content_type IN {AD_CTYPES_SQL} THEN 1 ELSE 0 END) AS ad_s,
                    SUM(CASE WHEN f.present=1 AND f.content_type IN {PROG_CTYPES_SQL} THEN 1 ELSE 0 END) AS prog_s,
                    SUM(CASE WHEN f.present=1 AND f.content_type IN {AD_CTYPES_SQL} AND f.gaze_target='tv' THEN 1 ELSE 0 END) AS ad_gaze_s,
                    SUM(CASE WHEN f.present=1 AND f.content_type IN {PROG_CTYPES_SQL} AND f.gaze_target='tv' THEN 1 ELSE 0 END) AS prog_gaze_s
                FROM fact_viewer_second f
                WHERE f.ts_sec >= ? AND f.ts_sec < ?
                GROUP BY minute_ts, channel_key
                """,
                (s_sec, e_sec),
            ).fetchall()

            peak_rows = conn.execute(
                """
                SELECT CAST(ts_sec/60 AS INTEGER)*60 AS m, channel_key, MAX(c) FROM (
                    SELECT ts_sec, channel_key, SUM(present) AS c FROM fact_viewer_second
                    WHERE ts_sec >= ? AND ts_sec < ? GROUP BY ts_sec, channel_key
                ) GROUP BY m, channel_key
                """,
                (s_sec, e_sec),
            ).fetchall()
            peak_map = {(int(r[0]), r[1]): float(r[2] or 0) for r in peak_rows}

            cols = ",".join(ROLLUP_MIN_COLS)
            ins_rows = []
            for r in rows:
                m_ts, ch = int(r[0]), str(r[1])
                ins_rows.append((
                    m_ts, ch,
                    int(r[2] or 0), int(r[3] or 0), int(r[4] or 0), int(r[5] or 0),
                    float(r[6] or 0.0), int(r[7] or 0),
                    int(r[8] or 0), int(r[9] or 0), int(r[10] or 0), int(r[11] or 0),
                    int(r[12] or 0), int(r[13] or 0), int(r[14] or 0), int(r[15] or 0), int(r[16] or 0), int(r[17] or 0),
                    int(r[18] or 0), int(r[19] or 0), int(r[20] or 0),
                    peak_map.get((m_ts, ch), 0.0),
                    int(r[21] or 0), int(r[22] or 0), int(r[23] or 0), int(r[24] or 0),
                ))
            if ins_rows:
                conn.executemany(
                    f"INSERT INTO rollup_minute_channel ({cols}) VALUES (" + ",".join(["?"] * len(ROLLUP_MIN_COLS)) + ")",
                    ins_rows,
                )
            next_done = max(done_min, int(chunk_end))
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', ?)", (next_done,))
            return int(chunk_end) < target_end

        return bool(self.app._submit_write(_tx))

    def _refresh_hh_chunk(self, force: bool = False) -> bool:
        """Idempotent window recompute of household hour rollups from fact_viewer_second."""

        def _tx(conn: sqlite3.Connection) -> bool:
            now_s = int(time.time())
            cur_hour_end = (now_s // 3600) * 3600 + 3600
            r_done = conn.execute("SELECT v FROM server_counters WHERE k='analytics_hh_rollup_hour_done'").fetchone()
            done_h = int(r_done[0]) if r_done else 0
            bounds = conn.execute("SELECT MIN(ts_sec), MAX(ts_sec) FROM fact_viewer_second").fetchone()
            if not bounds or bounds[1] is None:
                return False
            first_h = (int(bounds[0]) // 3600) * 3600
            last_fact_h = (int(bounds[1]) // 3600) * 3600
            target_end = min(cur_hour_end, last_fact_h + 3600)

            if done_h <= 0:
                start_h = first_h
            else:
                # Clamp to first fact hour so pre-seeded history outside fact range is never deleted
                start_h = max(first_h, min(done_h, target_end) - 4 * 3600)
            chunk_end = min(target_end, start_h + 4 * 3600)
            if chunk_end <= start_h:
                conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_hh_rollup_hour_done', ?)", (int(max(done_h, target_end)),))
                return False

            s_sec, e_sec = int(start_h), int(chunk_end)
            conn.execute("DELETE FROM rollup_hh_hour WHERE hour_ts >= ? AND hour_ts < ?", (s_sec, e_sec))
            conn.execute("DELETE FROM rollup_hh_channel_hour WHERE hour_ts >= ? AND hour_ts < ?", (s_sec, e_sec))

            ch_rows = conn.execute(
                """
                SELECT household_id, CAST(ts_sec/3600 AS INTEGER)*3600 AS hour_ts, channel_key,
                    SUM(CASE WHEN present=1 THEN 1 ELSE 0 END) AS vps,
                    COUNT(DISTINCT CASE WHEN present=1 THEN ts_sec END) AS act_s
                FROM fact_viewer_second
                WHERE ts_sec >= ? AND ts_sec < ?
                GROUP BY household_id, hour_ts, channel_key
                """,
                (s_sec, e_sec),
            ).fetchall()

            hh_rows = conn.execute(
                """
                SELECT household_id, CAST(ts_sec/3600 AS INTEGER)*3600 AS hour_ts,
                    SUM(CASE WHEN present=1 THEN 1 ELSE 0 END) AS pps,
                    COUNT(DISTINCT CASE WHEN present=1 THEN ts_sec END) AS act_s,
                    SUM(CASE WHEN present=1 AND facing_tv=1 THEN 1 ELSE 0 END) AS fps,
                    SUM(CASE WHEN present=1 AND gaze_target='phone' THEN 1 ELSE 0 END) AS pps_phone,
                    SUM(CASE WHEN present=1 AND distance_m IS NOT NULL THEN distance_m ELSE 0 END) AS dsum,
                    SUM(CASE WHEN present=1 AND distance_m IS NOT NULL THEN 1 ELSE 0 END) AS dcnt,
                    SUM(CASE WHEN present=1 AND posture='sitting' THEN 1 ELSE 0 END) AS p_sit,
                    SUM(CASE WHEN present=1 AND posture='standing' THEN 1 ELSE 0 END) AS p_stand,
                    SUM(CASE WHEN present=1 AND posture='lying' THEN 1 ELSE 0 END) AS p_lie,
                    SUM(CASE WHEN present=1 AND posture NOT IN ('sitting','standing','lying') THEN 1 ELSE 0 END) AS p_oth,
                    SUM(CASE WHEN present=1 AND expression='happy' THEN 1 ELSE 0 END) AS e_hap,
                    SUM(CASE WHEN present=1 AND expression='neutral' THEN 1 ELSE 0 END) AS e_neu,
                    SUM(CASE WHEN present=1 AND expression='surprised' THEN 1 ELSE 0 END) AS e_sur,
                    SUM(CASE WHEN present=1 AND expression='sad' THEN 1 ELSE 0 END) AS e_sad,
                    SUM(CASE WHEN present=1 AND expression='frown' THEN 1 ELSE 0 END) AS e_frw,
                    SUM(CASE WHEN present=1 AND expression NOT IN ('happy','neutral','surprised','sad','frown') THEN 1 ELSE 0 END) AS e_oth
                FROM fact_viewer_second
                WHERE ts_sec >= ? AND ts_sec < ?
                GROUP BY household_id, hour_ts
                """,
                (s_sec, e_sec),
            ).fetchall()

            top_ch_map: dict[tuple[str, int], tuple[str, int]] = {}
            ch_ins = []
            for r in ch_rows:
                hid, h_ts, ch = str(r[0]), int(r[1]), str(r[2])
                vps, act_s = int(r[3] or 0), int(r[4] or 0)
                ch_ins.append((hid, h_ts, ch, vps, act_s))
                key = (hid, h_ts)
                prev = top_ch_map.get(key)
                if prev is None or vps > prev[1]:
                    top_ch_map[key] = (ch, vps)

            hh_ins = []
            for r in hh_rows:
                hid, h_ts = str(r[0]), int(r[1])
                hh_ins.append((
                    hid, h_ts, int(r[2] or 0), int(r[3] or 0), int(r[4] or 0), int(r[5] or 0),
                    float(r[6] or 0.0), int(r[7] or 0),
                    int(r[8] or 0), int(r[9] or 0), int(r[10] or 0), int(r[11] or 0),
                    int(r[12] or 0), int(r[13] or 0), int(r[14] or 0), int(r[15] or 0), int(r[16] or 0), int(r[17] or 0),
                    top_ch_map.get((hid, h_ts), ("", 0))[0],
                ))

            if ch_ins:
                conn.executemany(
                    f"INSERT INTO rollup_hh_channel_hour ({','.join(HH_CH_HOUR_COLS)}) VALUES (?,?,?,?,?)",
                    ch_ins,
                )
            if hh_ins:
                conn.executemany(
                    f"INSERT INTO rollup_hh_hour ({','.join(HH_HOUR_COLS)}) VALUES (" + ",".join(["?"] * 19) + ")",
                    hh_ins,
                )
            next_done = max(done_h, int(chunk_end))
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_hh_rollup_hour_done', ?)", (next_done,))
            return int(chunk_end) < target_end

        return bool(self.app._submit_write(_tx))

    def rebuild_all_rollups(self) -> dict[str, Any]:
        """Full rebuild of all rollup tables from fact_viewer_second."""
        def _reset_tx(conn: sqlite3.Connection):
            conn.execute("DELETE FROM rollup_minute_channel")
            conn.execute("DELETE FROM rollup_hh_hour")
            conn.execute("DELETE FROM rollup_hh_channel_hour")
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', 0)")
            conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_hh_rollup_hour_done', 0)")
            return True

        self.app._submit_write(_reset_tx)
        with self._rollup_lock:
            for _ in range(500):
                m1 = self._refresh_chunk(force=False)
                m2 = self._refresh_hh_chunk(force=False)
                if not m1 and not m2:
                    break
        with self.app._db(write=False) as conn:
            n = conn.execute("SELECT COUNT(*) FROM rollup_minute_channel").fetchone()[0]
        return {"ok": True, "rollup_rows": int(n)}

    # ---------------- Queries ----------------

    def _fact_bounds(self, conn: sqlite3.Connection) -> tuple[int | None, int | None]:
        r = conn.execute("SELECT MIN(ts_sec), MAX(ts_sec) FROM fact_viewer_second").fetchone()
        return (int(r[0]) if r and r[0] is not None else None, int(r[1]) if r and r[1] is not None else None)

    def overview(self, window_s: int = 60) -> dict[str, Any]:
        self.refresh_rollups()
        window_s = max(5, min(3600, int(window_s)))
        now_s = int(time.time())
        now_ms_v = now_s * 1000
        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            _, max_ts = self._fact_bounds(conn)
            counts = conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status='active' AND last_seen_ms IS NOT NULL AND last_seen_ms >= ? THEN 1 ELSE 0 END) AS online FROM devices",
                (now_ms_v - int(self.app.online_window_ms),),
            ).fetchone()
            hh_total = conn.execute("SELECT COUNT(*) FROM households").fetchone()[0]
            win_person_s = 0
            win_hh = 0
            snapshot_ts = None
            snap_total = 0
            snap_rows = []
            eff_win_s = window_s
            if max_ts is not None:
                win_start = max_ts - window_s + 1
                # Pick latest second that actually has present viewers (ignore present=0 presence-probe rows)
                cand = conn.execute(
                    "SELECT ts_sec FROM fact_viewer_second WHERE present=1 AND ts_sec BETWEEN ? AND ? GROUP BY ts_sec ORDER BY ts_sec DESC LIMIT 5",
                    (max_ts - 30, max_ts),
                ).fetchall()
                snapshot_ts = int(cand[0][0]) if cand else max_ts
                r_sum = conn.execute(
                    "SELECT COALESCE(SUM(present),0), COUNT(DISTINCT household_id), MIN(ts_sec) FROM fact_viewer_second WHERE ts_sec BETWEEN ? AND ? AND present=1",
                    (win_start, max_ts),
                ).fetchone()
                win_person_s = int(r_sum[0] or 0)
                win_hh = int(r_sum[1] or 0)
                if r_sum[2] is not None:
                    eff_win_s = max(1, min(window_s, max_ts - int(r_sum[2]) + 1))
                snap_rows = conn.execute(
                    "SELECT channel_key, COUNT(*) FROM fact_viewer_second WHERE ts_sec=? AND present=1 GROUP BY channel_key ORDER BY 2 DESC",
                    (snapshot_ts,),
                ).fetchall()
                snap_total = sum(int(r[1]) for r in snap_rows)

            # Window viewer hours from rollups (last window_s aligned to available completed minutes)
            cutoff_min = ((max_ts if max_ts else now_s) - window_s) // 60 * 60
            vps_row = conn.execute("SELECT COALESCE(SUM(viewer_person_s),0) FROM rollup_minute_channel WHERE minute_ts >= ?", (cutoff_min,)).fetchone()
            win_vps_rollup = int(vps_row[0] or 0)

        alloc_p = allocate_100_pct([(str(ch), int(cnt)) for ch, cnt in snap_rows])
        snap_list = []
        for ch, cnt in snap_rows:
            ch_s = str(ch)
            lbl = self.label_for(ch_s, labels)
            item = {"channel_key": ch_s, "label": lbl, "people": int(cnt), "people_pct": alloc_p.get(ch_s, 0.0)}
            snap_list.append(item)
        top_ch = next((x for x in snap_list if x["channel_key"] != UNLOCKED_KEY), None)

        avg_conc = round(win_person_s / float(eff_win_s), 2) if eff_win_s else 0.0
        data_age_s = max(0, now_s - max_ts) if max_ts is not None else None

        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "generated_at_ms": int(time.time() * 1000),
            "kpis": {
                "households_total": int(hh_total),
                "devices_total": int(counts["total"] or 0),
                "devices_online": int(counts["online"] or 0),
                "current_viewers_latest_second": int(snap_total),
                "current_viewers_window_avg": avg_conc,
                "window_active_households": win_hh,
                "window_viewer_hours": round((win_person_s if win_person_s else win_vps_rollup) / 3600.0, 2),
                "window_seconds": int(window_s),
            },
            "top_channel_now": top_ch,
            "snapshot": {
                "ts_sec": snapshot_ts,
                "time_label": time.strftime("%H:%M:%S", time.localtime(snapshot_ts)) if snapshot_ts else "-",
                "total_people": int(snap_total),
                "data_age_s": data_age_s,
                "channels": snap_list,
            },
            "definitions": {
                "current_viewers_latest_second": "最新一个有在场观众秒桶内、在场标记为真的人员数（按设备+会话+viewer_key 去重；单设备一人一秒只计一次；空场 present=0 探测行不触发人数统计）",
                "current_viewers_window_avg": "最近窗口内平均同时在看人数（观众·秒 ÷ 窗口秒数）",
                "people_pct": "该频道在最新数据秒的在看人数 ÷ 该秒全部频道在看人数，百分比合计=100%",
                "window_viewer_hours": "窗口内累计观众·小时（所有在场观众时长加总）",
                "data_age_s": "最新已入库秒数据距当前时间的秒数（受板端封口延迟与上传间隔影响，非链路故障指标）",
            },
        }

    def channels_now(self, window_s: int = 60) -> dict[str, Any]:
        self.refresh_rollups()
        window_s = max(5, min(3600, int(window_s)))
        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            _, max_ts = self._fact_bounds(conn)
            if max_ts is None:
                return {"ok": True, "mock_mode": bool(getattr(self.app, "mock_mode", False)), "window_s": window_s, "max_ts": None, "total_person_s": 0, "channels": [], "snapshot_ts": None, "snapshot_total_people": 0, "snapshot": []}
            start_ts = max_ts - window_s + 1
            rows = conn.execute(
                """
                SELECT channel_key,
                    SUM(present) AS person_s,
                    COUNT(DISTINCT CASE WHEN present=1 THEN device_id || '|' || session_id || '|' || viewer_key END) AS reach_v,
                    COUNT(DISTINCT CASE WHEN present=1 THEN household_id END) AS hh_c,
                    COUNT(DISTINCT CASE WHEN present=1 THEN device_id END) AS dev_c,
                    SUM(CASE WHEN present=1 AND facing_tv=1 THEN 1 ELSE 0 END) AS face_s
                FROM fact_viewer_second
                WHERE ts_sec BETWEEN ? AND ? AND present=1
                GROUP BY channel_key
                """,
                (start_ts, max_ts),
            ).fetchall()
            min_ts_r = conn.execute("SELECT MIN(ts_sec) FROM fact_viewer_second WHERE ts_sec BETWEEN ? AND ?", (start_ts, max_ts)).fetchone()[0]
            snap_rows = conn.execute(
                "SELECT channel_key, COUNT(*) FROM fact_viewer_second WHERE ts_sec=? AND present=1 GROUP BY channel_key ORDER BY 2 DESC",
                (max_ts,),
            ).fetchall()

        eff_s = max(1, min(window_s, (max_ts - int(min_ts_r) + 1) if min_ts_r is not None else window_s))
        total_person_s = sum(int(r[1] or 0) for r in rows)
        total_ident_s = sum(int(r[1] or 0) for r in rows if r[0] != UNLOCKED_KEY)
        snap_total = sum(int(r[1]) for r in snap_rows)

        alloc_sh = allocate_100_pct([(str(r[0]), float(r[1] or 0)) for r in rows if r[0] != UNLOCKED_KEY])
        out = []
        for r in rows:
            ch = str(r[0])
            ps = int(r[1] or 0)
            out.append({
                "channel_key": ch,
                "label": self.label_for(ch, labels),
                "is_unlocked": ch == UNLOCKED_KEY,
                "person_s": ps,
                "avg_concurrent_people": round(ps / float(eff_s), 2),
                "share_pct": alloc_sh.get(ch, 0.0) if ch != UNLOCKED_KEY else None,
                "share_of_all_present_pct": pct(ps, total_person_s),
                "window_reach_viewers": int(r[2] or 0),
                "households": int(r[3] or 0),
                "devices": int(r[4] or 0),
                "facing_tv_pct": pct(int(r[5] or 0), ps),
            })
        out.sort(key=lambda x: (-x["person_s"], x["channel_key"]))
        for i, item in enumerate(out):
            item["rank"] = i + 1

        alloc_sp = allocate_100_pct([(str(r[0]), int(r[1])) for r in snap_rows])
        snap = []
        for ch, cnt in snap_rows:
            ch_s = str(ch)
            snap.append({"channel_key": ch_s, "label": self.label_for(ch_s, labels), "people": int(cnt), "people_pct": alloc_sp.get(ch_s, 0.0)})

        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "window_s": int(window_s),
            "window_start_ts": int(start_ts),
            "max_ts": int(max_ts),
            "effective_seconds": int(eff_s),
            "total_person_s": int(total_person_s),
            "total_identified_person_s": int(total_ident_s),
            "channels": out,
            "snapshot_ts": int(max_ts),
            "snapshot_total_people": int(snap_total),
            "snapshot": snap,
        }

    def _rollup_rows_in_range(self, conn: sqlite3.Connection, from_ts: int, to_ts: int) -> list[sqlite3.Row]:
        s_min = (int(from_ts) // 60) * 60
        e_min = (int(to_ts) // 60) * 60
        # Fetch up to e_min inclusive handled by caller filtering by minute_ts < e_min + 60; use half-open [s_min, e_min)
        return conn.execute(
            "SELECT * FROM rollup_minute_channel WHERE minute_ts >= ? AND minute_ts <= ?",
            (s_min, max(s_min, e_min)),
        ).fetchall()

    @staticmethod
    def _agg_sum_rows(rows: list[Mapping[str, Any]], group_key: str | None = None) -> list[dict[str, Any]]:
        agg: dict[Any, dict[str, float]] = {}
        keys = ["viewer_person_s", "facing_person_s", "gaze_tv_person_s", "phone_gaze_person_s", "dist_sum", "dist_cnt",
                "p_sit", "p_stand", "p_lie", "p_post_other",
                "e_happy", "e_neutral", "e_surp", "e_sad", "e_frown", "e_expr_other", "viewers_distinct", "household_cnt", "device_cnt"]
        for r in rows:
            k = r["channel_key"] if group_key is None else r[group_key]
            slot = agg.setdefault(k, {f: 0.0 for f in keys} | {"peak_max": 0.0, "minutes": set()})
            for f in keys:
                slot[f] += float(r[f] or 0)
            slot["peak_max"] = max(slot["peak_max"], float(r["peak_concurrent"] or 0))
            slot["minutes"].add(int(r["minute_ts"]))
        out = []
        for k, slot in agg.items():
            d = {f: slot[f] for f in keys}
            d[group_key or "channel_key"] = k
            d["peak_max"] = slot["peak_max"]
            d["minutes_active"] = len(slot["minutes"])
            out.append(d)
        return out

    def channels_share(self, from_ts: int | None = None, to_ts: int | None = None, hours: int = 24) -> dict[str, Any]:
        self.refresh_rollups()
        now_s = int(time.time())
        hours = max(1, min(24 * 14, int(hours)))
        if to_ts is None:
            with self.app._db(write=False) as _c:
                _, _mx = self._fact_bounds(_c)
            to_ts = int(_mx) if _mx is not None else now_s
        if from_ts is None:
            from_ts = to_ts - hours * 3600
        from_ts, to_ts = int(from_ts), int(to_ts)
        if to_ts <= from_ts:
            from_ts, to_ts = to_ts, from_ts
        span_s = max(1, to_ts - from_ts)

        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            rows = [dict(r) for r in self._rollup_rows_in_range(conn, from_ts, to_ts)]
        agg = self._agg_sum_rows(rows)

        total_vps = sum(d["viewer_person_s"] for d in agg)
        ident_vps = sum(d["viewer_person_s"] for d in agg if d["channel_key"] != UNLOCKED_KEY)

        alloc_sh = allocate_100_pct([(d["channel_key"], d["viewer_person_s"]) for d in agg if d["channel_key"] != UNLOCKED_KEY])
        out = []
        for d in agg:
            ch = d["channel_key"]
            vps = d["viewer_person_s"]
            p_sums = {label: d[k] for k, label in POSTURE_KEYS}
            e_sums = {label: d[k] for k, label in EXPR_KEYS}
            out.append({
                "channel_key": ch,
                "label": self.label_for(ch, labels),
                "is_unlocked": ch == UNLOCKED_KEY,
                "viewer_person_s": int(round(vps)),
                "viewer_hours": round(vps / 3600.0, 2),
                "avg_concurrent_people": round(vps / float(span_s), 2),
                "peak_concurrent_people": round(d["peak_max"], 1),
                "share_pct": alloc_sh.get(ch, 0.0) if ch != UNLOCKED_KEY else None,
                "share_of_all_present_pct": pct(vps, total_vps),
                "minutes_active": int(d["minutes_active"]),
                "facing_tv_pct": pct(d["facing_person_s"], vps),
                "phone_gaze_pct": pct(d["phone_gaze_person_s"], vps),
                "avg_distance_m": round(d["dist_sum"] / d["dist_cnt"], 2) if d["dist_cnt"] else None,
                "posture_top": _top_dist(p_sums, POSTURE_ZH, vps, 2),
                "expression_top": _top_dist(e_sums, EXPR_ZH, vps, 2),
            })
        out.sort(key=lambda x: (-x["viewer_person_s"], x["channel_key"]))
        for i, item in enumerate(out):
            item["rank"] = i + 1
        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "from_ts": from_ts,
            "to_ts": to_ts,
            "span_s": span_s,
            "total_viewer_person_s": int(round(total_vps)),
            "total_identified_person_s": int(round(ident_vps)),
            "channels": out,
            "note": "share_pct 为频道收视份额（该频道观众·秒 ÷ 已锁定频道观众·秒，合计=100%）；未锁定频道单列不纳入分母。均值分母为窗口实际跨度秒数（含最新未满分钟的当前数据）。",
        }

    def time_heatmap(self, hours: int = 24, top_channels: int = 8) -> dict[str, Any]:
        self.refresh_rollups()
        now_s = int(time.time())
        hours = max(1, min(24 * 7, int(hours)))
        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            _, max_ts = self._fact_bounds(conn)
            # Anchor end to latest fact data so windows aren't diluted by pre-startup lag
            end_s = int(max_ts) + 1 if max_ts is not None else (now_s // 60) * 60
            start_min = ((end_s - hours * 3600) // 60) * 60
            end_min = ((end_s + 59) // 60) * 60
            rows = conn.execute(
                """
                SELECT CAST(minute_ts/3600 AS INTEGER)*3600 AS hour_ts, channel_key,
                    SUM(viewer_person_s) AS vps
                FROM rollup_minute_channel
                WHERE minute_ts >= ? AND minute_ts < ?
                GROUP BY hour_ts, channel_key
                """,
                (start_min, end_min),
            ).fetchall()

        with self.app._db(write=False) as conn:
            min_cnt_rows = conn.execute(
                "SELECT CAST(minute_ts/3600 AS INTEGER)*3600 AS hour_ts, COUNT(DISTINCT minute_ts) AS m_cnt FROM rollup_minute_channel WHERE minute_ts >= ? AND minute_ts < ? GROUP BY hour_ts",
                (start_min, end_min),
            ).fetchall()
        mins_by_hour = {int(r[0]): int(r[1]) for r in min_cnt_rows}

        h_ch: dict[int, dict[str, float]] = {}
        ch_total: dict[str, float] = {}
        for r in rows:
            h_ts, ch, vps = int(r[0]), str(r[1]), float(r[2] or 0)
            h_ch.setdefault(h_ts, {})[ch] = h_ch.get(h_ts, {}).get(ch, 0.0) + vps
            ch_total[ch] = ch_total.get(ch, 0.0) + vps

        sorted_chs = sorted([c for c in ch_total.keys() if c != UNLOCKED_KEY], key=lambda c: -ch_total[c])
        top_keys = sorted_chs[: max(1, min(16, int(top_channels)))]
        ch_cols = [{"channel_key": c, "label": self.label_for(c, labels)} for c in top_keys]

        first_hour = (start_min // 3600) * 3600
        out_rows = []
        for h_ts in range(first_hour, end_min, 3600):
            mc = int(mins_by_hour.get(int(h_ts), 0))
            covered_s = max(60, min(3600, mc * 60))
            hmap = h_ch.get(h_ts, {})
            h_total = sum(v for k, v in hmap.items() if k != UNLOCKED_KEY)
            all_total = sum(hmap.values())
            cells = {}
            for c in top_keys:
                vps = hmap.get(c, 0.0)
                cells[c] = {"share_pct": pct(vps, h_total), "avg_people": round(vps / float(covered_s), 2), "viewer_person_s": int(vps)}
            top_in_hour = sorted(
                [(c, v) for c, v in hmap.items() if c != UNLOCKED_KEY and v > 0],
                key=lambda kv: -kv[1],
            )[:3]
            out_rows.append({
                "hour_ts": int(h_ts),
                "label": time.strftime("%m-%d %H:00", time.localtime(h_ts)) if hours > 24 else time.strftime("%H:00", time.localtime(h_ts)),
                "covered_s": int(covered_s),
                "total_identified_person_s": int(h_total),
                "avg_people_total": round(all_total / float(covered_s), 2),
                "cells": cells,
                "top3": [{"channel_key": c, "label": self.label_for(c, labels), "share_pct": pct(v, h_total), "avg_people": round(v / float(covered_s), 2)} for c, v in top_in_hour],
            })
        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "hours": hours,
            "channels": ch_cols,
            "rows": out_rows,
            "note": "单元格 % 为该小时窗口内各频道观众·秒占比（每小时合计 100%）；平均人数按该小时实际有数据的分钟时长计算（未满小时或稀疏小时不除以 3600 稀释）。",
        }

    def audience_profile(self, hours: int = 24, from_ts: int | None = None, to_ts: int | None = None) -> dict[str, Any]:
        share = self.channels_share(from_ts=from_ts, to_ts=to_ts, hours=hours)
        self.refresh_rollups()
        from_ts_u, to_ts_u = share["from_ts"], share["to_ts"]
        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            rows = [dict(r) for r in self._rollup_rows_in_range(conn, from_ts_u, to_ts_u)]
        agg = self._agg_sum_rows(rows)
        total_vps = sum(d["viewer_person_s"] for d in agg)
        ident_vps = sum(d["viewer_person_s"] for d in agg if d["channel_key"] != UNLOCKED_KEY)
        span_s = max(60, int(share["span_s"]))

        alloc_sh = allocate_100_pct([(d["channel_key"], d["viewer_person_s"]) for d in agg if d["channel_key"] != UNLOCKED_KEY])
        out = []
        for d in agg:
            ch = d["channel_key"]
            vps = d["viewer_person_s"]
            p_sums = {label: d[k] for k, label in POSTURE_KEYS}
            e_sums = {label: d[k] for k, label in EXPR_KEYS}
            p_full = {label: pct(v, vps) for label, v in p_sums.items()}
            e_full = {label: pct(v, vps) for label, v in e_sums.items()}
            out.append({
                "channel_key": ch,
                "label": self.label_for(ch, labels),
                "is_unlocked": ch == UNLOCKED_KEY,
                "avg_concurrent_people": round(vps / float(span_s), 2),
                "viewer_hours": round(vps / 3600.0, 2),
                "share_pct": pct(vps, ident_vps) if ch != UNLOCKED_KEY else None,
                "facing_tv_pct": pct(d["facing_person_s"], vps),
                "gaze_tv_pct": pct(d["gaze_tv_person_s"], vps),
                "phone_gaze_pct": pct(d["phone_gaze_person_s"], vps),
                "avg_distance_m": round(d["dist_sum"] / d["dist_cnt"], 2) if d["dist_cnt"] else None,
                "posture_pct": p_full,
                "expression_pct": e_full,
                "posture_top": _top_dist(p_sums, POSTURE_ZH, vps, 2),
                "expression_top": _top_dist(e_sums, EXPR_ZH, vps, 2),
            })
        out.sort(key=lambda x: -x["avg_concurrent_people"])
        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "from_ts": from_ts_u,
            "to_ts": to_ts_u,
            "total_present_person_s": int(round(total_vps)),
            "profiles": out,
            "labels_zh": {"posture": POSTURE_ZH, "expression": EXPR_ZH},
        }

    def export_csv(self, kind: str, hours: int = 24) -> bytes:
        buf = io.StringIO()
        w = csv.writer(buf)
        kind = str(kind or "channel_share").strip().lower()
        if kind == "channel_share":
            d = self.channels_share(hours=hours)
            w.writerow(["排名", "频道", "收视份额%(已识别频道内)", "平均同时观看人数", "峰值同时人数", "观众小时", "面向屏幕%", "看手机占比%", "平均距离(m)", "主要姿态", "主要表情"])
            for r in d["channels"]:
                pt = " / ".join(f"{x['label']} {x['pct']}%" for x in r["posture_top"])
                et = " / ".join(f"{x['label']} {x['pct']}%" for x in r["expression_top"])
                w.writerow([r["rank"], r["label"], "" if r["share_pct"] is None else r["share_pct"], r["avg_concurrent_people"], r["peak_concurrent_people"], r["viewer_hours"], r["facing_tv_pct"], r["phone_gaze_pct"], r["avg_distance_m"] if r["avg_distance_m"] is not None else "", pt, et])
        elif kind == "hourly_channel":
            d = self.time_heatmap(hours=hours, top_channels=12)
            keys = [c["channel_key"] for c in d["channels"]]
            w.writerow(["时段", "时段平均总人数"] + [c["label"] + " 份额%" for c in d["channels"]] + ["该时段Top1频道"])
            for r in d["rows"]:
                row_vals = [r["label"], r["avg_people_total"]]
                for k in keys:
                    row_vals.append(r["cells"].get(k, {}).get("share_pct", 0))
                t1 = r["top3"][0] if r["top3"] else None
                row_vals.append(f"{t1['label']} ({t1['share_pct']}%)" if t1 else "")
                w.writerow(row_vals)
        elif kind == "channel_profile":
            d = self.audience_profile(hours=hours)
            w.writerow(["频道", "平均同时观看人数", "坐姿%", "站立%", "躺卧%", "开心%", "平静%", "惊讶%", "低落%", "皱眉%", "面向屏幕%", "看手机占比%", "平均距离(m)"])
            for r in d["profiles"]:
                p, e = r["posture_pct"], r["expression_pct"]
                w.writerow([r["label"], r["avg_concurrent_people"], p["sitting"], p["standing"], p["lying"], e["happy"], e["neutral"], e["surprised"], e["sad"], e["frown"], r["facing_tv_pct"], r["phone_gaze_pct"], r["avg_distance_m"] if r["avg_distance_m"] is not None else ""])
        elif kind == "trends":
            d = self.trends(hours=hours, bucket_s=0)
            s_keys = [s["channel_key"] for s in d["series"]]
            w.writerow(["时间", "总平均同时人数"] + [s["label"] + " 平均人数" for s in d["series"]] + [s["label"] + " 份额%" for s in d["series"]])
            for i, ts in enumerate(d["ts"]):
                row = [time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)), d["total_people"][i] if d["total_people"][i] is not None else ""]
                for k in s_keys:
                    v = d["ch_people"][k][i]
                    row.append(v if v is not None else "")
                for k in s_keys:
                    v = d["ch_shares"][k][i]
                    row.append(v if v is not None else "")
                w.writerow(row)
        elif kind == "tam_metrics":
            d = self.audience_metrics(hours=hours)
            w.writerow(["频道", "类型", "平均同时人数", "峰值人数", "收视份额%", "人口收视率%", "终端收视率%", "有效到达家庭数", "家庭到达率%", "有效到达标识数", "人口到达率%(需推及人口)", "观众人均收视分钟(ATV)", "平均驻留分钟", "换台流入", "换台流出", "净流入", "节目注意力%", "广告注意力%", "节目-广告注意力差(pp)"])
            for r in d["channels"]:
                w.writerow([r["label"], r["genre"], r["avg_concurrent_people"], r["peak_concurrent_people"], r["share_pct"] if r["share_pct"] is not None else "单列",
                            r["rating_pop_pct"] if r["rating_pop_pct"] is not None else "", r["rating_terminal_pct"] if r["rating_terminal_pct"] is not None else "",
                            r["reach_households"], r["reach_hh_pct"] if r["reach_hh_pct"] is not None else "", r["reach_viewers"], r["reach_rate_pct"] if r["reach_rate_pct"] is not None else "",
                            r["atv_minutes"] if r["atv_minutes"] is not None else "", r["avg_stay_min"] if r["avg_stay_min"] is not None else "",
                            r["switch_in"], r["switch_out"], r["net_switch"],
                            r["prog_attention_pct"] if r["prog_attention_pct"] is not None else "", r["ad_attention_pct"] if r["ad_attention_pct"] is not None else "",
                            r["prog_minus_ad_pp"] if r["prog_minus_ad_pp"] is not None else ""])
        elif kind == "flow":
            d = self.audience_metrics(hours=hours)
            w.writerow(["流出频道", "流入频道", "换台人次"])
            for f in d["flows_top"]:
                w.writerow([f["from_label"], f["to_label"], f["count"]])
        elif kind == "regions":
            d = self.regions_breakdown(hours=hours)
            w.writerow(["地区", "平均同时在看人数", "观众小时", "收视人数占比%", "活跃家庭数", "Top 频道（份额%）"])
            for r in d["regions"]:
                tcs = " / ".join(f"{x['label']} {x['share_pct']}%" for x in r["top_channels"])
                w.writerow([r["region"], r["avg_people"], r["viewer_hours"], r["share_of_present_pct"], r["households_active"], tcs])
        else:
            raise ValueError(f"unknown csv kind: {kind}")
        return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")

    def report_payload(self, hours: int = 24) -> dict[str, Any]:
        hours = max(1, min(24 * 14, int(hours)))
        ov = self.overview(window_s=60)
        now_s = int(time.time())
        sh = self.channels_share(from_ts=now_s - hours * 3600, to_ts=now_s, hours=hours)
        hm = self.time_heatmap(hours=min(hours, 48), top_channels=8)
        pf = self.audience_profile(from_ts=now_s - hours * 3600, to_ts=now_s, hours=hours)
        hm_rows_desc = sorted(hm["rows"], key=lambda r: -r["total_identified_person_s"])[:8]
        return {
            "ok": True,
            "mock_mode": ov["mock_mode"],
            "hours": hours,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "range_label": f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(sh['from_ts']))} ~ {time.strftime('%Y-%m-%d %H:%M', time.localtime(sh['to_ts']))}",
            "overview": ov,
            "top_channels": sh["channels"][:10],
            "share_note": sh["note"],
            "busiest_hours": hm_rows_desc,
            "profiles": pf["profiles"][:12],
            "tam": self.audience_metrics(hours=hours),
            "trend_summary": self.trends(hours=hours)["summary"],
            "definitions": ov["definitions"],
        }


    # ---------------- Household profile analytics ----------------

    @staticmethod
    def _daypart_for_hour(h: int) -> str:
        h = int(h) % 24
        if 6 <= h < 9:
            return "morning"
        if 11 <= h < 14:
            return "midday"
        if 14 <= h < 17:
            return "afternoon"
        if 19 <= h < 22:
            return "prime"
        if h >= 22 or h < 2:
            return "night"
        return "other"

    def _tags_for_summary(self, s: dict[str, Any]) -> list[dict[str, str]]:
        """Deterministic threshold-based tags with explanations (no LLM guessing)."""
        tags: list[dict[str, str]] = []
        dp = {d["key"]: d["pct"] for d in s.get("dayparts", [])}
        dp_all = s.get("daypart_pcts", {})
        wh = max(1.0, float(s.get("window_hours", 24.0)))
        active_h = float(s.get("active_hours_total", 0.0))
        daily_h = active_h / (wh / 24.0)

        if s.get("top1_share_pct", 0) >= 40 and s.get("top_channels"):
            tc0 = s["top_channels"][0]["label"]
            tags.append({"tag": "头部频道忠实", "why": f"最常看频道「{tc0}」占该户已识别频道收视 {s['top1_share_pct']:.1f}%（阈值≥40%）"})
        if dp.get("prime", 0) >= 40:
            tags.append({"tag": "晚间黄金档偏好", "why": f"19~22 点收视占比 {dp['prime']:.1f}%（阈值≥40%）"})
        if dp.get("morning", 0) >= 25:
            tags.append({"tag": "早间收视习惯", "why": f"06~09 点收视占比 {dp['morning']:.1f}%（阈值≥25%）"})
        if dp.get("night", 0) >= 22:
            tags.append({"tag": "偏深夜收看", "why": f"22 点至次日凌晨 2 点收视占比 {dp['night']:.1f}%（阈值≥22%）"})
        day_p = dp.get("midday", 0) + dp.get("afternoon", 0) + dp_all.get("other", 0) * 0.3
        if (dp.get("midday", 0) + dp.get("afternoon", 0)) >= 35:
            tags.append({"tag": "白天时段活跃", "why": f"午间与下午时段收视占比合计 {dp.get('midday',0) + dp.get('afternoon',0):.1f}%（阈值≥35%）"})
        if daily_h >= 1.6:
            tags.append({"tag": "高时长收视户", "why": f"日均有人在看时长约 {daily_h:.1f} 小时/天（阈值≥1.6h/天）"})
        elif 0 < daily_h <= 0.45:
            tags.append({"tag": "轻度短时收看", "why": f"日均有人在看时长约 {daily_h:.2f} 小时/天（阈值≤0.45h/天）"})

        pp = s.get("posture_pct", {})
        ep = s.get("expression_pct", {})
        if pp.get("lying", 0) >= 20:
            tags.append({"tag": "偏好躺卧观看", "why": f"躺卧姿态占观众·秒 {pp['lying']:.1f}%（阈值≥20%）"})
        if ep.get("happy", 0) >= 34:
            tags.append({"tag": "观看情绪偏愉悦", "why": f"「开心」表情占比 {ep['happy']:.1f}%（阈值≥34%）"})
        if ep.get("neutral", 0) >= 62:
            tags.append({"tag": "平静专注型情绪", "why": f"「平静」表情占比 {ep['neutral']:.1f}%（阈值≥62%）"})
        if s.get("phone_gaze_pct", 0) >= 24:
            tags.append({"tag": "手机分心偏多", "why": f"看手机视线占比 {s['phone_gaze_pct']:.1f}%（阈值≥24%）"})
        elif s.get("phone_gaze_pct", 100) <= 12 and s.get("facing_tv_pct", 0) >= 55:
            tags.append({"tag": "少看手机高专注", "why": f"看手机占比仅 {s['phone_gaze_pct']:.1f}%（≤12%）且面向屏幕率 {s['facing_tv_pct']:.1f}%（≥55%）"})
        return tags[:6]

    def _build_hh_summary(
        self, hid: str, hname: str, rows: list[dict], ch_map: dict[str, int],
        labels: dict, genres: dict, window_hours: float,
    ) -> dict[str, Any]:
        pps = sum(int(r["present_person_s"] or 0) for r in rows)
        act_s = sum(int(r["active_seconds"] or 0) for r in rows)
        face_s = sum(int(r["facing_person_s"] or 0) for r in rows)
        phone_s = sum(int(r["phone_gaze_person_s"] or 0) for r in rows)
        dsum = sum(float(r["dist_sum"] or 0) for r in rows)
        dcnt = sum(int(r["dist_cnt"] or 0) for r in rows)
        p_keys = ["p_sit", "p_stand", "p_lie", "p_post_other"]
        e_keys = ["e_happy", "e_neutral", "e_surp", "e_sad", "e_frown", "e_expr_other"]
        denom_pe = max(1, pps)

        posture_pct = {
            label: pct(sum(int(r[k] or 0) for r in rows), denom_pe)
            for k, label in zip(p_keys, ("sitting", "standing", "lying", "other"))
        }
        expression_pct = {
            label: pct(sum(int(r[k] or 0) for r in rows), denom_pe)
            for k, label in zip(e_keys, ("happy", "neutral", "surprised", "sad", "frown", "other"))
        }

        alloc_hh = allocate_100_pct([(c, v) for c, v in ch_map.items() if c != UNLOCKED_KEY])
        ch_sorted = sorted(((c, v) for c, v in ch_map.items() if c != UNLOCKED_KEY), key=lambda kv: (-kv[1], kv[0]))
        top_channels = [
            {
                "channel_key": c, "label": self.label_for(c, labels),
                "share_pct": alloc_hh.get(c, 0.0),
                "viewer_hours": round(v / 3600.0, 2),
            }
            for c, v in ch_sorted[:4]
        ]

        g_sums: dict[str, float] = {}
        for c, v in ch_map.items():
            if c == UNLOCKED_KEY:
                continue
            g = genres.get(c) or "general"
            g_sums[g] = g_sums.get(g, 0.0) + float(v)
        g_alloc = allocate_100_pct(list(g_sums.items()))
        genre_prefs = [
            {"genre": g, "label": GENRE_ZH.get(g, g), "share_pct": g_alloc.get(g, 0.0)}
            for g, _ in sorted(g_sums.items(), key=lambda kv: -kv[1])
        ][:5]

        n_days = max(1.0, window_hours / 24.0)
        hour_active_s = [0] * 24
        hour_people_s = [0] * 24
        dp_sums: dict[str, float] = {}
        for r in rows:
            h_ts = int(r["hour_ts"])
            local_h = time.localtime(h_ts).tm_hour
            hour_active_s[local_h] += int(r["active_seconds"] or 0)
            hour_people_s[local_h] += int(r["present_person_s"] or 0)
            dp_key = self._daypart_for_hour(local_h)
            dp_sums[dp_key] = dp_sums.get(dp_key, 0.0) + float(r["present_person_s"] or 0)

        hourly_curve = []
        for h in range(24):
            act_avg = hour_active_s[h] / n_days
            hourly_curve.append({
                "hour": h,
                "label": f"{h:02d}:00",
                "avg_active_s": round(act_avg, 1),
                "avg_people": round((hour_people_s[h] / n_days) / 3600.0, 3),
            })
        max_hour_act = max(hour_active_s) if max(hour_active_s) > 0 else 1
        hour_intensity = [round(x / float(max_hour_act), 3) for x in hour_active_s]

        daypart_pcts = {k: pct(v, float(pps)) for k, v in dp_sums.items()}
        dayparts = [{"key": dk, "label": dlabel, "pct": daypart_pcts.get(dk, 0.0)} for dk, dlabel, _, _ in DAYPART_DEFS]
        if daypart_pcts.get("other", 0.0) > 0:
            dayparts.append({"key": "other", "label": "其它时段", "pct": daypart_pcts["other"]})
        alloc_dp = allocate_100_pct([(d["key"], d["pct"]) for d in dayparts])
        for d in dayparts:
            d["pct"] = alloc_dp.get(d["key"], 0.0)

        peak_item = max(hourly_curve, key=lambda x: (x["avg_active_s"], -x["hour"])) if act_s > 0 else None
        top_dp = max(dayparts, key=lambda d: d["pct"]) if act_s > 0 else None
        top1_ch = top_channels[0] if top_channels else None

        summary = {
            "household_id": hid,
            "name": hname or hid,
            "viewer_hours": round(pps / 3600.0, 2),
            "active_hours_total": round(act_s / 3600.0, 2),
            "daily_active_hours": round(act_s / (3600.0 * n_days), 2),
            "avg_people_when_active": round(pps / float(act_s), 2) if act_s else 0.0,
            "window_hours": round(window_hours, 2),
            "facing_tv_pct": pct(face_s, pps),
            "phone_gaze_pct": pct(phone_s, pps),
            "avg_distance_m": round(dsum / float(dcnt), 2) if dcnt else None,
            "top_channels": top_channels,
            "top1_share_pct": (top1_ch["share_pct"] if top1_ch else 0.0) or 0.0,
            "top_channel_label": top1_ch["label"] if top1_ch else "-",
            "genre_prefs": genre_prefs,
            "hourly_curve": hourly_curve,
            "hour_intensity": hour_intensity,
            "dayparts": dayparts,
            "daypart_pcts": daypart_pcts,
            "posture_pct": posture_pct,
            "expression_pct": expression_pct,
            "posture_top": _top_dist(posture_pct, POSTURE_ZH, 100.0, 2),
            "expression_top": _top_dist(expression_pct, EXPR_ZH, 100.0, 2),
            "peak_hour_label": (peak_item["label"] + f"（日均活跃 {peak_item['avg_active_s']/60.0:.0f} 分钟）") if peak_item else "暂无",
            "peak_hour_h": peak_item["hour"] if peak_item else None,
            "dominant_daypart_label": (f"{top_dp['label']}（占 {top_dp['pct']:.0f}%）" if top_dp and top_dp["pct"] > 0 else "暂无"),
        }
        tag_objs = self._tags_for_summary(summary)
        summary["tags"] = [t["tag"] for t in tag_objs]
        summary["tag_details"] = tag_objs
        return summary

    def _query_hh_rollups(self, from_ts: int, to_ts: int) -> tuple[dict[str, list[dict]], dict[str, dict[str, int]], dict[str, str], dict, dict]:
        s_h = (int(from_ts) // 3600) * 3600
        e_h = ((int(to_ts) + 3599) // 3600) * 3600
        with self.app._db(write=False) as conn:
            hh_names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM households").fetchall()}
            labels = self.labels_map(conn)
            genres = {r[0]: r[1] for r in conn.execute("SELECT channel_key, COALESCE(genre,'') FROM channel_catalog").fetchall()}
            hh_group: dict[str, list[dict]] = {}
            for r in conn.execute("SELECT * FROM rollup_hh_hour WHERE hour_ts >= ? AND hour_ts < ? ORDER BY household_id, hour_ts", (s_h, e_h)).fetchall():
                d = dict(r)
                hh_group.setdefault(str(d["household_id"]), []).append(d)
            ch_group: dict[str, dict[str, int]] = {}
            for r in conn.execute(
                "SELECT household_id, channel_key, SUM(viewer_person_s) AS vps FROM rollup_hh_channel_hour WHERE hour_ts >= ? AND hour_ts < ? GROUP BY household_id, channel_key",
                (s_h, e_h),
            ).fetchall():
                hid = str(r[0])
                ch_group.setdefault(hid, {})[str(r[1])] = ch_group.get(hid, {}).get(str(r[1]), 0) + int(r[2] or 0)
        return hh_group, ch_group, labels, genres, hh_names

    def households_list(
        self, hours: int = 24, limit: int = 30, offset: int = 0,
        q: str | None = None, sort: str = "watch_desc", tag: str | None = None,
    ) -> dict[str, Any]:
        self.refresh_rollups()
        hours = max(1, min(24 * 14, int(hours)))
        limit = max(1, min(100, int(limit)))
        offset = max(0, int(offset))
        with self.app._db(write=False) as conn:
            _, max_ts = self._fact_bounds(conn)
        to_ts = int(max_ts) + 1 if max_ts is not None else int(time.time())
        from_ts = to_ts - hours * 3600
        window_hours = max(1.0, (to_ts - from_ts) / 3600.0)

        hh_group, ch_group, labels, genres, hh_names = self._query_hh_rollups(from_ts, to_ts)
        items = []
        for hid, rows in hh_group.items():
            s = self._build_hh_summary(hid, hh_names.get(hid, hid), rows, ch_group.get(hid, {}), labels, genres, window_hours)
            if q:
                qs = q.strip().lower()
                if qs and qs not in s["name"].lower() and qs not in s["household_id"].lower():
                    continue
            items.append(s)

        all_tags = sorted({t for s in items for t in s["tags"]})
        if tag:
            t_filter = tag.strip()
            items = [s for s in items if t_filter in s["tags"]]

        if sort == "active_hours":
            items.sort(key=lambda s: (-s["active_hours_total"], s["household_id"]))
        elif sort == "people_scale":
            items.sort(key=lambda s: (-s["avg_people_when_active"], -s["active_hours_total"]))
        elif sort == "phone_high":
            items.sort(key=lambda s: (-s["phone_gaze_pct"], -s["active_hours_total"]))
        elif sort == "happy_high":
            items.sort(key=lambda s: (-s["expression_pct"].get("happy", 0), -s["active_hours_total"]))
        else:
            items.sort(key=lambda s: (-s["daily_active_hours"], -s["viewer_hours"], s["household_id"]))

        total = len(items)
        page_items = items[offset:offset + limit]
        for s in page_items:
            s.pop("hourly_curve", None)
        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "hours": hours,
            "from_ts": from_ts,
            "to_ts": to_ts,
            "total": total,
            "limit": limit,
            "offset": offset,
            "all_tags": all_tags,
            "sort": sort,
            "tag": tag or "",
            "q": q or "",
            "items": page_items,
            "definitions": {
                "daily_active_hours": "有人在场观看的小时数合计 ÷ 窗口天数（与家里有几个人同时看无关）",
                "avg_people_when_active": "观众·秒 ÷ 有人在看秒数（有人看时平均几个人一起看）",
                "hour_intensity": "24 小时各小时平均活跃时长 ÷ 该户自身最高峰小时的值（0~1 之间，用于横向比较每户作息高低峰形状）",
            },
        }

    def household_detail(self, household_id: str, hours: int = 24) -> dict[str, Any]:
        self.refresh_rollups()
        hid = str(household_id or "").strip()
        hours = max(1, min(24 * 14, int(hours)))
        with self.app._db(write=False) as conn:
            _, max_ts = self._fact_bounds(conn)
        to_ts = int(max_ts) + 1 if max_ts is not None else int(time.time())
        from_ts = to_ts - hours * 3600
        window_hours = max(1.0, (to_ts - from_ts) / 3600.0)

        hh_group, ch_group, labels, genres, hh_names = self._query_hh_rollups(from_ts, to_ts)
        rows = hh_group.get(hid)
        if rows is None:
            with self.app._db(write=False) as conn:
                r_hname = conn.execute("SELECT name FROM households WHERE id=?", (hid,)).fetchone()
            if r_hname is None:
                raise ValueError("household not found: " + hid)
            rows, ch_map = [], {}
            hname = str(r_hname[0] or hid)
        else:
            ch_map = ch_group.get(hid, {})
            hname = hh_names.get(hid, hid)

        s = self._build_hh_summary(hid, hname, rows, ch_map, labels, genres, window_hours)
        alloc_all = allocate_100_pct([(cc, vv) for cc, vv in ch_map.items() if cc != UNLOCKED_KEY])
        ch_all = [
            {
                "channel_key": c,
                "label": self.label_for(c, labels),
                "share_pct": alloc_all.get(c, 0.0) if c != UNLOCKED_KEY else None,
                "viewer_hours": round(v / 3600.0, 2),
            }
            for c, v in sorted(ch_map.items(), key=lambda kv: -kv[1])
        ]
        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "hours": hours,
            "from_ts": from_ts,
            "to_ts": to_ts,
            "profile": s,
            "all_channels": ch_all,
            "tag_rules_note": "标签全部由确定性阈值规则计算，tag_details 中给出每条标签的具体依据数字，可由该户聚合数据复核。",
        }


    # ---------------- TAM settings, trends, flow, reach & regional breakdown ----------------

    def get_analytics_settings(self) -> dict[str, Any]:
        with self.app._db(write=False) as conn:
            rows = conn.execute(
                "SELECT k, v FROM server_counters WHERE k IN ('analytics_universe_population','analytics_reach_min_s')"
            ).fetchall()
            kv = {str(r[0]): int(r[1]) for r in rows}
            panel_pop = 0
            for r in conn.execute("SELECT members_json FROM households").fetchall():
                try:
                    m = json.loads(r[0] or "[]")
                    if isinstance(m, list):
                        panel_pop += len(m)
                except Exception:
                    continue
            devices_total = int(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] or 0)
            hh_total = int(conn.execute("SELECT COUNT(*) FROM households").fetchone()[0] or 0)
        uni = max(0, int(kv.get("analytics_universe_population", 0)))
        reach_s = int(kv.get("analytics_reach_min_s", 60))
        if not (1 <= reach_s <= 1800):
            reach_s = 60
        if uni > 0:
            eff_pop, pop_src = uni, "custom_universe"
            pop_note = "人口基数使用管理员设置的推及人口数（universe_population）"
        elif panel_pop > 0:
            eff_pop, pop_src = panel_pop, "household_members"
            pop_note = "人口基数使用各家庭已登记成员（members_json）人数合计；可在「设置基数」改为推及总人口"
        else:
            eff_pop, pop_src = 0, "none"
            pop_note = "尚未设置推及人口且家庭未登记成员，人口收视率%与到达率%暂不计算（终端收视率%仍可用）"
        return {
            "ok": True,
            "universe_population": uni,
            "reach_min_s": reach_s,
            "effective_population": eff_pop,
            "population_source": pop_src,
            "panel_members_population": panel_pop,
            "population_note": pop_note,
            "devices_total": devices_total,
            "households_total": hh_total,
        }

    def update_analytics_settings(
        self, universe_population: int | None = None, reach_min_s: int | None = None,
    ) -> dict[str, Any]:
        updates: list[tuple[str, int]] = []
        if universe_population is not None:
            u = int(universe_population)
            if not (0 <= u <= 100_000_000):
                raise ValueError("universe_population must be between 0 and 100000000 (0=auto panel members)")
            updates.append(("analytics_universe_population", u))
        if reach_min_s is not None:
            r = int(reach_min_s)
            if not (1 <= r <= 1800):
                raise ValueError("reach_min_s must be between 1 and 1800 seconds")
            updates.append(("analytics_reach_min_s", r))
        if updates:
            def _tx(conn):
                for k, v in updates:
                    conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES (?,?)", (k, int(v)))
                return True
            self.app._submit_write(_tx)
        return self.get_analytics_settings()

    def _window_bounds(
        self, from_ts: int | None, to_ts: int | None, hours: int, max_h: int = 24 * 14,
    ) -> tuple[int, int, int]:
        now_s = int(time.time())
        hours = max(1, min(max_h, int(hours)))
        if to_ts is None:
            with self.app._db(write=False) as _c:
                _, _mx = self._fact_bounds(_c)
            to_ts = int(_mx) if _mx is not None else now_s
        if from_ts is None:
            from_ts = int(to_ts) - hours * 3600
        from_ts, to_ts = int(from_ts), int(to_ts)
        if to_ts <= from_ts:
            from_ts, to_ts = to_ts, from_ts
        return from_ts, to_ts, max(1, to_ts - from_ts)

    def trends(
        self, hours: int = 24, from_ts: int | None = None, to_ts: int | None = None,
        bucket_s: int = 0, top_channels: int = 6, channel_keys: list[str] | None = None,
        include_unlocked: bool = False, compare_yesterday: bool = True,
    ) -> dict[str, Any]:
        """Continuous per-channel and total audience history trends from minute rollups (plus yesterday overlay)."""
        self.refresh_rollups()
        from_ts, to_ts, span_s = self._window_bounds(from_ts, to_ts, hours)
        allowed_buckets = (60, 300, 600, 900, 1800, 3600)
        if bucket_s and int(bucket_s) in allowed_buckets:
            bs = int(bucket_s)
        else:
            bs = next((b for b in allowed_buckets if span_s // b <= 288), 3600)
        origin = (from_ts // bs) * bs
        n_buckets = ((to_ts - origin - 1) // bs) + 1 if to_ts > origin else 0
        n_buckets = max(0, min(2000, int(n_buckets)))

        def _load_buckets(conn: sqlite3.Connection, t0: int, t1: int):
            s_min = (t0 // 60) * 60
            e_min = ((t1 + 59) // 60) * 60
            rows = conn.execute(
                "SELECT minute_ts, channel_key, viewer_person_s, device_cnt FROM rollup_minute_channel "
                "WHERE minute_ts >= ? AND minute_ts < ?",
                (s_min, e_min),
            ).fetchall()
            bmap: dict[int, dict[str, Any]] = {}
            ch_tot: dict[str, float] = {}
            for r in rows:
                m_ts = int(r[0])
                if m_ts < t0 or m_ts >= t1:
                    continue
                b_ts = (m_ts // bs) * bs
                ch = str(r[1])
                slot = bmap.get(b_ts)
                if slot is None:
                    slot = {"min_set": set(), "vps_all": 0.0, "vps_ident": 0.0, "ch_vps": {}, "ch_dcs": {}}
                    bmap[b_ts] = slot
                slot["min_set"].add(m_ts)
                vps = float(r[2] or 0.0)
                dcs = float(r[3] or 0.0)
                slot["vps_all"] += vps
                slot["ch_vps"][ch] = slot["ch_vps"].get(ch, 0.0) + vps
                slot["ch_dcs"][ch] = slot["ch_dcs"].get(ch, 0.0) + dcs
                if ch != UNLOCKED_KEY:
                    slot["vps_ident"] += vps
                    ch_tot[ch] = ch_tot.get(ch, 0.0) + vps
            return bmap, ch_tot

        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            dev_total = int(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] or 0)
            bmap, ch_tot = _load_buckets(conn, from_ts, to_ts)
            ymap, _ = _load_buckets(conn, from_ts - 86400, to_ts - 86400) if compare_yesterday else ({}, {})

        series_keys: list[str] = []
        for c in sorted(ch_tot.keys(), key=lambda k: -ch_tot[k])[: max(1, min(12, int(top_channels)))]:
            if c != UNLOCKED_KEY and c not in series_keys:
                series_keys.append(c)
        for c in (channel_keys or []):
            c_s = str(c or "").strip()
            if c_s and (include_unlocked or c_s != UNLOCKED_KEY) and c_s not in series_keys and len(series_keys) < 16:
                series_keys.append(c_s)
        if include_unlocked and UNLOCKED_KEY not in series_keys and UNLOCKED_KEY in ch_tot:
            series_keys.append(UNLOCKED_KEY)

        ts_list: list[int] = []
        total_people: list[float | None] = []
        ident_people: list[float | None] = []
        y_total: list[float | None] = []
        ch_people: dict[str, list[float | None]] = {ch: [] for ch in series_keys}
        ch_shares: dict[str, list[float | None]] = {ch: [] for ch in series_keys}
        ch_tratings: dict[str, list[float | None]] = {ch: [] for ch in series_keys}
        y_ch_people: dict[str, list[float | None]] = {ch: [] for ch in series_keys}

        sum_vps_all = 0.0
        sum_covered_s = 0
        sum_y_vps = 0.0
        sum_y_cov_s = 0
        peak_v = 0.0
        peak_ts = None
        ch_vps_sum = {ch: 0.0 for ch in series_keys}

        for i in range(n_buckets):
            b_ts = origin + i * bs
            ts_list.append(b_ts)
            s = bmap.get(b_ts)
            cov_s = (len(s["min_set"]) * 60) if s else 0
            if s and cov_s > 0:
                tv = s["vps_all"] / cov_s
                total_people.append(round(tv, 2))
                ident_people.append(round(s["vps_ident"] / cov_s, 2))
                sum_vps_all += s["vps_all"]
                sum_covered_s += cov_s
                if tv > peak_v:
                    peak_v = tv
                    peak_ts = b_ts
                for ch in series_keys:
                    cv = s["ch_vps"].get(ch, 0.0)
                    ch_vps_sum[ch] += cv
                    ch_people[ch].append(round(cv / cov_s, 2))
                    ch_shares[ch].append(None if ch == UNLOCKED_KEY else pct(cv, s["vps_ident"]))
                    adc = (s["ch_dcs"].get(ch, 0.0) * 60.0) / cov_s
                    ch_tratings[ch].append(pct(adc, dev_total) if dev_total > 0 else None)
            else:
                total_people.append(None)
                ident_people.append(None)
                for ch in series_keys:
                    ch_people[ch].append(None)
                    ch_shares[ch].append(None)
                    ch_tratings[ch].append(None)

            ys = ymap.get(b_ts - 86400) if compare_yesterday else None
            ycov = (len(ys["min_set"]) * 60) if ys else 0
            if ys and ycov > 0:
                y_total.append(round(ys["vps_all"] / ycov, 2))
                sum_y_vps += ys["vps_all"]
                sum_y_cov_s += ycov
                for ch in series_keys:
                    y_ch_people[ch].append(round(ys["ch_vps"].get(ch, 0.0) / ycov, 2))
            else:
                y_total.append(None)
                for ch in series_keys:
                    y_ch_people[ch].append(None)

        series_meta = []
        for ch in series_keys:
            vps = ch_vps_sum[ch]
            series_meta.append({
                "channel_key": ch,
                "label": self.label_for(ch, labels),
                "is_unlocked": ch == UNLOCKED_KEY,
                "avg_people": round(vps / float(sum_covered_s), 2) if sum_covered_s else 0.0,
                "viewer_hours": round(vps / 3600.0, 2),
            })

        avg_tot = round(sum_vps_all / sum_covered_s, 2) if sum_covered_s else 0.0
        y_avg_tot = round(sum_y_vps / sum_y_cov_s, 2) if sum_y_cov_s else None
        chg_pct = round((avg_tot - y_avg_tot) / y_avg_tot * 100.0, 2) if (y_avg_tot and y_avg_tot > 0) else None

        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "from_ts": from_ts,
            "to_ts": to_ts,
            "bucket_s": bs,
            "devices_total": dev_total,
            "ts": ts_list,
            "labels": [time.strftime("%m-%d %H:%M" if span_s > 86400 else "%H:%M", time.localtime(t)) for t in ts_list],
            "series": series_meta,
            "total_people": total_people,
            "ident_people": ident_people,
            "ch_people": ch_people,
            "ch_shares": ch_shares,
            "ch_ratings_terminal": ch_tratings,
            "yesterday": {
                "available": any(v is not None for v in y_total),
                "total_people": y_total,
                "ch_people": y_ch_people,
            },
            "summary": {
                "avg_total_people": avg_tot,
                "peak_total_people": round(peak_v, 2),
                "peak_ts": peak_ts,
                "peak_label": time.strftime("%m-%d %H:%M", time.localtime(peak_ts)) if peak_ts else None,
                "total_viewer_hours": round(sum_vps_all / 3600.0, 2),
                "covered_s": sum_covered_s,
                "yesterday_avg_total_people": y_avg_tot,
                "change_vs_yesterday_pct": chg_pct,
            },
            "note": "曲线基于分钟预聚合表（完整请求窗口）：每桶平均人数 = 桶内观众·秒 ÷ 桶内实际有数据的分钟秒数（无数据空桶断线）。人数含未锁定频道的全部在场人数；终端收视率% = 该桶频道平均设备数 ÷ 在册终端总数；份额%在该桶已锁定频道内计算；昨日同时段平移 86400 秒对齐。",
        }

    def _scan_raw_viewer_stats(
        self, conn: sqlite3.Connection, start_s: int, end_s: int, reach_min_s: int, max_gap_s: int = 10,
    ) -> dict[str, Any]:
        """Single streaming pass ordered by viewer -> O(1) per-viewer state, exact Reach/ATV/stay/switch flow.

        Brief UNLOCKED_KEY rows (channel_id=None during audio-fingerprint gaps) do NOT break continuous
        viewing bouts on an identified channel and do NOT count as channel switches, while their seconds
        are never credited to any specific channel's stay duration.
        """
        cur = conn.execute(
            "SELECT device_id, session_id, viewer_key, channel_key, ts_sec FROM fact_viewer_second "
            "WHERE present = 1 AND ts_sec >= ? AND ts_sec < ? "
            "ORDER BY device_id, session_id, viewer_key, ts_sec",
            (int(start_s), int(end_s)),
        )
        ch_person_s: dict[str, int] = {}
        ch_viewers: dict[str, int] = {}
        ch_reach_cnt: dict[str, int] = {}
        ch_reach_ts: dict[str, array] = {}
        ch_stay_durs: dict[str, array] = {}
        switch_in: dict[str, int] = {}
        switch_out: dict[str, int] = {}
        flows: dict[tuple[str, str], int] = {}

        all_reach_ts = array("I")
        tot_viewers = 0
        cur_vk = None
        v_ch_s: dict[str, int] = {}
        v_tot_s = 0
        bout_ch = None
        bout_n = 0
        last_ident_ch = None
        last_ident_ts = None

        def _close_bout(ch_v: str | None, n_v: int):
            if ch_v is not None and ch_v != UNLOCKED_KEY and n_v > 0:
                arr = ch_stay_durs.get(ch_v)
                if arr is None:
                    arr = array("I")
                    ch_stay_durs[ch_v] = arr
                arr.append(n_v)

        def _flush_viewer():
            nonlocal v_ch_s, v_tot_s, bout_ch, bout_n, last_ident_ch, last_ident_ts, tot_viewers
            if cur_vk is None:
                return
            tot_viewers += 1
            _close_bout(bout_ch, bout_n)
            for ch, s in v_ch_s.items():
                ch_person_s[ch] = ch_person_s.get(ch, 0) + s
                ch_viewers[ch] = ch_viewers.get(ch, 0) + 1
                if s >= reach_min_s:
                    ch_reach_cnt[ch] = ch_reach_cnt.get(ch, 0) + 1
            v_ch_s = {}
            v_tot_s = 0
            bout_ch = None
            bout_n = 0
            last_ident_ch = None
            last_ident_ts = None

        try:
            for r in cur:
                vk = (r[0], r[1], r[2])
                ch = str(r[3])
                ts = int(r[4])
                if vk != cur_vk:
                    _flush_viewer()
                    cur_vk = vk

                # Any-TV presence accumulates toward overall reach even when channel is temporarily unlocked
                v_tot_s += 1
                if v_tot_s == reach_min_s:
                    all_reach_ts.append(ts)

                if ch == UNLOCKED_KEY:
                    # Keep bout and last identified channel untouched across brief recognition gaps
                    continue

                s_new = v_ch_s.get(ch, 0) + 1
                v_ch_s[ch] = s_new
                if s_new == reach_min_s:
                    arr = ch_reach_ts.get(ch)
                    if arr is None:
                        arr = array("I")
                        ch_reach_ts[ch] = arr
                    arr.append(ts)

                # Continuous stay bout on same identified channel bridged over gaps <= max_gap_s
                if bout_ch != ch or last_ident_ts is None or (ts - last_ident_ts) > max_gap_s:
                    _close_bout(bout_ch, bout_n)
                    bout_ch = ch
                    bout_n = 1
                else:
                    bout_n += 1

                # Channel switch if previous identified channel differs and gap <= max_gap_s
                if (
                    last_ident_ch is not None and last_ident_ts is not None
                    and ch != last_ident_ch and (ts - last_ident_ts) <= max_gap_s
                ):
                    switch_out[last_ident_ch] = switch_out.get(last_ident_ch, 0) + 1
                    switch_in[ch] = switch_in.get(ch, 0) + 1
                    flows[(last_ident_ch, ch)] = flows.get((last_ident_ch, ch), 0) + 1

                last_ident_ch = ch
                last_ident_ts = ts
            _flush_viewer()
        finally:
            cur.close()

        stay_stats: dict[str, dict[str, Any]] = {}
        for ch, arr in ch_stay_durs.items():
            if arr:
                sa = sorted(arr)
                n = len(sa)
                mean_s = sum(sa) / float(n)
                med_s = float(sa[n // 2]) if n % 2 else (sa[n // 2 - 1] + sa[n // 2]) / 2.0
                stay_stats[ch] = {
                    "bouts": n,
                    "avg_stay_min": round(mean_s / 60.0, 2),
                    "median_stay_min": round(med_s / 60.0, 2),
                }

        labels = self.labels_map(conn)
        top_flows = sorted(flows.items(), key=lambda kv: -kv[1])[:15]
        flows_list = [
            {"from_key": a, "from_label": self.label_for(a, labels),
             "to_key": b, "to_label": self.label_for(b, labels), "count": cnt}
            for (a, b), cnt in top_flows
        ]
        tot_sw = sum(switch_out.values())
        return {
            "ch_person_s": ch_person_s,
            "ch_viewers": ch_viewers,
            "ch_reach_cnt": ch_reach_cnt,
            "ch_reach_ts": ch_reach_ts,
            "stay_stats": stay_stats,
            "switch_in": switch_in,
            "switch_out": switch_out,
            "flows_top": flows_list,
            "total_switches": tot_sw,
            "all_reach_ts_sorted": sorted(all_reach_ts),
            "total_distinct_viewers": tot_viewers,
            "total_present_person_s": sum(ch_person_s.values()),
        }

    def audience_metrics(
        self, hours: int = 24, from_ts: int | None = None, to_ts: int | None = None, reach_min_s: int | None = None,
    ) -> dict[str, Any]:
        """Industry-aligned TV audience measurement metrics (GB/T 30350 / TAM + broadcast big-data terminal RTG)."""
        self.refresh_rollups()
        from_ts, to_ts, span_s = self._window_bounds(from_ts, to_ts, hours)
        st = self.get_analytics_settings()
        rms = int(reach_min_s) if reach_min_s is not None else int(st["reach_min_s"])
        if not (1 <= rms <= 1800):
            rms = int(st["reach_min_s"])
        pop = int(st["effective_population"])
        pop_is_custom = st["population_source"] == "custom_universe"
        dev_total = int(st["devices_total"])
        hh_total = int(st["households_total"])

        s_min = (from_ts // 60) * 60
        e_min = ((to_ts + 59) // 60) * 60
        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            genres = {r[0]: r[1] for r in conn.execute("SELECT channel_key, genre FROM channel_catalog").fetchall()}
            cov_min_row = conn.execute(
                "SELECT COUNT(DISTINCT minute_ts) FROM rollup_minute_channel WHERE minute_ts >= ? AND minute_ts < ?",
                (s_min, e_min),
            ).fetchone()
            cov_min_cnt = int(cov_min_row[0] or 0)
            covered_s = cov_min_cnt * 60 if cov_min_cnt > 0 else span_s

            ch_full_rows = conn.execute(
                """
                SELECT channel_key,
                    SUM(viewer_person_s) AS vps,
                    SUM(device_cnt) AS dcs,
                    SUM(ad_person_s) AS ad_s,
                    SUM(prog_person_s) AS prog_s,
                    SUM(ad_gaze_tv_person_s) AS ad_gaze,
                    SUM(prog_gaze_tv_person_s) AS prog_gaze,
                    SUM(phone_gaze_person_s) AS ph_s,
                    SUM(facing_person_s) AS face_s,
                    MAX(peak_concurrent) AS pk_max
                FROM rollup_minute_channel
                WHERE minute_ts >= ? AND minute_ts < ?
                GROUP BY channel_key
                """,
                (s_min, e_min),
            ).fetchall()

            f_min, f_max = self._fact_bounds(conn)
            raw_s = max(from_ts, f_min) if f_min is not None else None
            raw_e = min(to_ts, int(f_max) + 1) if f_max is not None else None
            scan = None
            hh_reach_by_ch: dict[str, int] = {}
            hh_reach_all = 0
            if raw_s is not None and raw_e is not None and raw_e > raw_s:
                scan = self._scan_raw_viewer_stats(conn, raw_s, raw_e, rms)
                for hr in conn.execute(
                    "SELECT channel_key, COUNT(*) FROM (SELECT channel_key, household_id FROM fact_viewer_second "
                    "WHERE present=1 AND ts_sec >= ? AND ts_sec < ? GROUP BY channel_key, household_id HAVING COUNT(*) >= ?) "
                    "GROUP BY channel_key",
                    (raw_s, raw_e, rms),
                ).fetchall():
                    hh_reach_by_ch[str(hr[0])] = int(hr[1] or 0)
                hh_reach_all = int(conn.execute(
                    "SELECT COUNT(*) FROM (SELECT household_id FROM fact_viewer_second "
                    "WHERE present=1 AND ts_sec >= ? AND ts_sec < ? GROUP BY household_id HAVING COUNT(*) >= ?)",
                    (raw_s, raw_e, rms),
                ).fetchone()[0] or 0)

            act_hh_row = conn.execute(
                "SELECT COUNT(*) FROM (SELECT household_id FROM rollup_hh_hour WHERE hour_ts >= ? AND hour_ts < ? "
                "GROUP BY household_id HAVING SUM(active_seconds) >= ?)",
                ((from_ts // 3600) * 3600, e_min, rms),
            ).fetchone()
            act_hh_win = int(act_hh_row[0] or 0)

        fmap: dict[str, dict[str, float]] = {}
        for r in ch_full_rows:
            fmap[str(r[0])] = {
                "vps": float(r[1] or 0.0), "dcs": float(r[2] or 0.0),
                "ad_s": float(r[3] or 0.0), "prog_s": float(r[4] or 0.0),
                "ad_gaze": float(r[5] or 0.0), "prog_gaze": float(r[6] or 0.0),
                "ph_s": float(r[7] or 0.0), "face_s": float(r[8] or 0.0), "pk": float(r[9] or 0.0),
            }

        alloc_sh = allocate_100_pct([(ch, v["vps"]) for ch, v in fmap.items() if ch != UNLOCKED_KEY and v["vps"] > 0])
        total_vps_full = sum(v["vps"] for v in fmap.values())
        out = []
        for ch, fv in fmap.items():
            if fv["vps"] <= 0 and (scan is None or ch not in (scan["ch_person_s"] or {})):
                continue
            avg_p = fv["vps"] / float(max(60, covered_s))
            avg_dev = fv["dcs"] * 60.0 / float(max(60, covered_s))
            ad_s, prog_s = fv["ad_s"], fv["prog_s"]
            ad_att = pct(fv["ad_gaze"], ad_s) if ad_s > 0 else None
            prog_att = pct(fv["prog_gaze"], prog_s) if prog_s > 0 else None
            delta_pp = round(prog_att - ad_att, 2) if (ad_att is not None and prog_att is not None) else None

            r_ps = int(scan["ch_person_s"].get(ch, 0)) if scan else 0
            r_vw = int(scan["ch_viewers"].get(ch, 0)) if scan else 0
            r_rc = int(scan["ch_reach_cnt"].get(ch, 0)) if scan else 0
            sst = (scan["stay_stats"].get(ch) if scan else None) or {}
            sw_in = int(scan["switch_in"].get(ch, 0)) if scan else 0
            sw_out = int(scan["switch_out"].get(ch, 0)) if scan else 0

            out.append({
                "channel_key": ch,
                "label": self.label_for(ch, labels),
                "genre": GENRE_ZH.get(str(genres.get(ch) or ""), str(genres.get(ch) or "未分类")),
                "is_unlocked": ch == UNLOCKED_KEY,
                "avg_concurrent_people": round(avg_p, 2),
                "peak_concurrent_people": round(fv["pk"], 1),
                "share_pct": alloc_sh.get(ch) if ch != UNLOCKED_KEY else None,
                "share_of_all_present_pct": pct(fv["vps"], total_vps_full),
                "viewer_hours": round(fv["vps"] / 3600.0, 2),
                "rating_terminal_pct": pct(avg_dev, dev_total) if dev_total > 0 else None,
                "rating_pop_pct": pct(avg_p, pop) if pop > 0 else None,
                "avg_devices": round(avg_dev, 2),
                "raw_viewers": r_vw,
                "reach_viewers": r_rc,
                "reach_rate_pct": pct(r_rc, pop) if (pop > 0 and pop_is_custom) else None,
                "reach_households": int(hh_reach_by_ch.get(ch, 0)) if ch != UNLOCKED_KEY else 0,
                "reach_hh_pct": pct(hh_reach_by_ch.get(ch, 0), hh_total) if (hh_total > 0 and ch != UNLOCKED_KEY) else None,
                "atv_minutes": round(r_ps / 60.0 / r_vw, 2) if r_vw > 0 else None,
                "avg_stay_min": sst.get("avg_stay_min"),
                "median_stay_min": sst.get("median_stay_min"),
                "switch_in": sw_in,
                "switch_out": sw_out,
                "net_switch": sw_in - sw_out,
                "facing_tv_pct": pct(fv["face_s"], fv["vps"]),
                "phone_gaze_pct": pct(fv["ph_s"], fv["vps"]),
                "ad_share_pct": pct(ad_s, ad_s + prog_s),
                "ad_attention_pct": None if ch == UNLOCKED_KEY else ad_att,
                "prog_attention_pct": None if ch == UNLOCKED_KEY else prog_att,
                "prog_minus_ad_pp": None if ch == UNLOCKED_KEY else delta_pp,
            })
        out.sort(key=lambda x: (-x["avg_concurrent_people"], x["channel_key"]))

        reach_curve: dict[str, Any] = {"available": False, "step_s": 0, "points": []}
        if scan and raw_s is not None and raw_e is not None and raw_e > raw_s:
            raw_span = raw_e - raw_s
            step = max(60, ((raw_span // 36) + 59) // 60 * 60)
            top5 = [r["channel_key"] for r in out if not r["is_unlocked"]][:5]
            ch_sorted_reach = {ch: sorted(scan["ch_reach_ts"].get(ch, array("I"))) for ch in top5}
            sorted_all = scan["all_reach_ts_sorted"]
            pts = []
            t = ((raw_s + step - 1) // step) * step
            while t <= raw_e and len(pts) < 200:
                pts.append({
                    "ts": t,
                    "label": time.strftime("%H:%M", time.localtime(t)),
                    "total_reach": bisect_right(sorted_all, t),
                    "channels": {ch: bisect_right(ch_sorted_reach[ch], t) for ch in top5},
                })
                t += step
            if not pts or pts[-1]["ts"] < raw_e:
                pts.append({
                    "ts": raw_e,
                    "label": time.strftime("%H:%M", time.localtime(raw_e)),
                    "total_reach": bisect_right(sorted_all, raw_e),
                    "channels": {ch: bisect_right(ch_sorted_reach[ch], raw_e) for ch in top5},
                })
            reach_curve = {
                "available": True,
                "step_s": step,
                "reach_min_s": rms,
                "series": [{"channel_key": ch, "label": self.label_for(ch, labels)} for ch in top5],
                "points": pts,
            }

        tot_ad_s = sum(v["ad_s"] for k, v in fmap.items() if k != UNLOCKED_KEY)
        tot_prog_s = sum(v["prog_s"] for k, v in fmap.items() if k != UNLOCKED_KEY)
        tot_ad_g = sum(v["ad_gaze"] for k, v in fmap.items() if k != UNLOCKED_KEY)
        tot_prog_g = sum(v["prog_gaze"] for k, v in fmap.items() if k != UNLOCKED_KEY)
        ad_att_g = pct(tot_ad_g, tot_ad_s) if tot_ad_s > 0 else None
        prog_att_g = pct(tot_prog_g, tot_prog_s) if tot_prog_s > 0 else None

        days = span_s / 86400.0
        summary = {
            "total_avg_people": round(total_vps_full / float(max(60, covered_s)), 2),
            "tr_pop_pct": round(sum(r["rating_pop_pct"] or 0.0 for r in out if not r["is_unlocked"]), 2) if pop > 0 else None,
            "tr_terminal_pct": round(sum(r["rating_terminal_pct"] or 0.0 for r in out if not r["is_unlocked"]), 2) if dev_total > 0 else None,
            "active_households_window": act_hh_win,
            "hut_household_pct": pct(act_hh_win, hh_total) if hh_total > 0 else None,
            "households_total": hh_total,
            "total_viewer_hours": round(total_vps_full / 3600.0, 2),
            "per_capita_daily_min": round(total_vps_full / 60.0 / max(1e-6, days) / pop, 2) if pop > 0 else None,
            "raw_distinct_viewers": int(scan["total_distinct_viewers"]) if scan else 0,
            "raw_reach_viewers": len(scan["all_reach_ts_sorted"]) if scan else 0,
            "raw_reach_rate_pct": (pct(len(scan["all_reach_ts_sorted"]), pop) if (pop > 0 and pop_is_custom) else None) if scan else None,
            "raw_reach_households": hh_reach_all if scan else 0,
            "raw_reach_hh_pct": pct(hh_reach_all, hh_total) if (scan and hh_total > 0) else None,
            "raw_atv_minutes": round(scan["total_present_person_s"] / 60.0 / scan["total_distinct_viewers"], 2) if (scan and scan["total_distinct_viewers"] > 0) else None,
            "prog_attention_pct": prog_att_g,
            "ad_attention_pct": ad_att_g,
            "prog_minus_ad_pp": round(prog_att_g - ad_att_g, 2) if (ad_att_g is not None and prog_att_g is not None) else None,
            "total_switches": int(scan["total_switches"]) if scan else 0,
        }

        raw_cov = None
        if raw_s is not None and raw_e is not None and raw_e > raw_s:
            raw_cov = {
                "from_ts": raw_s, "to_ts": raw_e, "span_s": raw_e - raw_s,
                "from_label": time.strftime("%m-%d %H:%M", time.localtime(raw_s)),
                "to_label": time.strftime("%m-%d %H:%M", time.localtime(raw_e)),
                "coverage_pct_of_requested": pct(raw_e - raw_s, span_s),
            }

        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "from_ts": from_ts,
            "to_ts": to_ts,
            "span_s": span_s,
            "covered_s": covered_s,
            "reach_min_s": rms,
            "settings": st,
            "raw_window": raw_cov,
            "summary": summary,
            "channels": out,
            "flows_top": scan["flows_top"] if scan else [],
            "reach_curve": reach_curve,
            "definitions": {
                "share_pct": "收视份额 Share% = 该频道观众·秒 ÷ 同时段所有已锁定频道观众·秒（合计 100%，未锁定频道单列）。",
                "rating_pop_pct": f"人口收视率 Rating% = 平均同时观看人数 ÷ 人口基数（当前 {pop or '未设'}，来源 {st['population_source']}）× 100%。",
                "tr_pop_pct": "总收视率 TR = 各已识别频道人口收视率之和（对应国标总收视率定义）。",
                "rating_terminal_pct": "终端收视率% = 该频道平均同时观看终端数 ÷ 在册可采集终端总数 × 100%（参考广电收视大数据行业标准 RTG 终端口径）。",
                "hut_household_pct": f"窗口内有效收视家庭占比 = 窗口累计观看 ≥{rms}s 的家庭数 ÷ 在册覆盖家庭总数 × 100%（家庭小时汇总全窗口去重）。",
                "reach": f"家庭有效到达 Reach_HH = 逐秒明细覆盖窗口内累计观看该频道 ≥{rms}s 的去重家庭数（household_id），家庭到达率 = 到达家庭数 ÷ 覆盖家庭总数（同口径恒 ≤100%）。reach_viewers 为去重观看标识（设备+会话+viewer_key）数，因同一人跨设备/会话可产生多个标识，人口到达率 Reach% 仅在显式设置推及总人口后计算。",
                "atv_minutes": "观众人均收视时长 ATV = 逐秒明细窗口内该频道观众·秒 ÷ 60 ÷ 看过该频道的去重观众数。",
                "per_capita_daily_min": "人均日收视时长（全人口摊薄）= 窗口总收视分钟 ÷ 窗口天数 ÷ 人口基数（含未观看人口，GB/T 30350 A.2 口径）。",
                "stay": "单次连续驻留 = 同一观众在同一已识别频道连续观看段（相邻已识别在场记录间隔 ≤10s 桥接为同一段；短暂未锁定秒不计入频道驻留秒数也不打断驻留，跨频道或超过 10s 中断另起一段）。",
                "flow": "换台流入/流出 = 同一观众相邻已识别频道记录间隔 ≤10s 且频道不同（中间短暂未锁定不清零）的切换人次；净流入 = 流入 − 流出。",
                "ad_attention": "广告/节目注意力率 = 对应 content_type 的在场秒中视线 gaze_target=='tv' 的比例（与板端 industry_metrics.py 口径一致）；注意力差单位为百分点。",
            },
        }

    def regions_breakdown(
        self, hours: int = 24, from_ts: int | None = None, to_ts: int | None = None, top_channels: int = 3,
    ) -> dict[str, Any]:
        self.refresh_rollups()
        from_ts, to_ts, span_s = self._window_bounds(from_ts, to_ts, hours)
        with self.app._db(write=False) as conn:
            labels = self.labels_map(conn)
            f_min, f_max = self._fact_bounds(conn)
            raw_s = max(from_ts, f_min) if f_min is not None else from_ts
            raw_e = min(to_ts, int(f_max) + 1) if f_max is not None else to_ts
            if raw_e <= raw_s:
                return {"ok": True, "mock_mode": bool(getattr(self.app, "mock_mode", False)), "available": False, "regions": [], "raw_window": None}
            rows = conn.execute(
                "SELECT COALESCE(NULLIF(TRIM(h.location), ''), '未填写地区') AS region, f.channel_key, SUM(f.present) AS person_s "
                "FROM fact_viewer_second f LEFT JOIN households h ON h.id = f.household_id "
                "WHERE f.present = 1 AND f.ts_sec >= ? AND f.ts_sec < ? GROUP BY region, f.channel_key",
                (raw_s, raw_e),
            ).fetchall()
            hh_rows = conn.execute(
                "SELECT COALESCE(NULLIF(TRIM(h.location), ''), '未填写地区') AS region, COUNT(DISTINCT f.household_id) "
                "FROM fact_viewer_second f LEFT JOIN households h ON h.id = f.household_id "
                "WHERE f.present = 1 AND f.ts_sec >= ? AND f.ts_sec < ? GROUP BY region",
                (raw_s, raw_e),
            ).fetchall()
            ts_cov_row = conn.execute(
                "SELECT COUNT(DISTINCT ts_sec) FROM fact_viewer_second WHERE present=1 AND ts_sec >= ? AND ts_sec < ?",
                (raw_s, raw_e),
            ).fetchone()
        cov_s = max(1, int(ts_cov_row[0] or 1))

        reg_ch: dict[str, dict[str, float]] = {}
        reg_total: dict[str, float] = {}
        for r in rows:
            reg = str(r[0])
            ch = str(r[1])
            ps = float(r[2] or 0)
            slot = reg_ch.setdefault(reg, {})
            slot[ch] = slot.get(ch, 0.0) + ps
            reg_total[reg] = reg_total.get(reg, 0.0) + ps
        hh_by_reg = {str(r[0]): int(r[1] or 0) for r in hh_rows}
        grand = sum(reg_total.values())

        out = []
        for reg, tot in sorted(reg_total.items(), key=lambda kv: -kv[1]):
            cm = reg_ch.get(reg, {})
            alloc = allocate_100_pct([(k, v) for k, v in cm.items() if k != UNLOCKED_KEY])
            top_c = sorted([(k, v) for k, v in cm.items() if k != UNLOCKED_KEY and v > 0], key=lambda kv: -kv[1])[: max(1, min(5, int(top_channels)))]
            out.append({
                "region": reg,
                "avg_people": round(tot / float(cov_s), 2),
                "viewer_hours": round(tot / 3600.0, 2),
                "share_of_present_pct": pct(tot, grand),
                "households_active": hh_by_reg.get(reg, 0),
                "top_channels": [{"channel_key": k, "label": self.label_for(k, labels), "share_pct": alloc.get(k, 0.0)} for k, v in top_c],
            })
        return {
            "ok": True,
            "mock_mode": bool(getattr(self.app, "mock_mode", False)),
            "available": True,
            "raw_window": {"from_ts": raw_s, "to_ts": raw_e, "span_s": raw_e - raw_s, "covered_s": cov_s},
            "regions": out,
            "note": "地区分布按 households.location 聚合（基于逐秒明细覆盖窗口）；未填写地区的家庭归入「未填写地区」。",
        }
