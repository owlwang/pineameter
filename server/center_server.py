#!/usr/bin/env python3
"""PineaMeter Center Server (stdlib only, designed for fleet-scale concurrent uploads).

Capabilities:
- Household/member registry (server is the source of truth) with per-household or global config rollout
- One-time pairing codes (single and atomic bulk generation) and race-safe device enrollment
- Device heartbeat, versioned config push (delta by config_version), leased command queue + broadcast commands
- Idempotent gzip/JSON batch ingest with O(1) maintained counters, bounded gzip decompression and no silent row drops
- Device lifecycle management: suspend / activate / rotate secret
- Bounded worker pool with non-blocking admission control (503 + Retry-After backpressure instead of thread storms)
- SQLite WAL + thread-local persistent connections + BEGIN IMMEDIATE write transactions
- Admin JSON APIs with server-side pagination/filtering, aggregated summary, Prometheus /metrics and fleet dashboard

Run:
  python3 server/center_server.py serve --host 127.0.0.1 --port 8787 \
      --data-dir server/data --admin-token change-me

Security:
- Default binds loopback only. Device endpoints require X-Device-Id + Bearer device secret.
- Admin endpoints require X-Admin-Token (or admin token in the dashboard page).
- All requests/responses are JSON; batches may be gzip compressed.
"""
from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse
import zlib

DEFAULT_MAX_BATCH_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_JSON_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_ROWS_PER_TABLE = 5000
DEFAULT_MAX_TOTAL_ROWS = 10000
DEFAULT_ONLINE_WINDOW_MS = 180_000

try:
    from .analytics import ANALYTICS_INDEXES_SQL, ANALYTICS_TABLES_SQL, AnalyticsManager, fact_row_tuple
    from .analytics_pages import ANALYTICS_HTML, HOUSEHOLDS_HTML, REPORT_HTML
except ImportError:
    from analytics import ANALYTICS_INDEXES_SQL, ANALYTICS_TABLES_SQL, AnalyticsManager, fact_row_tuple
    from analytics_pages import ANALYTICS_HTML, HOUSEHOLDS_HTML, REPORT_HTML

ALLOWED_TABLES = {
    "viewer_seconds",
    "sessions",
    "playback_segments",
    "model_calls_audit",
    "ad_reports",
    "agent_decisions",
}
BATCH_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{8,80}$")
DEVICE_UID_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,80}$")
COMMAND_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")

# Allowed runtime sync config fields and their server-side clamps (also mirrored by board client).
CONFIG_BOUNDS: dict[str, tuple[float, float, type]] = {
    "heartbeat_interval_s": (10.0, 3600.0, float),
    "sync_interval_s": (15.0, 86400.0, float),
    "batch_max_rows": (50, 2000, int),
    "lag_seconds": (0, 600, int),
}
DEFAULT_DEVICE_CONFIG = {
    "heartbeat_interval_s": 60.0,
    "sync_interval_s": 600.0,
    "batch_max_rows": 500,
    "lag_seconds": 30,
}

TABLES_SQL = """
CREATE TABLE IF NOT EXISTS households (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    members_json TEXT NOT NULL DEFAULT '[]',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pairing_codes (
    code TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    used_at_ms INTEGER
);
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    device_uid TEXT NOT NULL UNIQUE,
    secret_hash TEXT NOT NULL,
    app_version TEXT NOT NULL DEFAULT '',
    firmware TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    last_seen_ms INTEGER,
    last_ip TEXT NOT NULL DEFAULT '',
    last_stats_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS batches (
    device_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    household_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    compressed_bytes INTEGER NOT NULL,
    rows_json TEXT NOT NULL DEFAULT '{}',
    received_at_ms INTEGER NOT NULL,
    PRIMARY KEY (device_id, batch_id)
);
CREATE TABLE IF NOT EXISTS records (
    device_id TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_key TEXT NOT NULL,
    household_id TEXT NOT NULL,
    ts_sec INTEGER,
    payload_json TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    received_at_ms INTEGER NOT NULL,
    PRIMARY KEY (device_id, table_name, row_key)
);
CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at_ms INTEGER NOT NULL,
    delivered_at_ms INTEGER,
    acked_at_ms INTEGER
);
CREATE TABLE IF NOT EXISTS device_counters (
    device_id TEXT PRIMARY KEY,
    batch_count INTEGER NOT NULL DEFAULT 0,
    row_count INTEGER NOT NULL DEFAULT 0,
    last_batch_at_ms INTEGER
);
CREATE TABLE IF NOT EXISTS table_counters (
    table_name TEXT PRIMARY KEY,
    row_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS server_counters (
    k TEXT PRIMARY KEY,
    v INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS server_config (
    k TEXT PRIMARY KEY,
    json_text TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
"""
TABLES_SQL += ANALYTICS_TABLES_SQL

INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_records_household_table ON records(household_id, table_name);
CREATE INDEX IF NOT EXISTS idx_records_device_ts ON records(device_id, ts_sec);
CREATE INDEX IF NOT EXISTS idx_devices_household ON devices(household_id);
CREATE INDEX IF NOT EXISTS idx_devices_status_seen ON devices(status, last_seen_ms);
CREATE INDEX IF NOT EXISTS idx_batches_received ON batches(received_at_ms);
CREATE INDEX IF NOT EXISTS idx_batches_household ON batches(household_id, received_at_ms);
CREATE INDEX IF NOT EXISTS idx_commands_device_status ON commands(device_id, status, lease_until_ms);
CREATE INDEX IF NOT EXISTS idx_commands_created ON commands(created_at_ms);
"""
INDEXES_SQL += ANALYTICS_INDEXES_SQL


def now_ms() -> int:
    return int(time.time() * 1000)


def is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _gunzip_limited(raw: bytes, max_out: int) -> bytes:
    """Decompress gzip with a hard uncompressed-byte cap (prevents gzip-bomb OOM)."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    rest = raw
    try:
        while True:
            limit = max_out - len(out) + 1
            part = d.decompress(rest, max(1, limit))
            out.extend(part)
            if len(out) > max_out:
                raise ApiError(413, "uncompressed batch exceeds limit")
            rest = d.unconsumed_tail
            if not rest:
                break
        tail = d.flush(max(1, max_out - len(out) + 1))
        out.extend(tail)
        if len(out) > max_out:
            raise ApiError(413, "uncompressed batch exceeds limit")
        if not d.eof:
            raise ApiError(400, "truncated gzip body")
    except ApiError:
        raise
    except Exception:
        raise ApiError(400, "invalid gzip body") from None
    return bytes(out)


def _safe_stats_json(stats: Any, max_bytes: int = 12_000) -> str:
    if not isinstance(stats, dict):
        return "{}"
    s = json.dumps(stats, ensure_ascii=False)
    if len(s.encode("utf-8")) <= max_bytes:
        return s
    compact: dict[str, Any] = {}
    if isinstance(stats.get("pending"), dict):
        compact["pending"] = stats["pending"]
    compact["_truncated"] = True
    return json.dumps(compact, ensure_ascii=False)


def _validate_config_patch(patch: Any) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ApiError(400, "config must be an object")
    unknown = set(patch.keys()) - set(CONFIG_BOUNDS.keys())
    if unknown:
        raise ApiError(400, f"unsupported config fields: {sorted(unknown)}")
    out: dict[str, Any] = {}
    for k, v in patch.items():
        lo, hi, cast = CONFIG_BOUNDS[k]
        try:
            val = cast(v)
        except (TypeError, ValueError):
            raise ApiError(400, f"invalid config value for {k}") from None
        val = max(lo, min(hi, val))
        out[k] = val
    return out


class ApiError(Exception):
    def __init__(self, status: int, message: str, retry_after: float | int | None = None):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.retry_after = retry_after


