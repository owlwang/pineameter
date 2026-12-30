from __future__ import annotations

"""SQLite WAL persistence with thread-safe writes, read-only mode and CSV export.

Pure stdlib sqlite3: runs on both Mac (tests) and PineaCAM board.
"""

import csv
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterable, Mapping


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    started_at_ms INTEGER NOT NULL,
    ended_at_ms INTEGER,
    consent_ack INTEGER NOT NULL DEFAULT 1,
    app_version TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS playback_segments (
    segment_id TEXT PRIMARY KEY,
    session_id TEXT,
    channel_id TEXT,
    channel_name TEXT,
    content_type TEXT,
    creative_id TEXT,
    title TEXT,
    brand TEXT,
    start_ts_ms INTEGER NOT NULL,
    end_ts_ms INTEGER,
    start_offset_ms INTEGER,
    end_reason TEXT,
    score REAL,
    source TEXT,
    audio_state TEXT,
    start_method TEXT
);
CREATE INDEX IF NOT EXISTS idx_playback_time ON playback_segments(start_ts_ms, end_ts_ms);
CREATE TABLE IF NOT EXISTS viewer_seconds (
    session_id TEXT NOT NULL DEFAULT '',
    ts_sec INTEGER NOT NULL,
    viewer_key TEXT NOT NULL,
    present INTEGER,
    posture TEXT,
    facing_tv INTEGER,
    gaze_target TEXT,
    activity TEXT,
    expression TEXT,
    confidence REAL,
    evidence_source TEXT,
    channel_id TEXT,
    content_type TEXT,
    creative_id TEXT,
    audio_state TEXT,
    provisional INTEGER,
    PRIMARY KEY (session_id, ts_sec, viewer_key)
);
CREATE INDEX IF NOT EXISTS idx_vs_session_ts ON viewer_seconds(session_id, ts_sec);
CREATE TABLE IF NOT EXISTS viewer_second_extra (
    session_id TEXT NOT NULL DEFAULT '',
    ts_sec INTEGER NOT NULL,
    viewer_key TEXT NOT NULL,
    member_label TEXT,
    distance_m REAL,
    sound_activity TEXT,
    PRIMARY KEY (session_id, ts_sec, viewer_key)
);
CREATE INDEX IF NOT EXISTS idx_vse_session_ts ON viewer_second_extra(session_id, ts_sec);
CREATE TABLE IF NOT EXISTS ad_reports (
    ad_event_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    creative_id TEXT,
    title TEXT,
    brand TEXT,
    channel_id TEXT,
    start_ts_ms INTEGER,
    end_ts_ms INTEGER,
    metrics_json TEXT NOT NULL,
    model_annotation_json TEXT,
    created_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS model_calls_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    target_capture_ms INTEGER,
    model_id TEXT,
    kind TEXT,
    trigger_reason TEXT,
    latency_ms REAL,
    ok INTEGER,
    error_type TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER
);
"""

SEGMENT_COLUMNS = (
    "segment_id", "session_id", "channel_id", "channel_name", "content_type", "creative_id",
    "title", "brand", "start_ts_ms", "end_ts_ms", "start_offset_ms", "end_reason", "score",
    "source", "audio_state", "start_method",
)

VIEWER_SECOND_COLUMNS = (
    "session_id", "ts_sec", "viewer_key", "present", "posture", "facing_tv", "gaze_target",
    "activity", "expression", "confidence", "evidence_source", "channel_id", "content_type",
    "creative_id", "audio_state", "provisional",
)

_BOOL_INT_FIELDS = {"present", "facing_tv", "provisional", "consent_ack", "ok"}


def segment_to_row(seg: Mapping[str, Any], session_id: str = "") -> dict[str, Any]:
    row = {k: seg.get(k) for k in SEGMENT_COLUMNS}
    row["session_id"] = str(seg.get("session_id") or session_id or "")
    row["segment_id"] = str(seg.get("segment_id") or f"{seg.get('start_ts_ms')}_{seg.get('creative_id')}")
    return row


def viewer_second_to_row(r: Mapping[str, Any], session_id: str = "") -> dict[str, Any]:
    row: dict[str, Any] = {}
    for k in VIEWER_SECOND_COLUMNS:
        v = r.get(k)
        if k in _BOOL_INT_FIELDS and v is not None:
            v = int(bool(v))
        row[k] = v
    row["session_id"] = str(r.get("session_id") or session_id or "")
    return row


class Storage:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def insert_session(self, session_id: str, started_at_ms: int, consent_ack: bool = True, app_version: str = "0.1.0", note: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, started_at_ms, consent_ack, app_version, note) VALUES (?,?,?,?,?)",
                (str(session_id), int(started_at_ms), int(bool(consent_ack)), str(app_version), str(note)),
            )

    def end_session(self, session_id: str, ended_at_ms: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE sessions SET ended_at_ms=? WHERE session_id=?", (int(ended_at_ms), str(session_id)))

    def upsert_viewer_seconds(self, rows: Iterable[Mapping[str, Any]], session_id: str = "") -> int:
        prepared = [viewer_second_to_row(r, session_id=session_id) for r in rows]
        if not prepared:
            return 0
        cols = VIEWER_SECOND_COLUMNS
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT OR REPLACE INTO viewer_seconds({','.join(cols)}) VALUES ({placeholders})"
        with self._lock, self._conn:
            self._conn.executemany(sql, [tuple(r[c] for c in cols) for r in prepared])
        return len(prepared)

    def upsert_viewer_extra(self, rows: Iterable[Mapping[str, Any]], session_id: str = "") -> int:
        prepared = [dict(r) for r in rows]
        if not prepared:
            return 0
        sql = "INSERT OR REPLACE INTO viewer_second_extra(session_id, ts_sec, viewer_key, member_label, distance_m, sound_activity) VALUES (?,?,?,?,?,?)"
        with self._lock, self._conn:
            self._conn.executemany(
                sql,
                [
                    (
                        str(r.get("session_id", session_id) or session_id or ""),
                        int(r["ts_sec"]),
                        str(r["viewer_key"]),
                        r.get("member_label"),
                        float(r["distance_m"]) if r.get("distance_m") is not None else None,
                        r.get("sound_activity"),
                    )
                    for r in prepared
                ],
            )
        return len(prepared)

    def fetch_viewer_extra(
        self,
        session_id: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT ts_sec, viewer_key, member_label, distance_m, sound_activity FROM viewer_second_extra"
        conds, params = [], []
        if session_id is not None:
            conds.append("session_id=?")
            params.append(str(session_id))
        if start_ts is not None:
            conds.append("ts_sec >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            conds.append("ts_sec < ?")
            params.append(int(end_ts))
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY ts_sec, viewer_key"
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return [dict(r) for r in cur.fetchall()]

    def upsert_segments(self, segments: Iterable[Mapping[str, Any]], session_id: str = "") -> int:
        prepared = [segment_to_row(s, session_id=session_id) for s in segments]
        if not prepared:
            return 0
        cols = SEGMENT_COLUMNS
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT OR REPLACE INTO playback_segments({','.join(cols)}) VALUES ({placeholders})"
        with self._lock, self._conn:
            self._conn.executemany(sql, [tuple(r[c] for c in cols) for r in prepared])
        return len(prepared)

    def save_ad_report(
        self,
        ad_event_id: str,
        metrics: Mapping[str, Any],
        session_id: str = "",
        created_at_ms: int | None = None,
        model_annotation: Mapping[str, Any] | None = None,
    ) -> None:
        import json
        import time

        ts_created = int(created_at_ms if created_at_ms is not None else time.time() * 1000)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO ad_reports(ad_event_id, session_id, creative_id, title, brand, channel_id, start_ts_ms, end_ts_ms, metrics_json, model_annotation_json, created_at_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(ad_event_id),
                    str(session_id or ""),
                    metrics.get("creative_id"),
                    metrics.get("title"),
                    metrics.get("brand"),
                    metrics.get("channel_id"),
                    metrics.get("start_ts_ms"),
                    metrics.get("end_ts_ms"),
                    json.dumps(dict(metrics), ensure_ascii=False),
                    json.dumps(dict(model_annotation), ensure_ascii=False) if model_annotation is not None else None,
                    ts_created,
                ),
            )

    def record_model_call(self, audit: Mapping[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO model_calls_audit(ts_ms, target_capture_ms, model_id, kind, trigger_reason, latency_ms, ok, error_type, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    int(audit["ts_ms"]),
                    audit.get("target_capture_ms"),
                    audit.get("model_id"),
                    audit.get("kind"),
                    audit.get("trigger_reason"),
                    audit.get("latency_ms"),
                    int(bool(audit.get("ok", False))),
                    audit.get("error_type"),
                    audit.get("tokens_in"),
                    audit.get("tokens_out"),
                ),
            )

    def query_ad_reports(self, limit: int = 5) -> list[dict[str, Any]]:
        import json

        lim = max(1, min(int(limit), 100))
        with self._lock:
            cur = self._conn.execute(
                "SELECT ad_event_id, session_id, creative_id, title, brand, channel_id, start_ts_ms, end_ts_ms, metrics_json FROM ad_reports ORDER BY start_ts_ms DESC LIMIT ?",
                (lim,),
            )
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["metrics"] = json.loads(d.pop("metrics_json"))
                rows.append(d)
            return rows

    def export_csv(self, table: str, out_path: str | Path, session_id: str | None = None) -> int:
        if table not in ("playback_segments", "viewer_seconds"):
            raise ValueError("table must be playback_segments or viewer_seconds")
        cols = SEGMENT_COLUMNS if table == "playback_segments" else VIEWER_SECOND_COLUMNS
        sql = f"SELECT {','.join(cols)} FROM {table}"
        params: tuple[Any, ...] = ()
        if session_id is not None:
            sql += " WHERE session_id=?"
            params = (str(session_id),)
        sql += " ORDER BY start_ts_ms" if table == "playback_segments" else " ORDER BY ts_sec, viewer_key"

        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
        with open(out, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(cols)
            for r in rows:
                writer.writerow([r[c] for c in cols])
        return len(rows)


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Open SQLite in read-only WAL mode (used by ratings_toolsd, never writes)."""
    p = Path(db_path).resolve()
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn
