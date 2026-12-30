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
)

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

            if force or done_min <= 0 or done_min < target_end - 30 * 60:
                start_min = max(first_min, min(done_min if done_min > 0 else target_end, target_end) - 15 * 60) if (force and done_min > 0) else (
                    first_min if (done_min <= 0 and target_end - first_min <= 6 * 3600) else max(first_min, target_end - 6 * 3600)
                )
            else:
                # Routine refresh on rev change: overlap last 15 minutes for late arrivals
                start_min = max(first_min, min(done_min, target_end) - 15 * 60)
            chunk_end = min(target_end, start_min + 30 * 60)
            if chunk_end <= start_min:
                conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', ?)", (int(max(done_min, target_end)),))
                return False

            s_sec, e_sec = int(start_min), int(chunk_end)
            conn.execute("DELETE FROM rollup_minute_channel WHERE minute_ts >= ? AND minute_ts < ?", (s_sec, e_sec))

            rows = conn.execute(
                """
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
                    COUNT(DISTINCT CASE WHEN f.present=1 THEN f.device_id END) AS dcnt_dev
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

            cols = ("minute_ts,channel_key,viewer_person_s,facing_person_s,gaze_tv_person_s,phone_gaze_person_s,"
                    "dist_sum,dist_cnt,p_sit,p_stand,p_lie,p_post_other,"
                    "e_happy,e_neutral,e_surp,e_sad,e_frown,e_expr_other,"
                    "viewers_distinct,household_cnt,device_cnt,peak_concurrent")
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
                ))
            if ins_rows:
                conn.executemany(
                    f"INSERT INTO rollup_minute_channel ({cols}) VALUES (" + ",".join(["?"] * 22) + ")",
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
                cand = conn.execute("SELECT ts_sec, COUNT(*) AS c FROM fact_viewer_second WHERE ts_sec BETWEEN ? AND ? GROUP BY ts_sec ORDER BY ts_sec DESC", (max_ts - 4, max_ts)).fetchall()
                if cand:
                    max_c = max(int(r[1]) for r in cand)
                    pick = next((int(r[0]) for r in cand if int(r[1]) >= 0.6 * max_c), int(cand[0][0]))
                    snapshot_ts = pick
                else:
                    snapshot_ts = max_ts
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

        top_ch = None
        alloc_p = allocate_100_pct([(str(ch), int(cnt)) for ch, cnt in snap_rows])
        snap_list = []
        for ch, cnt in snap_rows:
            ch_s = str(ch)
            lbl = self.label_for(ch_s, labels)
            item = {"channel_key": ch_s, "label": lbl, "people": int(cnt), "people_pct": alloc_p.get(ch_s, 0.0)}
            snap_list.append(item)
        if snap_list:
            top_ch = snap_list[0]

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
                "current_viewers_latest_second": "最新一个有数据秒桶内、在场标记为真的人员数（按设备+会话+viewer_key 去重；单设备一人一秒只计一次）",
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