class SlidingWindowLimiter:
    """Bounded in-memory sliding-window limiter counting failures only (NAT-friendly)."""

    def __init__(self, limit: int, window_s: float):
        self.limit = int(limit)
        self.window_s = float(window_s)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def is_blocked(self, key: str) -> tuple[bool, int]:
        if self.limit <= 0:
            return False, 0
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            dq = self._hits.get(key)
            if not dq:
                return False, 0
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.limit:
                retry = max(1, int(math.ceil(dq[0] + self.window_s - now)))
                return True, retry
            return False, 0

    def record_failure(self, key: str) -> None:
        if self.limit <= 0:
            return
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            if len(self._hits) > 50_000:
                stale = [k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff]
                for k in stale[:10_000]:
                    self._hits.pop(k, None)
            dq = self._hits.get(key)
            if dq is None:
                dq = deque()
                self._hits[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            dq.append(now)
            if len(dq) > self.limit * 2:
                while len(dq) > self.limit:
                    dq.popleft()


class _WriteTask:
    __slots__ = ("fn", "event", "result", "error")

    def __init__(self, fn):
        self.fn = fn
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


class CenterApp:
    """State + SQLite operations for the center server (thread-safe, connection-pooled per thread)."""

    def __init__(
        self,
        data_dir: str | Path,
        admin_token: str,
        *,
        max_workers: int = 64,
        max_queue: int = 256,
        max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
        max_json_bytes: int = DEFAULT_MAX_JSON_BYTES,
        max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
        max_rows_per_table: int = DEFAULT_MAX_ROWS_PER_TABLE,
        max_total_rows: int = DEFAULT_MAX_TOTAL_ROWS,
        enroll_rate_limit: tuple[int, float] | None = (30, 60.0),
        command_lease_s: float = 120.0,
        online_window_ms: int = DEFAULT_ONLINE_WINDOW_MS,
        archive_batches: bool = True,
        busy_retry_after_s: float = 1.0,
        group_commit_size: int = 32,
        group_commit_window_ms: float = 4.0,
        write_queue_size: int | None = None,
        mock_mode: bool = False,
    ) -> None:
        self.mock_mode = bool(mock_mode)
        self._mock_sim: Any = None
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir = self.data_dir / "batches"
        self.batches_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "center.db"
        self.admin_token = str(admin_token)
        self.max_workers = max(1, int(max_workers))
        self.max_queue = max(0, int(max_queue))
        self.max_batch_bytes = int(max_batch_bytes)
        self.max_json_bytes = int(max_json_bytes)
        self.max_uncompressed_bytes = int(max_uncompressed_bytes)
        self.max_rows_per_table = int(max_rows_per_table)
        self.max_total_rows = int(max_total_rows)
        self.command_lease_s = max(0.05, float(command_lease_s))
        self.online_window_ms = int(online_window_ms)
        self.archive_batches = bool(archive_batches)
        self.busy_retry_after_s = max(0.2, float(busy_retry_after_s))
        self.group_commit_size = max(1, int(group_commit_size))
        self.group_commit_window_s = max(0.0, float(group_commit_window_ms) / 1000.0)
        self._write_q: queue.Queue = queue.Queue(maxsize=int(write_queue_size) if write_queue_size else max(256, self.max_workers * 16))

        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._enroll_limiter = (
            SlidingWindowLimiter(int(enroll_rate_limit[0]), float(enroll_rate_limit[1]))
            if enroll_rate_limit and enroll_rate_limit[0] > 0
            else None
        )

        self._started_mono = time.monotonic()
        self._m_lock = threading.Lock()
        self._m: dict[str, int] = {
            "requests_2xx": 0,
            "requests_3xx": 0,
            "requests_4xx": 0,
            "requests_5xx": 0,
            "duplicate_batches_total": 0,
            "rate_limited_total": 0,
            "busy_rejected_total": 0,
        }
        self._batch_durations: deque[float] = deque(maxlen=4096)
        self._ingest_events: deque[tuple[int, int, int]] = deque(maxlen=50_000)
        self._active_workers = 0
        self._workers_lock = threading.Lock()
        self._closed = False
        self._stop_writer = threading.Event()
        self._writer_thread: threading.Thread | None = None

        self._init_db()
        # Start single-writer group-commit thread after schema & counter migration completes.
        self._writer_thread = threading.Thread(target=self._writer_loop, name="center-db-writer", daemon=True)
        self._writer_thread.start()
        self.analytics = AnalyticsManager(self)

    # ---------------- Connection pool & transactions ----------------

    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-16000")
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def _connect(self) -> sqlite3.Connection:
        """Thread-local persistent connection (keeps API compatible with older internal callers)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
        conn = self._new_conn()
        self._local.conn = conn
        return conn

    def close(self) -> None:
        if self._closed:
            return
        sim = getattr(self, "_mock_sim", None)
        if sim is not None:
            try:
                sim.stop()
            except Exception:
                pass
            self._mock_sim = None
        self._closed = True
        self._stop_writer.set()
        wt = self._writer_thread
        if wt is not None and wt.is_alive() and threading.current_thread() is not wt:
            try:
                self._write_q.put(None, timeout=2.0)
            except Exception:
                pass
            wt.join(timeout=5.0)
        # Fail any tasks still queued so callers never hang.
        while True:
            try:
                item = self._write_q.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                item.error = ApiError(503, "server closed", retry_after=1)
                item.event.set()
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local = threading.local()

    def _submit_write(self, fn, timeout_s: float = 30.0):
        """Execute a write callable on the single writer thread inside a group-commit transaction."""
        if self._closed:
            raise ApiError(503, "server is closed", retry_after=1)
        task = _WriteTask(fn)
        try:
            self._write_q.put(task, timeout=5.0)
        except queue.Full:
            self.metrics_inc("busy_rejected_total")
            raise ApiError(503, "write queue full, retry later", retry_after=1) from None
        if not task.event.wait(timeout=timeout_s):
            self.metrics_inc("busy_rejected_total")
            raise ApiError(503, "write commit timeout", retry_after=1)
        if task.error is not None:
            if isinstance(task.error, ApiError):
                raise task.error
            raise ApiError(500, f"write failed: {type(task.error).__name__}")
        return task.result

    def _writer_loop(self) -> None:
        wconn = self._new_conn()
        try:
            while not self._stop_writer.is_set():
                try:
                    item = self._write_q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if item is None:
                    break
                batch = [item]
                deadline = time.monotonic() + self.group_commit_window_s
                stop_after = False
                while len(batch) < self.group_commit_size:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    try:
                        nxt = self._write_q.get(timeout=max(0.0, rem))
                    except queue.Empty:
                        break
                    if nxt is None:
                        stop_after = True
                        break
                    batch.append(nxt)
                self._execute_write_batch(wconn, batch)
                if stop_after:
                    break
        finally:
            # On writer exit, fail any tasks left in queue.
            while True:
                try:
                    left = self._write_q.get_nowait()
                except queue.Empty:
                    break
                if left is not None:
                    left.error = ApiError(503, "writer stopped", retry_after=1)
                    left.event.set()
            try:
                wconn.close()
            except Exception:
                pass

    @staticmethod
    def _execute_write_batch(conn: sqlite3.Connection, batch: list[_WriteTask]) -> None:
        """Commit a group of tasks in ONE SQLite transaction; per-task SAVEPOINT isolates failures."""
        try:
            conn.execute("BEGIN IMMEDIATE")
            for i, t in enumerate(batch):
                sp = f"sp_{i}"
                try:
                    conn.execute(f"SAVEPOINT {sp}")
                    t.result = t.fn(conn)
                    conn.execute(f"RELEASE {sp}")
                except Exception as e:
                    try:
                        conn.execute(f"ROLLBACK TO {sp}")
                        conn.execute(f"RELEASE {sp}")
                    except Exception:
                        pass
                    t.error = e
            conn.execute("COMMIT")
        except Exception as e:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            for t in batch:
                if t.error is None:
                    t.error = e
        finally:
            for t in batch:
                t.event.set()

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        started = False
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            started = True
            yield conn
            if started:
                conn.execute("COMMIT")
        except BaseException:
            if started:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise

    def _init_db(self) -> None:
        # WAL mode must be set outside any explicit transaction; executescript also commits implicitly,
        # so run raw DDL outside transactions and use conn.execute inside _db blocks.
        raw_conn = self._connect()
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.executescript(TABLES_SQL)
        with self._db(write=True) as conn:
            # Lightweight migrations from older MVP schemas
            self._ensure_column(conn, "devices", "status", "TEXT NOT NULL DEFAULT 'active'")
            self._ensure_column(conn, "households", "config_json", "TEXT NOT NULL DEFAULT '{}'")
            self._ensure_column(conn, "commands", "lease_until_ms", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "commands", "result_json", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "channel_catalog", "genre", "TEXT NOT NULL DEFAULT ''")
            _rm_cols = {r[1] for r in conn.execute("PRAGMA table_info(rollup_minute_channel)").fetchall()}
            _had_ad_col = "ad_person_s" in _rm_cols
            for _cn in ("ad_person_s", "prog_person_s", "ad_gaze_tv_person_s", "prog_gaze_tv_person_s"):
                self._ensure_column(conn, "rollup_minute_channel", _cn, "INTEGER NOT NULL DEFAULT 0")
            if not _had_ad_col:
                conn.execute("INSERT OR REPLACE INTO server_counters(k,v) VALUES ('analytics_rollup_minute_done', 0)")
            self._ensure_column(conn, "commands", "attempts", "INTEGER NOT NULL DEFAULT 0")
            for stmt in INDEXES_SQL.split(";"):
                stmt = stmt.strip()
                if stmt:
                    conn.execute(stmt)

            # Seed global config and config revision
            conn.execute(
                "INSERT OR IGNORE INTO server_config(k, json_text, version) VALUES ('global', ?, 1)",
                (json.dumps(DEFAULT_DEVICE_CONFIG, ensure_ascii=False),),
            )
            for k, default_v in (
                ("config_rev", 1),
                ("total_batches", 0),
                ("total_bytes_received", 0),
                ("total_new_rows", 0),
            ):
                conn.execute("INSERT OR IGNORE INTO server_counters(k, v) VALUES (?, ?)", (k, default_v))

            # One-time counter backfill for pre-existing databases
            c_cnt = conn.execute("SELECT COUNT(*) FROM device_counters").fetchone()[0]
            b_cnt = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
            if c_cnt == 0 and b_cnt > 0:
                conn.execute(
                    "INSERT INTO device_counters(device_id, batch_count, row_count, last_batch_at_ms) "
                    "SELECT device_id, COUNT(*), 0, MAX(received_at_ms) FROM batches GROUP BY device_id"
                )
                for r in conn.execute("SELECT DISTINCT device_id FROM batches").fetchall():
                    did = r["device_id"]
                    cnt = conn.execute("SELECT COUNT(*) FROM records WHERE device_id=?", (did,)).fetchone()[0]
                    conn.execute("UPDATE device_counters SET row_count=? WHERE device_id=?", (cnt, did))
                for r in conn.execute("SELECT table_name, COUNT(*) AS cnt FROM records GROUP BY table_name").fetchall():
                    conn.execute(
                        "INSERT OR REPLACE INTO table_counters(table_name, row_count) VALUES (?, ?)",
                        (r["table_name"], r["cnt"]),
                    )
                conn.execute(
                    "UPDATE server_counters SET v=(SELECT COUNT(*) FROM batches) WHERE k='total_batches'"
                )
                conn.execute(
                    "UPDATE server_counters SET v=(SELECT COALESCE(SUM(compressed_bytes),0) FROM batches) WHERE k='total_bytes_received'"
                )

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # ---------------- Metrics helpers ----------------

    def metrics_inc(self, key: str, n: int = 1) -> None:
        with self._m_lock:
            self._m[key] = self._m.get(key, 0) + int(n)

    def metrics_record_http_status(self, status: int) -> None:
        cls = "2xx" if status < 300 else "3xx" if status < 400 else "4xx" if status < 500 else "5xx"
        self.metrics_inc(f"requests_{cls}")

    def metrics_record_ingest(self, duration_ms: float, n_bytes: int, n_new_rows: int, n_batches: int) -> None:
        ts = now_ms()
        with self._m_lock:
            self._batch_durations.append(float(duration_ms))
            self._ingest_events.append((ts, int(n_new_rows), int(n_batches)))

    def _runtime_metrics(self) -> dict[str, Any]:
        now_m = time.monotonic()
        cutoff_ms = now_ms() - 60_000
        with self._m_lock:
            m = dict(self._m)
            while self._ingest_events and self._ingest_events[0][0] < cutoff_ms:
                self._ingest_events.popleft()
            rows_60s = sum(e[1] for e in self._ingest_events)
            batches_60s = sum(e[2] for e in self._ingest_events)
            durations = sorted(self._batch_durations)

        def pct(p: float) -> float:
            if not durations:
                return 0.0
            idx = min(len(durations) - 1, max(0, int(math.ceil(p * len(durations))) - 1))
            return round(durations[idx], 2)

        return {
            "uptime_s": round(now_m - self._started_mono, 2),
            "batch_ms": {"p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99), "samples": len(durations)},
            "ingest_last_60s": {"rows": rows_60s, "batches": batches_60s},
            "active_workers": self.active_workers,
            "worker_capacity": self.max_workers,
            "queue_capacity": self.max_queue, "write_queue_depth": self._write_q.qsize(),
            "counters": m,
        }

    @property
    def active_workers(self) -> int:
        with self._workers_lock:
            return self._active_workers

    def worker_enter(self) -> None:
        with self._workers_lock:
            self._active_workers += 1

    def worker_exit(self) -> None:
        with self._workers_lock:
            self._active_workers -= 1

    # ---------------- Households / pairing codes ----------------

    def list_households(self) -> list[dict[str, Any]]:
        with self._db(write=False) as conn:
            rows = conn.execute("SELECT * FROM households ORDER BY created_at_ms").fetchall()
        return [self._household_dict(r) for r in rows]

    @staticmethod
    def _household_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["members"] = json.loads(d.pop("members_json") or "[]")
        except Exception:
            d["members"] = []
        cfg_raw = d.pop("config_json", "{}")
        try:
            d["config"] = json.loads(cfg_raw or "{}")
        except Exception:
            d["config"] = {}
        return d

    def create_household(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        if not name or len(name) > 100:
            raise ApiError(400, "name is required (1-100 chars)")
        location = str(body.get("location") or "").strip()[:100]
        note = str(body.get("note") or "").strip()[:300]
        members = body.get("members") or []
        clean_members: list[dict[str, str]] = []
        if isinstance(members, list):
            for idx, m in enumerate(members[:50]):
                if isinstance(m, dict):
                    clean_members.append({
                        "member_id": str(m.get("member_id") or f"M{idx + 1}")[:16],
                        "label": str(m.get("label") or f"成员{idx + 1}")[:40],
                        "age_band": str(m.get("age_band") or "未填写")[:16],
                        "gender": str(m.get("gender") or "未填写")[:16],
                    })
        hid = "hh_" + secrets.token_hex(4)
        ts = now_ms()
        members_j = json.dumps(clean_members, ensure_ascii=False)

        def _tx(conn):
            conn.execute(
                "INSERT INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                (hid, name, location, note, members_j, ts, ts),
            )
            return True

        self._submit_write(_tx)
        return self.get_household(hid)

    def get_household(self, household_id: str) -> dict[str, Any]:
        with self._db(write=False) as conn:
            row = conn.execute("SELECT * FROM households WHERE id=?", (household_id,)).fetchone()
        if row is None:
            raise ApiError(404, "household not found")
        return self._household_dict(row)

    @staticmethod
    def _gen_code() -> str:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return "".join(secrets.choice(alphabet) for _ in range(8))

    def create_pairing_code(self, body: dict[str, Any]) -> dict[str, Any]:
        household_id = str(body.get("household_id") or "").strip()
        ttl_s = body.get("ttl_s", 86400)
        try:
            ttl_s = max(60, min(7 * 86400, int(ttl_s)))
        except (TypeError, ValueError):
            ttl_s = 86400
        ts = now_ms()

        def _tx(conn):
            hh = conn.execute("SELECT id FROM households WHERE id=?", (household_id,)).fetchone()
            if hh is None:
                raise ApiError(404, "household not found")
            code = ""
            for _ in range(10):
                cand = self._gen_code()
                if not conn.execute("SELECT 1 FROM pairing_codes WHERE code=?", (cand,)).fetchone():
                    code = cand
                    break
            if not code:
                raise ApiError(500, "could not allocate pairing code")
            conn.execute(
                "INSERT INTO pairing_codes(code,household_id,created_at_ms,expires_at_ms,used_at_ms) VALUES (?,?,?,?,NULL)",
                (code, household_id, ts, ts + ttl_s * 1000),
            )
            return {"code": code, "household_id": household_id, "expires_at_ms": ts + ttl_s * 1000}

        return self._submit_write(_tx)

    def create_pairing_codes_batch(self, body: dict[str, Any]) -> dict[str, Any]:
        """Bulk-generate pairing codes in one transaction (for onboarding thousands of devices)."""
        household_id = str(body.get("household_id") or "").strip()
        try:
            count = int(body.get("count") or 0)
        except (TypeError, ValueError):
            raise ApiError(400, "count must be an integer") from None
        if count < 1 or count > 10_000:
            raise ApiError(400, "count must be between 1 and 10000")
        ttl_s = body.get("ttl_s", 86400)
        try:
            ttl_s = max(60, min(7 * 86400, int(ttl_s)))
        except (TypeError, ValueError):
            ttl_s = 86400
        ts = now_ms()

        def _tx(conn):
            hh = conn.execute("SELECT id FROM households WHERE id=?", (household_id,)).fetchone()
            if hh is None:
                raise ApiError(404, "household not found")
            codes: list[str] = []
            seen: set[str] = set()
            while len(codes) < count:
                cand = self._gen_code()
                if cand in seen:
                    continue
                seen.add(cand)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO pairing_codes(code,household_id,created_at_ms,expires_at_ms,used_at_ms) VALUES (?,?,?,?,NULL)",
                    (cand, household_id, ts, ts + ttl_s * 1000),
                )
                if cur.rowcount == 1:
                    codes.append(cand)
            return {"ok": True, "household_id": household_id, "count": len(codes), "codes": codes, "expires_at_ms": ts + ttl_s * 1000}

        return self._submit_write(_tx)

    # ---------------- Config rollout ----------------

    def _config_rev_tx(self, conn: sqlite3.Connection) -> int:
        r = conn.execute("SELECT v FROM server_counters WHERE k='config_rev'").fetchone()
        return int(r["v"]) if r else 1

    def _device_config_tx(self, conn: sqlite3.Connection, household_id: str) -> dict[str, Any]:
        cfg = dict(DEFAULT_DEVICE_CONFIG)
        grow = conn.execute("SELECT json_text FROM server_config WHERE k='global'").fetchone()
        if grow:
            try:
                cfg.update(json.loads(grow["json_text"] or "{}"))
            except Exception:
                pass
        hh = conn.execute("SELECT id,name,location,members_json,config_json FROM households WHERE id=?", (household_id,)).fetchone()
        if hh is None:
            raise ApiError(404, "household not found")
        try:
            hcfg = json.loads(hh["config_json"] or "{}")
            if isinstance(hcfg, dict):
                cfg.update(hcfg)
        except Exception:
            pass
        try:
            members = json.loads(hh["members_json"] or "[]")
        except Exception:
            members = []
        cfg["config_version"] = self._config_rev_tx(conn)
        cfg["household"] = {"id": hh["id"], "name": hh["name"], "location": hh["location"]}
        cfg["members"] = members
        return cfg

    def update_config(self, body: dict[str, Any]) -> dict[str, Any]:
        scope = str(body.get("scope") or "global").strip().lower()
        patch = _validate_config_patch(body.get("config"))
        if not patch:
            raise ApiError(400, "config patch is empty")

        def _tx(conn):
            if scope == "household":
                hid = str(body.get("household_id") or "").strip()
                hh = conn.execute("SELECT config_json FROM households WHERE id=?", (hid,)).fetchone()
                if hh is None:
                    raise ApiError(404, "household not found")
                try:
                    cur_cfg = json.loads(hh["config_json"] or "{}")
                except Exception:
                    cur_cfg = {}
                cur_cfg.update(patch)
                conn.execute(
                    "UPDATE households SET config_json=?, updated_at_ms=? WHERE id=?",
                    (json.dumps(cur_cfg, ensure_ascii=False), now_ms(), hid),
                )
            elif scope == "global":
                grow = conn.execute("SELECT json_text FROM server_config WHERE k='global'").fetchone()
                try:
                    cur_cfg = json.loads(grow["json_text"] or "{}") if grow else {}
                except Exception:
                    cur_cfg = {}
                cur_cfg.update(patch)
                conn.execute(
                    "INSERT OR REPLACE INTO server_config(k,json_text,version) VALUES ('global', ?, COALESCE((SELECT version FROM server_config WHERE k='global'),0)+1)",
                    (json.dumps(cur_cfg, ensure_ascii=False),),
                )
            else:
                raise ApiError(400, "scope must be 'global' or 'household'")
            conn.execute("INSERT INTO server_counters(k,v) VALUES ('config_rev', 1) ON CONFLICT(k) DO UPDATE SET v=v+1")
            rev = self._config_rev_tx(conn)
            return {"ok": True, "config_version": rev}

        return self._submit_write(_tx)

    # ---------------- Commands ----------------

    def create_command(self, body: dict[str, Any]) -> dict[str, Any]:
        device_id = str(body.get("device_id") or "").strip()
        household_id = str(body.get("household_id") or "").strip()
        ctype = str(body.get("type") or "").strip()
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        if not ctype or not COMMAND_TYPE_RE.match(ctype):
            raise ApiError(400, "type must be 1-40 chars of letters/digits/_/-/.")
        if not device_id and not household_id:
            raise ApiError(400, "device_id or household_id is required")
        ts = now_ms()

        def _tx(conn):
            if device_id:
                dev = conn.execute("SELECT device_id FROM devices WHERE device_id=?", (device_id,)).fetchone()
                if dev is None:
                    raise ApiError(404, "device not found")
                target_devices = [device_id]
            else:
                rows = conn.execute("SELECT device_id FROM devices WHERE household_id=? AND status='active'", (household_id,)).fetchall()
                if not rows:
                    raise ApiError(404, "no active devices in household")
                target_devices = [r["device_id"] for r in rows[:10_000]]
            pj = json.dumps(payload, ensure_ascii=False)
            created_ids: list[str] = []
            for did in target_devices:
                cid = "cmd_" + secrets.token_hex(6)
                conn.execute(
                    "INSERT INTO commands(id,device_id,type,payload_json,status,created_at_ms,lease_until_ms,result_json,attempts) "
                    "VALUES (?,?,?,?,?,?,0,'',0)",
                    (cid, did, ctype, pj, "pending", ts),
                )
                created_ids.append(cid)
            if len(created_ids) == 1 and device_id:
                return {
                    "id": created_ids[0], "device_id": device_id, "type": ctype,
                    "payload": payload, "status": "pending", "created_at_ms": ts,
                }
            return {
                "broadcast": True, "household_id": household_id, "count": len(created_ids),
                "command_ids": created_ids, "type": ctype, "status": "pending", "created_at_ms": ts,
            }

        return self._submit_write(_tx)

    def list_commands(
        self,
        *,
        device_id: str | None = None,
        household_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        sql = (
            "SELECT c.* FROM commands c "
            + ("JOIN devices d ON d.device_id=c.device_id " if household_id else "")
            + "WHERE 1=1"
        )
        params: list[Any] = []
        if device_id:
            sql += " AND c.device_id=?"
            params.append(device_id)
        if household_id:
            sql += " AND d.household_id=?"
            params.append(household_id)
        if status:
            sql += " AND c.status=?"
            params.append(status)
        sql += " ORDER BY c.created_at_ms DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._db(write=False) as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
            except Exception:
                d["payload"] = {}
            try:
                d["result"] = json.loads(d["result_json"]) if d.get("result_json") else None
            except Exception:
                d["result"] = None
            d.pop("result_json", None)
            out.append(d)
        return out

    # ---------------- Device: enroll / auth / config / heartbeat ----------------

    def enroll(self, body: dict[str, Any], remote_ip: str = "") -> dict[str, Any]:
        rl_key = remote_ip or "unknown"
        if self._enroll_limiter is not None:
            blocked, retry = self._enroll_limiter.is_blocked(rl_key)
            if blocked:
                self.metrics_inc("rate_limited_total")
                raise ApiError(429, "enroll rate limit exceeded", retry_after=retry)
        code = str(body.get("pairing_code") or "").strip().upper()
        device_uid = str(body.get("device_uid") or "").strip()
        app_version = str(body.get("app_version") or "").strip()[:40]
        firmware = str(body.get("firmware") or "").strip()[:80]
        if not code:
            raise ApiError(400, "pairing_code is required")
        if not DEVICE_UID_RE.match(device_uid):
            raise ApiError(400, "device_uid is required (4-80 chars: letters/digits/._:-)")

        ts = now_ms()
        secret = secrets.token_urlsafe(32)
        secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        device_id = "dev_" + secrets.token_hex(6)

        def _tx(conn):
            pc = conn.execute("SELECT * FROM pairing_codes WHERE code=?", (code,)).fetchone()
            if pc is None:
                raise ApiError(404, "pairing code not found")
            if pc["used_at_ms"] is not None:
                raise ApiError(409, "pairing code already used")
            if int(pc["expires_at_ms"]) < ts:
                raise ApiError(410, "pairing code expired")
            if conn.execute("SELECT 1 FROM devices WHERE device_uid=?", (device_uid,)).fetchone():
                raise ApiError(409, "device_uid already registered")
            conn.execute(
                "INSERT INTO devices(device_id,household_id,device_uid,secret_hash,app_version,firmware,created_at_ms,last_seen_ms,last_ip,last_stats_json,status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?, 'active')",
                (device_id, pc["household_id"], device_uid, secret_hash, app_version, firmware, ts, None, "", "{}"),
            )
            conn.execute(
                "INSERT INTO device_counters(device_id,batch_count,row_count,last_batch_at_ms) VALUES (?,0,0,NULL)",
                (device_id,),
            )
            cur = conn.execute("UPDATE pairing_codes SET used_at_ms=? WHERE code=? AND used_at_ms IS NULL", (ts, code))
            if cur.rowcount != 1:
                raise ApiError(409, "pairing code already used")
            household_id = str(pc["household_id"])
            cfg = self._device_config_tx(conn, household_id)
            return {
                "ok": True, "device_id": device_id, "device_secret": secret,
                "household_id": household_id, "config": cfg, "server_time_ms": ts,
            }

        try:
            return self._submit_write(_tx)
        except ApiError as exc:
            # Only count unknown-code attempts as brute-force signals; valid codes behind shared NAT never get blocked.
            if self._enroll_limiter is not None and exc.status == 404:
                self._enroll_limiter.record_failure(rl_key)
            raise

    def authenticate_device(self, headers: Any, device_id_header: str | None = None) -> dict[str, Any]:
        device_id = str(device_id_header or headers.get("X-Device-Id") or "").strip()
        auth = str(headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not device_id or not token:
            raise ApiError(401, "device auth required (X-Device-Id + Bearer secret)")
        with self._db(write=False) as conn:
            row = conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
        if row is None:
            raise ApiError(401, "unknown device")
        expected = str(row["secret_hash"])
        got = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(got, expected):
            raise ApiError(401, "invalid device secret")
        if str(row["status"]) != "active":
            raise ApiError(403, f"device {row['status']}")
        return dict(row)

    def build_device_config(self, household_id: str) -> dict[str, Any]:
        with self._db(write=False) as conn:
            return self._device_config_tx(conn, household_id)

    def get_config(self, device: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **self.build_device_config(str(device["household_id"])), "server_time_ms": now_ms()}

    def heartbeat(
        self,
        device: dict[str, Any],
        body: dict[str, Any],
        remote_ip: str = "",
        ts_now_ms: int | None = None,
    ) -> dict[str, Any]:
        ts = int(ts_now_ms) if ts_now_ms is not None else now_ms()
        app_version = str(body.get("app_version") or device.get("app_version") or "")[:40]
        firmware = str(body.get("firmware") or device.get("firmware") or "")[:80]
        stats_json = _safe_stats_json(body.get("stats") if isinstance(body.get("stats"), dict) else {})
        lease_until = ts + int(self.command_lease_s * 1000)
        reported_cfg_ver = body.get("config_version")
        try:
            reported_cfg_ver_int = int(reported_cfg_ver) if reported_cfg_ver is not None else None
        except (TypeError, ValueError):
            reported_cfg_ver_int = None
        did = str(device["device_id"])
        hid = str(device["household_id"])

        def _tx(conn):
            conn.execute(
                "UPDATE devices SET last_seen_ms=?, last_ip=?, app_version=?, firmware=?, last_stats_json=? WHERE device_id=?",
                (ts, remote_ip[:64], app_version, firmware, stats_json, did),
            )
            cmds = conn.execute(
                "SELECT id,type,payload_json,created_at_ms FROM commands "
                "WHERE device_id=? AND (status='pending' OR (status='delivered' AND lease_until_ms<=?)) "
                "ORDER BY created_at_ms LIMIT 10",
                (did, ts),
            ).fetchall()
            for c in cmds:
                conn.execute(
                    "UPDATE commands SET status='delivered', delivered_at_ms=?, lease_until_ms=?, attempts=attempts+1 WHERE id=?",
                    (ts, lease_until, c["id"]),
                )
            out_cmds: list[dict[str, Any]] = []
            for c in cmds:
                try:
                    payload = json.loads(c["payload_json"] or "{}")
                except Exception:
                    payload = {}
                out_cmds.append({"id": c["id"], "type": c["type"], "payload": payload, "created_at_ms": c["created_at_ms"]})
            cfg_ver = self._config_rev_tx(conn)
            include_config = reported_cfg_ver_int is None or reported_cfg_ver_int != cfg_ver
            resp: dict[str, Any] = {"ok": True, "server_time_ms": ts, "config_version": cfg_ver, "commands": out_cmds}
            if include_config:
                resp["config"] = self._device_config_tx(conn, hid)
            return resp

        return self._submit_write(_tx)

    def ack_command(self, device: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("command_id") or body.get("id") or "").strip()
        if not cid:
            raise ApiError(400, "command_id is required")
        result_json = ""
        if isinstance(body.get("result"), (dict, list)):
            result_json = json.dumps(body["result"], ensure_ascii=False)[:8000]
        did = str(device["device_id"])
        ts = now_ms()

        def _tx(conn):
            row = conn.execute("SELECT status FROM commands WHERE id=? AND device_id=?", (cid, did)).fetchone()
            if row is None:
                raise ApiError(404, "command not found for device")
            if row["status"] != "acked":
                conn.execute(
                    "UPDATE commands SET status='acked', acked_at_ms=?, lease_until_ms=0, result_json=? WHERE id=?",
                    (ts, result_json, cid),
                )
            return {"ok": True, "command_id": cid, "status": "acked"}

        return self._submit_write(_tx)

    def manage_device(self, body: dict[str, Any]) -> dict[str, Any]:
        device_id = str(body.get("device_id") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        if action not in ("suspend", "activate", "rotate_secret"):
            raise ApiError(400, "action must be suspend, activate or rotate_secret")

        def _tx(conn):
            row = conn.execute("SELECT device_id FROM devices WHERE device_id=?", (device_id,)).fetchone()
            if row is None:
                raise ApiError(404, "device not found")
            if action == "suspend":
                conn.execute("UPDATE devices SET status='suspended' WHERE device_id=?", (device_id,))
                return {"ok": True, "device_id": device_id, "status": "suspended"}
            if action == "activate":
                conn.execute("UPDATE devices SET status='active' WHERE device_id=?", (device_id,))
                return {"ok": True, "device_id": device_id, "status": "active"}
            new_secret = secrets.token_urlsafe(32)
            h = hashlib.sha256(new_secret.encode("utf-8")).hexdigest()
            conn.execute("UPDATE devices SET secret_hash=? WHERE device_id=?", (h, device_id))
            return {"ok": True, "device_id": device_id, "device_secret": new_secret}

        return self._submit_write(_tx)

    # ---------------- Device: batch ingest ----------------

    @staticmethod
    def _row_key(table: str, row: dict[str, Any]) -> str:
        if table == "viewer_seconds":
            return f"{row.get('session_id','')}|{row.get('ts_sec')}|{row.get('viewer_key','')}"
        if table == "sessions":
            return str(row.get("session_id") or "")
        if table == "playback_segments":
            return str(row.get("segment_id") or f"{row.get('start_ts_ms')}_{row.get('creative_id')}")
        if table == "model_calls_audit":
            return str(row.get("id") if row.get("id") is not None else hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:20])
        if table == "ad_reports":
            return str(row.get("ad_event_id") or hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:20])
        if table == "agent_decisions":
            return str(row.get("id") or row.get("ts_wall") or hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:20])
        return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:24]

    @staticmethod
    def _row_ts_sec(table: str, row: dict[str, Any]) -> int | None:
        try:
            if table == "viewer_seconds":
                return int(row["ts_sec"]) if row.get("ts_sec") is not None else None
            if table in ("sessions", "model_calls_audit"):
                v = row.get("started_at_ms") if table == "sessions" else row.get("ts_ms")
                return int(v) // 1000 if v is not None else None
            if table in ("playback_segments", "ad_reports"):
                v = row.get("start_ts_ms")
                return int(v) // 1000 if v is not None else None
        except (TypeError, ValueError):
            return None
        return None

    def _dup_response(self, batch_id: str, rows_json: str, ts: int) -> dict[str, Any]:
        self.metrics_inc("duplicate_batches_total")
        try:
            counts = json.loads(rows_json or "{}")
        except Exception:
            counts = {}
        return {"ok": True, "batch_id": batch_id, "duplicate": True, "accepted_rows": counts, "server_time_ms": ts}

    def store_batch(self, device: dict[str, Any], raw_body: bytes, content_encoding: str) -> dict[str, Any]:
        t0 = time.monotonic()
        if not raw_body:
            raise ApiError(400, "empty batch body")
        if len(raw_body) > self.max_batch_bytes:
            raise ApiError(413, "batch too large")
        enc = (content_encoding or "").lower().strip()
        if "gzip" in enc:
            plain = _gunzip_limited(raw_body, self.max_uncompressed_bytes)
        else:
            plain = raw_body
            if len(plain) > self.max_uncompressed_bytes:
                raise ApiError(413, "uncompressed batch exceeds limit")
        try:
            payload = json.loads(plain.decode("utf-8"))
        except Exception:
            raise ApiError(400, "batch body must be JSON (optionally gzip compressed)") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "batch JSON root must be an object")
        batch_id = str(payload.get("batch_id") or "").strip()
        if not BATCH_ID_RE.match(batch_id):
            raise ApiError(400, "invalid or missing batch_id")
        payload_device = str(payload.get("device_id") or "").strip()
        device_id = str(device["device_id"])
        if payload_device and payload_device != device_id:
            raise ApiError(400, "payload device_id does not match authenticated device")
        tables = payload.get("tables") if isinstance(payload.get("tables"), dict) else {}
        household_id = str(device["household_id"])
        ts = now_ms()

        # Fast read-only duplicate path: avoids row serialization, disk write and write queue on retry storms.
        with self._db(write=False) as conn:
            dup = conn.execute(
                "SELECT rows_json FROM batches WHERE device_id=? AND batch_id=?",
                (device_id, batch_id),
            ).fetchone()
        if dup is not None:
            return self._dup_response(batch_id, dup["rows_json"], ts)

        # Validate and serialize rows in HTTP worker thread (CPU-parallel, outside single-writer lock).
        by_table: dict[str, list[tuple[Any, ...]]] = {}
        counts: dict[str, int] = {}
        total_rows = 0
        for table_name, rows in tables.items():
            if table_name not in ALLOWED_TABLES:
                raise ApiError(400, f"unsupported table: {table_name}")
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise ApiError(400, f"table {table_name} must be a list")
            if len(rows) > self.max_rows_per_table:
                raise ApiError(413, f"table {table_name} has {len(rows)} rows, exceeds max {self.max_rows_per_table} per batch")
            total_rows += len(rows)
            if total_rows > self.max_total_rows:
                raise ApiError(413, f"batch total rows exceed max {self.max_total_rows}")
            items: list[tuple[Any, ...]] = []
            for row in rows:
                if not isinstance(row, dict):
                    raise ApiError(400, f"table {table_name} contains non-object row")
                row_key = self._row_key(table_name, row)
                if not row_key or len(row_key) > 240:
                    raise ApiError(400, f"invalid row key in table {table_name}")
                items.append((
                    device_id, table_name, row_key, household_id,
                    self._row_ts_sec(table_name, row),
                    json.dumps(row, ensure_ascii=False), batch_id, ts,
                ))
            if items:
                by_table[table_name] = items
            counts[table_name] = len(items)

        fact_rows: list[tuple[Any, ...]] = []
        cat_rows: list[tuple[str, str, int, str]] = []
        for r in (tables.get("viewer_seconds") or []):
            ft = fact_row_tuple(device_id, household_id, r)
            if ft is not None:
                fact_rows.append(ft)
        for r in (tables.get("playback_segments") or []):
            cid_v, cn_v = r.get("channel_id"), r.get("channel_name")
            if cid_v is not None and cn_v is not None and str(cid_v).strip() and str(cn_v).strip():
                g_v = str(r.get("genre") or "").strip()[:24]
                cat_rows.append((str(cid_v).strip()[:80], str(cn_v).strip()[:80], ts, g_v))

        # Atomic file archival with unique temp names (audit copy; canonical data is in SQLite).
        if self.archive_batches:
            batch_dir = self.batches_dir / device_id
            batch_dir.mkdir(parents=True, exist_ok=True)
            batch_file = batch_dir / f"{batch_id}.json.gz"
            tmp = batch_dir / f".{batch_id}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
            gz_bytes = raw_body if "gzip" in enc else gzip.compress(plain)
            try:
                tmp.write_bytes(gz_bytes)
                if not batch_file.exists():
                    os.replace(tmp, batch_file)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

        sha = hashlib.sha256(raw_body).hexdigest()
        raw_len = len(raw_body)
        counts_j = json.dumps(counts, ensure_ascii=False)

        def _tx(conn):
            dup2 = conn.execute(
                "SELECT rows_json FROM batches WHERE device_id=? AND batch_id=?",
                (device_id, batch_id),
            ).fetchone()
            if dup2 is not None:
                return (True, dup2["rows_json"], 0)
            conn.execute(
                "INSERT INTO batches(device_id,batch_id,household_id,sha256,compressed_bytes,rows_json,received_at_ms) VALUES (?,?,?,?,?,?,?)",
                (device_id, batch_id, household_id, sha, raw_len, counts_j, ts),
            )
            total_new = 0
            for table_name in sorted(by_table.keys()):
                cur = conn.cursor()
                cur.executemany(
                    "INSERT OR IGNORE INTO records(device_id,table_name,row_key,household_id,ts_sec,payload_json,batch_id,received_at_ms) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    by_table[table_name],
                )
                n_new = max(0, int(cur.rowcount or 0))
                total_new += n_new
                conn.execute(
                    "INSERT INTO table_counters(table_name,row_count) VALUES (?,?) "
                    "ON CONFLICT(table_name) DO UPDATE SET row_count=row_count+excluded.row_count",
                    (table_name, n_new),
                )
            if fact_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO fact_viewer_second(device_id,session_id,ts_sec,viewer_key,household_id,channel_key,content_type,present,facing_tv,posture,gaze_target,expression,member_label,distance_m) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    fact_rows,
                )
                conn.execute(
                    "INSERT INTO server_counters(k,v) VALUES ('analytics_fact_rev',1) "
                    "ON CONFLICT(k) DO UPDATE SET v=v+1"
                )
            for ck, cn, cts, cg in cat_rows:
                conn.execute(
                    "INSERT INTO channel_catalog(channel_key,channel_name,updated_at_ms,genre) VALUES (?,?,?,?) "
                    "ON CONFLICT(channel_key) DO UPDATE SET channel_name=excluded.channel_name, updated_at_ms=excluded.updated_at_ms, "
                    "genre=CASE WHEN excluded.genre != '' THEN excluded.genre ELSE channel_catalog.genre END",
                    (ck, cn, cts, cg),
                )
            conn.execute(
                "INSERT INTO device_counters(device_id,batch_count,row_count,last_batch_at_ms) VALUES (?,1,?,?) "
                "ON CONFLICT(device_id) DO UPDATE SET batch_count=batch_count+1, row_count=row_count+excluded.row_count, last_batch_at_ms=excluded.last_batch_at_ms",
                (device_id, total_new, ts),
            )
            conn.execute("INSERT INTO server_counters(k,v) VALUES ('total_batches',1) ON CONFLICT(k) DO UPDATE SET v=v+1")
            conn.execute(
                "INSERT INTO server_counters(k,v) VALUES ('total_bytes_received',?) ON CONFLICT(k) DO UPDATE SET v=v+excluded.v",
                (raw_len,),
            )
            conn.execute(
                "INSERT INTO server_counters(k,v) VALUES ('total_new_rows',?) ON CONFLICT(k) DO UPDATE SET v=v+excluded.v",
                (total_new,),
            )
            return (False, counts_j, total_new)

        duplicate, rows_json_res, total_new = self._submit_write(_tx)
        if duplicate:
            return self._dup_response(batch_id, rows_json_res, ts)

        duration_ms = (time.monotonic() - t0) * 1000.0
        self.metrics_record_ingest(duration_ms, raw_len, total_new, 1)
        return {"ok": True, "batch_id": batch_id, "duplicate": False, "accepted_rows": counts, "server_time_ms": ts}

    # ---------------- Admin queries (N+1-free, paginated, counter-backed) ----------------

    @staticmethod
    def _row_to_device_dict(r: sqlite3.Row, ts_now: int, online_window_ms: int) -> dict[str, Any]:
        last_seen = r["last_seen_ms"]
        status = r["status"]
        is_online = bool(status == "active" and last_seen is not None and int(ts_now - last_seen) <= online_window_ms)
        try:
            last_stats = json.loads(r["last_stats_json"] or "{}")
        except Exception:
            last_stats = {}
        return {
            "device_id": r["device_id"],
            "household_id": r["household_id"],
            "device_uid": r["device_uid"],
            "status": status,
            "is_online": is_online,
            "app_version": r["app_version"],
            "firmware": r["firmware"],
            "created_at_ms": r["created_at_ms"],
            "last_seen_ms": last_seen,
            "last_ip": r["last_ip"],
            "last_stats": last_stats,
            "batch_count": int(r["batch_count"] or 0),
            "row_count": int(r["row_count"] or 0),
        }

    def _device_query_sql(
        self,
        *,
        device_id: str | None = None,
        device_uid: str | None = None,
        status: str | None = None,
        household_id: str | None = None,
        q: str | None = None,
    ) -> tuple[str, str, list[Any]]:
        ts_now = now_ms()
        where = "WHERE 1=1"
        params: list[Any] = []
        if device_id:
            where += " AND d.device_id=?"
            params.append(device_id)
        if device_uid:
            where += " AND d.device_uid=?"
            params.append(device_uid)
        if household_id:
            where += " AND d.household_id=?"
            params.append(household_id)
        if status == "suspended":
            where += " AND d.status='suspended'"
        elif status == "online":
            where += " AND d.status='active' AND d.last_seen_ms>=?"
            params.append(ts_now - self.online_window_ms)
        elif status == "offline":
            where += " AND (d.status='active' AND (d.last_seen_ms IS NULL OR d.last_seen_ms<?))"
            params.append(ts_now - self.online_window_ms)
        elif status == "active":
            where += " AND d.status='active'"
        if q:
            where += " AND (instr(lower(d.device_id), lower(?))>0 OR instr(lower(d.device_uid), lower(?))>0)"
            params.extend([q, q])
        select_sql = (
            "SELECT d.device_id, d.household_id, d.device_uid, d.status, d.app_version, d.firmware, d.created_at_ms, "
            "d.last_seen_ms, d.last_ip, d.last_stats_json, "
            "COALESCE(c.batch_count, 0) AS batch_count, COALESCE(c.row_count, 0) AS row_count "
            "FROM devices d LEFT JOIN device_counters c ON c.device_id=d.device_id "
        )
        return select_sql, where, params

    def list_devices(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        q: str | None = None,
        status: str | None = None,
        household_id: str | None = None,
    ) -> dict[str, Any]:
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        sel, where, params = self._device_query_sql(status=status, household_id=household_id, q=q)
        with self._db(write=False) as conn:
            total = conn.execute("SELECT COUNT(*) FROM devices d " + where, params).fetchone()[0]
            rows = conn.execute(
                sel + where + " ORDER BY COALESCE(d.last_seen_ms, 0) DESC, d.created_at_ms DESC LIMIT ? OFFSET ?",
                params + [page_size, (page - 1) * page_size],
            ).fetchall()
        ts_now = now_ms()
        items = [self._row_to_device_dict(r, ts_now, self.online_window_ms) for r in rows]
        return {"ok": True, "total": int(total), "page": page, "page_size": page_size, "items": items}

    def list_batches(
        self,
        *,
        device_id: str | None = None,
        household_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        sql = "SELECT * FROM batches WHERE 1=1"
        params: list[Any] = []
        if device_id:
            sql += " AND device_id=?"
            params.append(device_id)
        if household_id:
            sql += " AND household_id=?"
            params.append(household_id)
        sql += " ORDER BY received_at_ms DESC, batch_id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._db(write=False) as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            b = dict(r)
            try:
                b["rows"] = json.loads(b.pop("rows_json") or "{}")
            except Exception:
                b["rows"] = {}
            out.append(b)
        return out

    def _summary_block(self, conn: sqlite3.Connection) -> dict[str, Any]:
        ts_now = now_ms()
        r = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status='suspended' THEN 1 ELSE 0 END) AS suspended, "
            "SUM(CASE WHEN status='active' AND last_seen_ms>=? THEN 1 ELSE 0 END) AS online "
            "FROM devices",
            (ts_now - self.online_window_ms,),
        ).fetchone()
        total_dev = int(r["total"] or 0)
        susp = int(r["suspended"] or 0)
        online = int(r["online"] or 0)
        sc = {row["k"]: int(row["v"]) for row in conn.execute("SELECT k,v FROM server_counters").fetchall()}
        hh_cnt = conn.execute("SELECT COUNT(*) FROM households").fetchone()[0]
        return {
            "devices_total": total_dev,
            "devices_online": online,
            "devices_offline": max(0, total_dev - online - susp),
            "devices_suspended": susp,
            "households_total": int(hh_cnt),
            "batches_total": int(sc.get("total_batches", 0)),
            "bytes_received_total": int(sc.get("total_bytes_received", 0)),
            "rows_ingested_total": int(sc.get("total_new_rows", 0)),
        }

    def summary(self) -> dict[str, Any]:
        with self._db(write=False) as conn:
            summary = self._summary_block(conn)
            row_counts = {r["table_name"]: int(r["row_count"]) for r in conn.execute("SELECT table_name,row_count FROM table_counters").fetchall()}
        rt = self._runtime_metrics()
        return {
            "ok": True,
            "server_time_ms": now_ms(),
            "summary": summary,
            "row_counts": row_counts,
            "metrics": rt,
            "households": self.list_households(),
            "batches": self.list_batches(limit=20),
        }

    def overview(
        self,
        *,
        device_id: str | None = None,
        device_uid: str | None = None,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        sel, where, params = self._device_query_sql(device_id=device_id, device_uid=device_uid, status=status)
        with self._db(write=False) as conn:
            total_matching = conn.execute("SELECT COUNT(*) FROM devices d " + where, params).fetchone()[0]
            if limit is not None:
                lim = max(1, min(10_000, int(limit)))
                off = max(0, int(offset))
                rows = conn.execute(sel + where + " ORDER BY d.created_at_ms LIMIT ? OFFSET ?", params + [lim, off]).fetchall()
            else:
                rows = conn.execute(sel + where + " ORDER BY d.created_at_ms", params).fetchall()
            summary = self._summary_block(conn)
            row_counts = {r["table_name"]: int(r["row_count"]) for r in conn.execute("SELECT table_name,row_count FROM table_counters").fetchall()}
            hh_rows = conn.execute("SELECT * FROM households ORDER BY created_at_ms").fetchall()
            b_rows = conn.execute("SELECT * FROM batches ORDER BY received_at_ms DESC, batch_id DESC LIMIT 50").fetchall()

        ts_now = now_ms()
        devices = [self._row_to_device_dict(r, ts_now, self.online_window_ms) for r in rows]
        batches = []
        for r in b_rows:
            b = dict(r)
            try:
                b["rows"] = json.loads(b.pop("rows_json") or "{}")
            except Exception:
                b["rows"] = {}
            batches.append(b)
        return {
            "ok": True,
            "server_time_ms": ts_now,
            "households": [self._household_dict(r) for r in hh_rows],
            "devices": devices,
            "batches": batches,
            "row_counts": row_counts,
            "summary": summary,
            "total_matching": int(total_matching),
            "metrics": self._runtime_metrics(),
        }

    def prometheus_metrics(self) -> str:
        with self._db(write=False) as conn:
            s = self._summary_block(conn)
            sc = {row["k"]: int(row["v"]) for row in conn.execute("SELECT k,v FROM server_counters").fetchall()}
        rt = self._runtime_metrics()
        m = rt["counters"]
        bms = rt["batch_ms"]
        i60 = rt["ingest_last_60s"]
        lines = [
            "# HELP pineameter_center_up Center server is running.",
            "# TYPE pineameter_center_up gauge",
            "pineameter_center_up 1",
            "# TYPE pineameter_center_uptime_seconds gauge",
            f"pineameter_center_uptime_seconds {rt['uptime_s']}",
            "# TYPE pineameter_center_http_requests_total counter",
            f"pineameter_center_http_requests_total{{status_class=\"2xx\"}} {m.get('requests_2xx', 0)}",
            f"pineameter_center_http_requests_total{{status_class=\"3xx\"}} {m.get('requests_3xx', 0)}",
            f"pineameter_center_http_requests_total{{status_class=\"4xx\"}} {m.get('requests_4xx', 0)}",
            f"pineameter_center_http_requests_total{{status_class=\"5xx\"}} {m.get('requests_5xx', 0)}",
            "# TYPE pineameter_center_batches_received_total counter",
            f"pineameter_center_batches_received_total {sc.get('total_batches', 0)}",
            "# TYPE pineameter_center_new_rows_total counter",
            f"pineameter_center_new_rows_total {sc.get('total_new_rows', 0)}",
            "# TYPE pineameter_center_bytes_received_total counter",
            f"pineameter_center_bytes_received_total {sc.get('total_bytes_received', 0)}",
            "# TYPE pineameter_center_duplicate_batches_total counter",
            f"pineameter_center_duplicate_batches_total {m.get('duplicate_batches_total', 0)}",
            "# TYPE pineameter_center_rate_limited_total counter",
            f"pineameter_center_rate_limited_total {m.get('rate_limited_total', 0)}",
            "# TYPE pineameter_center_busy_rejected_total counter",
            f"pineameter_center_busy_rejected_total {m.get('busy_rejected_total', 0)}",
            "# TYPE pineameter_center_active_workers gauge",
            f"pineameter_center_active_workers {self.active_workers}",            "# TYPE pineameter_center_worker_capacity gauge",
            f"pineameter_center_worker_capacity {self.max_workers}",
            "# TYPE pineameter_center_write_queue_depth gauge",
            f"pineameter_center_write_queue_depth {self._write_q.qsize()}",
            "# TYPE pineameter_center_ingest_rows_last_60s gauge",
            f"pineameter_center_ingest_rows_last_60s {i60['rows']}",
            "# TYPE pineameter_center_ingest_batches_last_60s gauge",
            f"pineameter_center_ingest_batches_last_60s {i60['batches']}",
            "# TYPE pineameter_center_batch_duration_seconds summary",
            f"pineameter_center_batch_duration_seconds{{quantile=\"0.5\"}} {bms['p50'] / 1000.0:.6f}",
            f"pineameter_center_batch_duration_seconds{{quantile=\"0.95\"}} {bms['p95'] / 1000.0:.6f}",
            f"pineameter_center_batch_duration_seconds{{quantile=\"0.99\"}} {bms['p99'] / 1000.0:.6f}",
            "# TYPE pineameter_center_devices gauge",
            f"pineameter_center_devices{{state=\"online\"}} {s['devices_online']}",
            f"pineameter_center_devices{{state=\"offline\"}} {s['devices_offline']}",
            f"pineameter_center_devices{{state=\"suspended\"}} {s['devices_suspended']}",
        ]
        return "\n".join(lines) + "\n"


DASHBOARD_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PineaMeter Center · 设备群管理台</title>
<style>
body{margin:0;background:#0f141a;color:#e8edf2;font-family:-apple-system,"PingFang SC",sans-serif;font-size:14px}
.wrap{max-width:1360px;margin:0 auto;padding:24px 20px}
h1{font-size:21px;margin:0 0 16px}h2{font-size:15px;margin:22px 0 10px;color:#93c5fd;font-weight:600}
input,select{background:#171e26;border:1px solid #2a3541;border-radius:6px;color:#e8edf2;padding:7px 10px;font-size:13px}
button{background:#24a87a;border:0;border-radius:6px;color:#fff;padding:7px 12px;font-weight:600;cursor:pointer}
button.ghost{background:#1f2933;color:#cbd5e1;padding:5px 9px;font-size:12px}
button.warn{background:#b45309;color:#fff;padding:5px 9px;font-size:12px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;align-items:center}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:12px 0}
.card{background:#151b22;border:1px solid #232d38;border-radius:8px;padding:12px 14px}
.card .k{font-size:12px;color:#8b98a5}.card .v{font-size:22px;font-weight:700;margin-top:4px}
table{width:100%;border-collapse:collapse;background:#151b22;border-radius:8px;overflow:hidden}
th,td{padding:8px 10px;border-bottom:1px solid #232d38;text-align:left;font-size:12.5px;vertical-align:middle}
th{background:#1b242e;color:#94a3b2;font-weight:600}
.muted{color:#8b98a5;font-size:12px}.mono{font-family:ui-monospace,Menlo,monospace}
.pill{display:inline-block;padding:2px 7px;border-radius:10px;font-size:11px}
</style></head><body><div class="wrap">
<h1>PineaMeter Center <span class="muted">设备群管理台</span></h1>
<div class="bar">
  <input id="tok" type="password" placeholder="Admin Token" style="width:260px">
  <button onclick="saveTok();reloadAll()">连接 / 刷新</button>
  <label class="muted"><input type="checkbox" id="auto" checked style="width:auto"> 5 秒自动刷新</label>
  <span id="msg" class="muted"></span>
  <a href="/analytics" style="margin-left:auto;color:#93c5fd;font-size:13px">前往收视洞察大屏 →</a>
</div>
<div class="cards" id="cards"></div>
<h2>设备列表（支持搜索、状态筛选与分页）</h2>
<div class="bar">
  <input id="q" placeholder="device_id / 设备序列号" style="width:220px">
  <select id="st"><option value="">全部状态</option><option value="online">在线</option><option value="offline">离线</option><option value="suspended">暂停</option></select>
  <select id="hh"><option value="">全部家庭</option></select>
  <button onclick="page=1;loadDevices()">查询</button>
  <button class="ghost" onclick="page=Math.max(1,page-1);loadDevices()">上一页</button>
  <span class="muted" id="pg"></span>
  <button class="ghost" onclick="page=page+1;loadDevices()">下一页</button>
</div>
<div style="overflow-x:auto"><table id="dtable"></table></div>
<h2>全局 / 家庭采集节奏下发</h2>
<div class="bar">
  <select id="cscope" onchange="document.getElementById('chidWrap').style.display=this.value==='household'?'inline':'none'"><option value="global">全局配置</option><option value="household">指定家庭</option></select>
  <span id="chidWrap" style="display:none"><input id="chid" placeholder="household_id" style="width:160px"></span>
  <input id="hb_s" placeholder="心跳间隔秒(10-3600)" style="width:170px">
  <input id="sy_s" placeholder="同步间隔秒(15-86400)" style="width:170px">
  <input id="bm_r" placeholder="每批行数(50-2000)" style="width:150px">
  <input id="lg_s" placeholder="封口延迟秒(0-600)" style="width:150px">
  <button onclick="pushConfig()">下发配置</button>
</div>
<h2>最近批次（最近 20 条）</h2>
<div style="overflow-x:auto"><table id="btable"></table></div>
</div><script>
let tok='', page=1, pageSize=30, total=0, lastHHJson='', allHHCache=[];
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmt(ms){return ms?new Date(ms).toLocaleString():'-'}
function saveTok(){tok=document.getElementById('tok').value.trim();localStorage.setItem('pm_admin_token',tok)}
async function api(path,opts){
  const o=Object.assign({},opts||{});o.headers=Object.assign({'X-Admin-Token':tok,'Content-Type':'application/json'},(opts&&opts.headers)||{});
  const r=await fetch(path,o);const t=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error('HTTP '+r.status+' '+(t.error||''));return t;
}
function pendSum(p){if(!p||typeof p!=='object')return 0;return Object.values(p).reduce((a,b)=>a+(typeof b==='number'?b:0),0)}
async function loadSummary(){
  const d=await api('/api/admin/summary');const s=d.summary,m=d.metrics;allHHCache=d.households||[];
  const cards=[
    ['在线设备',s.devices_online+' / '+s.devices_total],['离线设备',s.devices_offline],['暂停设备',s.devices_suspended],
    ['累计批次',s.batches_total],['累计入库行',s.rows_ingested_total],['近 60s 入库行',m.ingest_last_60s.rows],
    ['批次 P95 (ms)',m.batch_ms.p95],['活跃线程',m.active_workers]
  ];
  document.getElementById('cards').innerHTML=cards.map(c=>'<div class="card"><div class="k">'+esc(c[0])+'</div><div class="v">'+esc(c[1])+'</div></div>').join('');
  const hj=JSON.stringify(allHHCache.map(h=>[h.id,h.name]));
  if(hj!==lastHHJson){lastHHJson=hj;const sel=document.getElementById('hh');const cur=sel.value;
    sel.innerHTML='<option value="">全部家庭</option>'+allHHCache.map(h=>'<option value="'+esc(h.id)+'">'+esc(h.name)+' ('+esc(h.id)+')</option>').join('');sel.value=cur;}
  let bh='<tr><th>device_id</th><th>batch_id</th><th>收到时间</th><th>行数</th></tr>';
  for(const b of d.batches)bh+='<tr><td class="mono">'+esc(b.device_id)+'</td><td class="mono">'+esc(b.batch_id.slice(0,20))+'…</td><td>'+fmt(b.received_at_ms)+'</td><td>'+esc(JSON.stringify(b.rows))+'</td></tr>';
  document.getElementById('btable').innerHTML=bh;
}
async function loadDevices(){
  const p=new URLSearchParams({page:String(page),page_size:String(pageSize)});
  const q=document.getElementById('q').value.trim(),st=document.getElementById('st').value,hh=document.getElementById('hh').value;
  if(q)p.set('q',q);if(st)p.set('status',st);if(hh)p.set('household_id',hh);
  const d=await api('/api/admin/devices?'+p.toString());total=d.total;
  const maxP=Math.max(1,Math.ceil(total/pageSize));
  if(page>maxP){page=maxP;return loadDevices();}
  document.getElementById('pg').textContent='第 '+page+' / '+maxP+' 页 · 共 '+total+' 台';
  const hhNames={};for(const h of allHHCache)hhNames[h.id]=h.name;
  let h='<tr><th>device_id</th><th>设备 UID</th><th>家庭</th><th>版本</th><th>最后心跳</th><th>批次</th><th>记录</th><th>待传</th><th>状态</th><th>操作</th></tr>';
  for(const dv of d.items){
    const stPill=dv.status==='suspended'?'<span class="pill" style="background:#7c2d12;color:#fed7aa">暂停</span>':(dv.is_online?'<span class="pill" style="background:#064e3b;color:#6ee7b7">在线</span>':'<span class="pill" style="background:#3f2d0b;color:#fcd34d">离线</span>');
    const actBtn=dv.status==='suspended'
      ?'<button class="ghost" data-act="activate" data-id="'+esc(dv.device_id)+'">恢复</button>'
      :'<button class="warn" data-act="suspend" data-id="'+esc(dv.device_id)+'">暂停</button>';
    h+='<tr><td class="mono">'+esc(dv.device_id)+'</td><td class="mono">'+esc(dv.device_uid)+'</td><td>'+esc(hhNames[dv.household_id]||dv.household_id)+'</td><td>'+esc(dv.app_version||'-')+'</td><td>'+fmt(dv.last_seen_ms)+'</td><td>'+dv.batch_count+'</td><td>'+dv.row_count+'</td><td>'+pendSum(dv.last_stats&&dv.last_stats.pending)+'</td><td>'+stPill+'</td><td>'+actBtn+' <button class="ghost" data-act="cmd" data-id="'+esc(dv.device_id)+'">命令</button> <button class="ghost" data-act="rotate" data-id="'+esc(dv.device_id)+'">轮换密钥</button></td></tr>';
  }
  document.getElementById('dtable').innerHTML=h;
}
async function manage(id,action){try{await api('/api/admin/devices/manage',{method:'POST',body:JSON.stringify({device_id:id,action})});await reloadAll()}catch(e){alert(e.message)}}
async function rotateSecret(id){if(!confirm('确认为 '+id+' 轮换设备密钥？旧密钥将立即失效。'))return;try{const r=await api('/api/admin/devices/manage',{method:'POST',body:JSON.stringify({device_id:id,action:'rotate_secret'})});prompt('新密钥（仅显示这一次，请立即妥善保存）：',r.device_secret)}catch(e){alert(e.message)}}
async function sendCmd(id){
  const t=prompt('命令类型（例如 set_profile）','set_profile');if(!t)return;
  const p=prompt('命令参数 JSON（可选）','{}');if(p===null)return;
  let obj={};try{obj=p.trim()?JSON.parse(p):{}}catch(e){alert('参数 JSON 无效');return}
  try{await api('/api/admin/commands',{method:'POST',body:JSON.stringify({device_id:id,type:t,payload:obj})});alert('命令已入队')}catch(e){alert(e.message)}
}
async function pushConfig(){
  const scope=document.getElementById('cscope').value,cfg={};
  const fields=[['heartbeat_interval_s','hb_s',parseFloat],['sync_interval_s','sy_s',parseFloat],['batch_max_rows','bm_r',parseInt],['lag_seconds','lg_s',parseInt]];
  for(const [k,id,fn] of fields){const v=document.getElementById(id).value.trim();if(v)cfg[k]=fn(v)}
  if(!Object.keys(cfg).length){alert('至少填写一项要修改的配置');return}
  const body={scope,config:cfg};if(scope==='household')body.household_id=document.getElementById('chid').value.trim();
  try{const r=await api('/api/admin/config',{method:'POST',body:JSON.stringify(body)});alert('已下发，config_version='+r.config_version+'，设备下次心跳自动生效')}catch(e){alert(e.message)}
}
async function reloadAll(){if(!tok){document.getElementById('msg').textContent='请输入 Admin Token';return}try{await loadSummary();await loadDevices();document.getElementById('msg').textContent='已更新 '+new Date().toLocaleTimeString()}catch(e){document.getElementById('msg').textContent='加载失败: '+e.message}}
document.getElementById('dtable').addEventListener('click',function(e){
  const b=e.target.closest('button');if(!b)return;
  const id=b.getAttribute('data-id'),act=b.getAttribute('data-act');
  if(act==='suspend'||act==='activate')manage(id,act);
  else if(act==='cmd')sendCmd(id);
  else if(act==='rotate')rotateSecret(id);
});
tok=localStorage.getItem('pm_admin_token')||'';document.getElementById('tok').value=tok;
if(tok)reloadAll();
setInterval(()=>{if(document.getElementById('auto').checked&&tok)reloadAll()},5000);
</script></body></html>"""


class CenterHandler(BaseHTTPRequestHandler):
    server_version = "PineaMeterCenter/0.2"
    protocol_version = "HTTP/1.0"
    timeout = 15
    disable_nagle_algorithm = True

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    @property
    def app(self) -> CenterApp:
        return self.server.app  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8", retry_after: int | float | None = None) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if retry_after is not None:
            self.send_header("Retry-After", str(max(1, int(math.ceil(float(retry_after))))))
        self.end_headers()
        self.app.metrics_record_http_status(int(status))
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj: Any, status: int = 200, retry_after: int | float | None = None) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), retry_after=retry_after)

    def _read_body(self, max_bytes: int) -> bytes:
        if str(self.headers.get("Transfer-Encoding") or "").strip().lower() not in ("", "identity"):
            raise ApiError(400, "Transfer-Encoding chunked is not supported; send Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError(400, "invalid Content-Length") from None
        if length < 0 or length > max_bytes:
            raise ApiError(413, "request body too large")
        if length == 0:
            return b""
        try:
            data = self.rfile.read(length)
        except Exception:
            raise ApiError(408, "request body read timeout or interrupted") from None
        if len(data) != length:
            raise ApiError(400, "incomplete request body")
        return data

    def _read_json(self, max_bytes: int | None = None) -> dict[str, Any]:
        raw = self._read_body(max_bytes if max_bytes is not None else self.app.max_json_bytes)
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "invalid JSON body") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "JSON body must be an object")
        return obj

    def _require_admin(self) -> None:
        tok = str(self.headers.get("X-Admin-Token") or "").strip()
        if not tok:
            auth = str(self.headers.get("Authorization") or "")
            if auth.lower().startswith("bearer "):
                tok = auth[7:].strip()
        if not tok or not hmac.compare_digest(tok, self.app.admin_token):
            raise ApiError(401, "admin token required")

    def _require_device(self) -> dict[str, Any]:
        return self.app.authenticate_device(self.headers)

    def _remote_ip(self) -> str:
        return str(self.client_address[0]) if self.client_address else ""

    @staticmethod
    def _qs_int(qs: dict[str, list[str]], key: str, default: int, lo: int, hi: int) -> int:
        try:
            v = int((qs.get(key) or [default])[0])
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    def _dispatch(self, method: str) -> None:
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        try:
            if method == "GET":
                if path == "/":
                    return self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/analytics":
                    return self._send(200, ANALYTICS_HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/report":
                    return self._send(200, REPORT_HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/households":
                    return self._send(200, HOUSEHOLDS_HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/health":
                    return self._json({"ok": True, "service": "pineameter-center", "server_time_ms": now_ms()})
                if path == "/api/admin/overview":
                    self._require_admin()
                    lim_raw = (qs.get("limit") or [None])[0]
                    lim = self._qs_int(qs, "limit", 0, 1, 10_000) if lim_raw is not None else None
                    return self._json(self.app.overview(
                        device_id=(qs.get("device_id") or [None])[0] or None,
                        device_uid=(qs.get("device_uid") or [None])[0] or None,
                        status=(qs.get("status") or [None])[0] or None,
                        limit=lim,
                        offset=self._qs_int(qs, "offset", 0, 0, 10_000_000),
                    ))
                if path == "/api/admin/summary":
                    self._require_admin()
                    return self._json(self.app.summary())
                if path == "/api/admin/devices":
                    self._require_admin()
                    return self._json(self.app.list_devices(
                        page=self._qs_int(qs, "page", 1, 1, 10_000_000),
                        page_size=self._qs_int(qs, "page_size", 50, 1, 200),
                        q=(qs.get("q") or [None])[0] or None,
                        status=(qs.get("status") or [None])[0] or None,
                        household_id=(qs.get("household_id") or [None])[0] or None,
                    ))
                if path == "/api/admin/batches":
                    self._require_admin()
                    return self._json({"ok": True, "batches": self.app.list_batches(
                        device_id=(qs.get("device_id") or [None])[0] or None,
                        household_id=(qs.get("household_id") or [None])[0] or None,
                        limit=self._qs_int(qs, "limit", 50, 1, 200),
                        offset=self._qs_int(qs, "offset", 0, 0, 10_000_000),
                    )})
                if path == "/api/admin/commands":
                    self._require_admin()
                    return self._json({"ok": True, "commands": self.app.list_commands(
                        device_id=(qs.get("device_id") or [None])[0] or None,
                        household_id=(qs.get("household_id") or [None])[0] or None,
                        status=(qs.get("status") or [None])[0] or None,
                        limit=self._qs_int(qs, "limit", 50, 1, 200),
                        offset=self._qs_int(qs, "offset", 0, 0, 10_000_000),
                    )})
                if path == "/api/admin/households":
                    self._require_admin()
                    return self._json({"ok": True, "households": self.app.list_households()})
                if path.startswith("/api/admin/analytics/"):
                    self._require_admin()
                    an = self.app.analytics
                    try:
                        if path == "/api/admin/analytics/households":
                            limit_q = int((qs.get("limit") or ["30"])[0] or 30)
                            offset_q = max(0, int((qs.get("offset") or ["0"])[0] or 0))
                            return self._json(an.households_list(
                                hours=self._qs_int(qs, "hours", 24, 1, 336),
                                limit=max(1, min(100, limit_q)), offset=offset_q,
                                q=((qs.get("q") or [None])[0] or None),
                                sort=((qs.get("sort") or ["watch_desc"])[0] or "watch_desc"),
                                tag=((qs.get("tag") or [None])[0] or None),
                            ))
                        if path == "/api/admin/analytics/households/detail":
                            hid_q = str((qs.get("household_id") or [""])[0] or "")
                            if not hid_q:
                                raise ValueError("household_id required")
                            return self._json(an.household_detail(hid_q, hours=self._qs_int(qs, "hours", 24, 1, 336)))
                        if path == "/api/admin/analytics/trends":
                            ch_raw = str((qs.get("channels") or [""])[0] or "")
                            ch_list = [c.strip() for c in ch_raw.split(",") if c.strip()] if ch_raw else None
                            inc_u = str((qs.get("include_unlocked") or ["0"])[0]).lower() in ("1", "true", "yes")
                            cmp_y = str((qs.get("compare_yesterday") or ["1"])[0]).lower() not in ("0", "false", "no")
                            f_q = self._qs_int(qs, "from_ts", 0, 0, 4_000_000_000) if (qs.get("from_ts") or [None])[0] is not None else None
                            t_q = self._qs_int(qs, "to_ts", 0, 0, 4_000_000_000) if (qs.get("to_ts") or [None])[0] is not None else None
                            return self._json(an.trends(
                                hours=self._qs_int(qs, "hours", 24, 1, 336),
                                from_ts=f_q, to_ts=t_q,
                                bucket_s=self._qs_int(qs, "bucket_s", 0, 0, 3600),
                                top_channels=self._qs_int(qs, "top_channels", 6, 1, 12),
                                channel_keys=ch_list, include_unlocked=inc_u, compare_yesterday=cmp_y,
                            ))
                        if path == "/api/admin/analytics/audience-metrics":
                            f_q = self._qs_int(qs, "from_ts", 0, 0, 4_000_000_000) if (qs.get("from_ts") or [None])[0] is not None else None
                            t_q = self._qs_int(qs, "to_ts", 0, 0, 4_000_000_000) if (qs.get("to_ts") or [None])[0] is not None else None
                            r_q = self._qs_int(qs, "reach_min_s", 60, 1, 1800) if (qs.get("reach_min_s") or [None])[0] is not None else None
                            return self._json(an.audience_metrics(hours=self._qs_int(qs, "hours", 24, 1, 336), from_ts=f_q, to_ts=t_q, reach_min_s=r_q))
                        if path == "/api/admin/analytics/regions":
                            f_q = self._qs_int(qs, "from_ts", 0, 0, 4_000_000_000) if (qs.get("from_ts") or [None])[0] is not None else None
                            t_q = self._qs_int(qs, "to_ts", 0, 0, 4_000_000_000) if (qs.get("to_ts") or [None])[0] is not None else None
                            return self._json(an.regions_breakdown(hours=self._qs_int(qs, "hours", 24, 1, 336), from_ts=f_q, to_ts=t_q))
                        if path == "/api/admin/analytics/settings":
                            return self._json(an.get_analytics_settings())
                        if path == "/api/admin/analytics/overview":
                            return self._json(an.overview(window_s=self._qs_int(qs, "window_s", 60, 5, 3600)))
                        if path == "/api/admin/analytics/channels/now":
                            return self._json(an.channels_now(window_s=self._qs_int(qs, "window_s", 60, 5, 3600)))
                        if path == "/api/admin/analytics/channels/share":
                            f_raw = self._qs_int(qs, "from_ts", 0, 0, 4_000_000_000) if (qs.get("from_ts") or [None])[0] is not None else None
                            t_raw = self._qs_int(qs, "to_ts", 0, 0, 4_000_000_000) if (qs.get("to_ts") or [None])[0] is not None else None
                            return self._json(an.channels_share(from_ts=f_raw, to_ts=t_raw, hours=self._qs_int(qs, "hours", 24, 1, 336)))
                        if path == "/api/admin/analytics/time-heatmap":
                            return self._json(an.time_heatmap(hours=self._qs_int(qs, "hours", 24, 1, 168), top_channels=self._qs_int(qs, "top_channels", 8, 1, 16)))
                        if path == "/api/admin/analytics/audience-profile":
                            return self._json(an.audience_profile(hours=self._qs_int(qs, "hours", 24, 1, 336)))
                        if path == "/api/admin/analytics/report":
                            return self._json(an.report_payload(hours=self._qs_int(qs, "hours", 24, 1, 336)))
                        if path == "/api/admin/analytics/export.csv":
                            raw = an.export_csv((qs.get("kind") or ["channel_share"])[0], hours=self._qs_int(qs, "hours", 24, 1, 336))
                            return self._send(200, raw, "text/csv; charset=utf-8")
                    except ValueError as ve:
                        raise ApiError(400, str(ve)) from None
                    return self._json({"ok": False, "error": "not found"}, 404)
                if path == "/metrics":
                    self._require_admin()
                    return self._send(200, self.app.prometheus_metrics().encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")
                if path == "/v1/device/config":
                    dev = self._require_device()
                    return self._json(self.app.get_config(dev))
                return self._json({"ok": False, "error": "not found"}, 404)

            if method == "POST":
                if path == "/api/admin/households":
                    self._require_admin()
                    hh = self.app.create_household(self._read_json())
                    return self._json({"ok": True, "household": hh}, 201)
                if path == "/api/admin/pairing-codes":
                    self._require_admin()
                    return self._json({"ok": True, **self.app.create_pairing_code(self._read_json())}, 201)
                if path == "/api/admin/pairing-codes/batch":
                    self._require_admin()
                    return self._json(self.app.create_pairing_codes_batch(self._read_json()), 201)
                if path == "/api/admin/commands":
                    self._require_admin()
                    body = self._read_json()
                    cmd = self.app.create_command(body)
                    if body.get("household_id") and not body.get("device_id"):
                        return self._json({"ok": True, **cmd}, 201)
                    return self._json({"ok": True, "command": cmd}, 201)
                if path == "/api/admin/analytics/settings":
                    self._require_admin()
                    body = self._read_json()
                    try:
                        u_val = body.get("universe_population")
                        r_val = body.get("reach_min_s")
                        u_int = int(u_val) if u_val is not None and u_val != "" else None
                        r_int = int(r_val) if r_val is not None and r_val != "" else None
                    except (TypeError, ValueError):
                        raise ApiError(400, "universe_population and reach_min_s must be integers") from None
                    try:
                        return self._json(self.app.analytics.update_analytics_settings(universe_population=u_int, reach_min_s=r_int))
                    except ValueError as ve:
                        raise ApiError(400, str(ve)) from None
                if path == "/api/admin/analytics/rebuild-rollups":
                    self._require_admin()
                    return self._json(self.app.analytics.rebuild_all_rollups())
                if path == "/api/admin/config":
                    self._require_admin()
                    return self._json(self.app.update_config(self._read_json()))
                if path == "/api/admin/devices/manage":
                    self._require_admin()
                    return self._json(self.app.manage_device(self._read_json()))
                if path == "/v1/device/enroll":
                    body = self._read_json()
                    return self._json(self.app.enroll(body, remote_ip=self._remote_ip()), 201)
                if path == "/v1/device/heartbeat":
                    dev = self._require_device()
                    body = self._read_json()
                    return self._json(self.app.heartbeat(dev, body, remote_ip=self._remote_ip()))
                if path == "/v1/device/batches":
                    dev = self._require_device()
                    raw = self._read_body(self.app.max_batch_bytes)
                    return self._json(self.app.store_batch(dev, raw, str(self.headers.get("Content-Encoding") or "")))
                if path == "/v1/device/commands/ack":
                    dev = self._require_device()
                    return self._json(self.app.ack_command(dev, self._read_json()))
                return self._json({"ok": False, "error": "not found"}, 404)

            return self._json({"ok": False, "error": "method not allowed"}, 405)
        except ApiError as exc:
            return self._json({"ok": False, "error": exc.message}, exc.status, retry_after=exc.retry_after)
        except Exception as exc:  # keep server alive, don't leak stack traces to clients
            return self._json({"ok": False, "error": f"internal error: {type(exc).__name__}"}, 500)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


class CenterHTTPServer(ThreadingHTTPServer):
    """HTTP server with a bounded worker pool and non-blocking 503 backpressure."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256

    def __init__(self, server_address: tuple[str, int], app: CenterApp):
        self.app = app
        super().__init__(server_address, CenterHandler)
        self._executor = ThreadPoolExecutor(max_workers=app.max_workers, thread_name_prefix="center-http")
        self._pool_sem = threading.BoundedSemaphore(app.max_workers + app.max_queue)

    def handle_error(self, request: Any, client_address: Any) -> None:
        return

    def _send_busy(self, request: Any) -> None:
        body = b'{"ok":false,"error":"server busy, retry later"}'
        retry = max(1, int(math.ceil(self.app.busy_retry_after_s)))
        hdr = (
            f"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nRetry-After: {retry}\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        try:
            request.sendall(hdr + body)
            # Drain in-flight request body briefly so closing does not send TCP RST before client reads 503.
            try:
                request.shutdown(socket.SHUT_WR)
            except Exception:
                pass
            try:
                request.settimeout(0.05)
                deadline = time.monotonic() + 0.4
                drained = 0
                max_drain = 8 * 1024 * 1024
                while drained < max_drain and time.monotonic() < deadline:
                    chunk = request.recv(min(65536, max_drain - drained))
                    if not chunk:
                        break
                    drained += len(chunk)
            except Exception:
                pass
        except Exception:
            pass
        self.app.metrics_inc("busy_rejected_total")
        self.app.metrics_record_http_status(503)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._pool_sem.acquire(blocking=False):
            try:
                self._send_busy(request)
            finally:
                self.shutdown_request(request)
            return
        try:
            self._executor.submit(self._pool_worker, request, client_address)
        except Exception:
            self._pool_sem.release()
            self.shutdown_request(request)

    def _pool_worker(self, request: Any, client_address: Any) -> None:
        self.app.worker_enter()
        try:
            self.finish_request(request, client_address)
        except Exception:
            pass
        finally:
            self.app.worker_exit()
            self.shutdown_request(request)
            self._pool_sem.release()

    def server_close(self) -> None:
        try:
            self._executor.shutdown(wait=True, cancel_futures=True)
        finally:
            try:
                self.app.close()
            finally:
                super().server_close()


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    data_dir: str | Path = "server/data",
    admin_token: str | None = None,
    **app_kwargs: Any,
) -> CenterHTTPServer:
    data_path = Path(data_dir)
    if admin_token is None:
        admin_token = os.environ.get("PINEAMETER_CENTER_ADMIN_TOKEN") or ""
    admin_token = str(admin_token).strip()
    if not admin_token:
        token_file = data_path / "admin_token"
        if token_file.is_file():
            admin_token = token_file.read_text(encoding="utf-8").strip()
        if not admin_token:
            admin_token = secrets.token_urlsafe(24)
            data_path.mkdir(parents=True, exist_ok=True)
            tmp = token_file.with_suffix(".tmp")
            tmp.write_text(admin_token + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, token_file)
    if not is_loopback_host(host) and len(admin_token) < 16:
        raise ValueError("non-loopback bind requires an admin token of at least 16 chars")
    app = CenterApp(data_path, admin_token, **app_kwargs)
    srv = CenterHTTPServer((host, port), app)
    return srv


def serve(
    host: str = "127.0.0.1",
    port: int = 8787,
    data_dir: str = "server/data",
    admin_token: str | None = None,
    mock_cfg: dict[str, Any] | None = None,
    **app_kwargs: Any,
) -> int:
    if mock_cfg is not None:
        app_kwargs["mock_mode"] = True
    try:
        httpd = create_server(host, port, data_dir, admin_token, **app_kwargs)
    except Exception as exc:
        print(f"启动失败: {exc}", file=sys.stderr)
        return 2
    sim = None
    if mock_cfg is not None:
        try:
            from .mock_mode import MockFleetSimulator
        except ImportError:
            from mock_mode import MockFleetSimulator
        sim = MockFleetSimulator(
            httpd.app,
            households=int(mock_cfg.get("households", 50)),
            devices=int(mock_cfg.get("devices", 60)),
            hours=int(mock_cfg.get("hours", 24)),
            seed=int(mock_cfg.get("seed", 42)),
            live=bool(mock_cfg.get("live", True)),
            interval_s=float(mock_cfg.get("interval_s", 2.0)),
        )
        httpd.app._mock_sim = sim
        print("正在生成 mock 多家庭模拟数据…", flush=True)
        t0 = time.time()
        sim.start()
        print(f"mock 数据生成完成（耗时 {time.time() - t0:.1f}s），后台实时模拟 {'开启' if sim.live else '关闭'}", flush=True)
    actual_port = httpd.server_address[1]
    base_url = f"http://{host}:{actual_port}"
    print(f"PineaMeter Center listening: {base_url}", flush=True)
    print(f"数据大屏: {base_url}/analytics  |  汇报页: {base_url}/report  |  设备管理台: {base_url}/", flush=True)
    print(f"data_dir: {Path(data_dir).resolve()}", flush=True)
    print(f"admin_token file: {Path(data_dir).resolve() / 'admin_token'}", flush=True)
    if mock_cfg is not None and is_loopback_host(host):
        tok_val = httpd.app.admin_token
        print(f"[MOCK 本机预览] 大屏直达链接: {base_url}/analytics?token={tok_val}", flush=True)
        print(f"[MOCK] admin_token: {tok_val}", flush=True)
    print(f"workers: {httpd.app.max_workers}, queue: {httpd.app.max_queue}", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="PineaMeter Center Server (fleet scale)")
    p.add_argument("action", choices=["serve", "mock"], nargs="?", default="serve")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--data-dir", default=None, help="serve 默认 server/data；mock 默认独立目录 server/mock_data（不污染真实数据）")
    p.add_argument("--mock-households", type=int, default=50)
    p.add_argument("--mock-devices", type=int, default=60)
    p.add_argument("--mock-hours", type=int, default=24)
    p.add_argument("--mock-seed", type=int, default=42)
    p.add_argument("--no-mock-live", action="store_true", help="mock 模式只生成静态历史，不启动实时模拟线程")
    p.add_argument("--archive-batches", action="store_true", help="mock 模式下也保存原始批次 .gz 文件（默认不保存以免刷盘）")
    p.add_argument("--admin-token", default=None)
    p.add_argument("--max-workers", type=int, default=int(os.environ.get("PINEAMETER_CENTER_WORKERS", "64")))
    p.add_argument("--max-queue", type=int, default=int(os.environ.get("PINEAMETER_CENTER_QUEUE", "256")))
    p.add_argument("--max-uncompressed-mb", type=int, default=32)
    p.add_argument("--command-lease-s", type=float, default=120.0)
    p.add_argument("--no-batch-archive", action="store_true", help="disable raw .json.gz batch file archival (data still stored in SQLite)")
    p.add_argument("--group-commit-size", type=int, default=32)
    p.add_argument("--group-commit-window-ms", type=float, default=4.0)
    args = p.parse_args(argv)
    is_mock = args.action == "mock"
    data_dir = args.data_dir or ("server/mock_data" if is_mock else "server/data")
    archive = (not args.no_batch_archive) if not is_mock else bool(args.archive_batches)
    mock_cfg = None
    if is_mock:
        mock_cfg = {
            "households": max(1, args.mock_households),
            "devices": max(1, args.mock_devices),
            "hours": max(1, args.mock_hours),
            "seed": args.mock_seed,
            "live": not args.no_mock_live,
        }
    return serve(
        args.host,
        args.port,
        data_dir,
        args.admin_token,
        mock_cfg=mock_cfg,
        max_workers=max(1, args.max_workers),
        max_queue=max(0, args.max_queue),
        max_uncompressed_bytes=max(1024, args.max_uncompressed_mb * 1024 * 1024),
        command_lease_s=max(5.0, args.command_lease_s),
        archive_batches=archive,
        group_commit_size=max(1, args.group_commit_size),
        group_commit_window_ms=max(0.0, args.group_commit_window_ms),
    )


if __name__ == "__main__":
    raise SystemExit(main())
