"""Store-and-forward cloud sync agent for PineaMeter (MVP).

Runs on the board (or Mac for offline testing) as a background thread/task:
- Reads finalized rows from local SQLite with per-table cursors saved in
  `cloud_sync_state` (only advances after the server confirms a batch).
- Packages rows into gzip JSON batches and uploads them over HTTPS with
  per-device auth (`X-Device-Id` + `Authorization: Bearer <device_secret>`).
- Sends periodic heartbeats with queue/health stats and stores server commands
  for the host runtime to consume.
- At-least-once semantics: server deduplicates batch_id and upserts rows by
  unique row keys, so retries after lost responses are safe.

Stdlib only (urllib, sqlite3, gzip, json) so it runs on the board and Mac.
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
import random
import sqlite3
import sys
import threading
import time
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest

SCHEMA_VERSION = 1
STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS cloud_sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cloud_sync_pending (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    batch_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    cursors_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);
"""


class CloudSyncError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after_s: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after_s = retry_after_s


def load_cloud_config(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Resolve cloud sync config from settings['cloud'] + environment overrides."""
    import os

    raw = settings.get("cloud") if isinstance(settings, Mapping) else None
    cfg = dict(raw) if isinstance(raw, Mapping) else {}
    base_url = str(cfg.get("base_url") or os.environ.get("PINEAMETER_CLOUD_BASE_URL") or "").strip()
    device_id = str(cfg.get("device_id") or os.environ.get("PINEAMETER_DEVICE_ID") or "").strip()
    device_secret = str(cfg.get("device_secret") or os.environ.get("PINEAMETER_DEVICE_SECRET") or "").strip()
    enabled = bool(cfg.get("enabled", bool(base_url and device_id and device_secret)))
    return {
        "enabled": bool(enabled and base_url and device_id and device_secret),
        "base_url": base_url.rstrip("/"),
        "device_id": device_id,
        "device_secret": device_secret,
        "heartbeat_interval_s": float(cfg.get("heartbeat_interval_s", 60) or 60),
        "sync_interval_s": float(cfg.get("sync_interval_s", 600) or 600),
        "batch_max_rows": int(cfg.get("batch_max_rows", 500) or 500),
        "lag_seconds": int(cfg.get("lag_seconds", 30) or 0),
        "timeout_s": float(cfg.get("timeout_s", 10) or 10),
        "app_version": str(cfg.get("app_version") or "0.1.0"),
        "max_backoff_s": float(cfg.get("max_backoff_s", 300) or 300),
        "jitter_ratio": float(cfg.get("jitter_ratio", 0.2) if cfg.get("jitter_ratio") is not None else 0.2),
        "max_batches_per_cycle": int(cfg.get("max_batches_per_cycle", 20) or 20),
        "sync_time_budget_s": float(cfg.get("sync_time_budget_s", 20) or 20),
    }


class CloudSyncAgent:
    def __init__(
        self,
        db_path: str | Path,
        base_url: str,
        device_id: str,
        device_secret: str,
        *,
        heartbeat_interval_s: float = 60.0,
        sync_interval_s: float = 600.0,
        batch_max_rows: int = 500,
        lag_seconds: int = 30,
        timeout_s: float = 10.0,
        app_version: str = "0.1.0",
        max_batches_per_cycle: int = 20,
        max_backoff_s: float = 300.0,
        jitter_ratio: float = 0.2,
        sync_time_budget_s: float = 20.0,
        now_fn=time.time,
    ) -> None:
        self.db_path = Path(db_path)
        self.base_url = str(base_url).rstrip("/")
        self.device_id = str(device_id)
        self.device_secret = str(device_secret)
        self.heartbeat_interval_s = max(5.0, float(heartbeat_interval_s))
        self.sync_interval_s = max(5.0, float(sync_interval_s))
        self.batch_max_rows = max(1, int(batch_max_rows))
        self.lag_seconds = max(0, int(lag_seconds))
        self.timeout_s = max(1.0, float(timeout_s))
        self.app_version = str(app_version)
        self.max_batches_per_cycle = max(1, int(max_batches_per_cycle))
        self.max_backoff_s = max(10.0, float(max_backoff_s))
        self.jitter_ratio = max(0.0, float(jitter_ratio))
        self.sync_time_budget_s = max(1.0, float(sync_time_budget_s))
        self.config_version = 0
        self._now = now_fn
        self.commands: list[dict[str, Any]] = []
        self.last_error: str = ""
        self._init_state()

    # ---------------- local SQLite state ----------------

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_state(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._conn()
        try:
            conn.executescript(STATE_TABLE_SQL)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _get_state(conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM cloud_sync_state WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    @staticmethod
    def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT OR REPLACE INTO cloud_sync_state(key,value) VALUES (?,?)", (key, str(value)))

    def pending_counts(self) -> dict[str, int]:
        """Rough pending row counts for heartbeat visibility."""
        conn = self._conn()
        try:
            out: dict[str, int] = {}
            vt = int(self._get_state(conn, "viewer_ts", "0") or 0)
            out["viewer_seconds"] = conn.execute(
                "SELECT COUNT(*) FROM viewer_seconds WHERE ts_sec > ?", (vt,)
            ).fetchone()[0]
            aid = int(self._get_state(conn, "audit_id", "0") or 0)
            out["model_calls_audit"] = conn.execute(
                "SELECT COUNT(*) FROM model_calls_audit WHERE id > ?", (aid,)
            ).fetchone()[0]
            st = int(self._get_state(conn, "session_started_ms", "0") or 0)
            out["sessions"] = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE started_at_ms > ?", (st,)
            ).fetchone()[0]
            et = int(self._get_state(conn, "segment_end_ms", "0") or 0)
            out["playback_segments"] = conn.execute(
                "SELECT COUNT(*) FROM playback_segments WHERE end_ts_ms IS NOT NULL AND end_ts_ms > ?", (et,)
            ).fetchone()[0]
            return out
        finally:
            conn.close()

    # ---------------- HTTP ----------------

    def _headers(self, content_type: str | None = None, content_encoding: str | None = None) -> dict[str, str]:
        h = {
            "X-Device-Id": self.device_id,
            "Authorization": "Bearer " + self.device_secret,
            "Accept": "application/json",
            "User-Agent": "PineaMeter-Sync/" + self.app_version,
        }
        if content_type:
            h["Content-Type"] = content_type
        if content_encoding:
            h["Content-Encoding"] = content_encoding
        return h

    def _post(self, path: str, payload: Mapping[str, Any], *, gzip_body: bool = False) -> dict[str, Any]:
        url = self.base_url + path
        raw = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        headers = self._headers("application/json")
        if gzip_body:
            raw = gzip.compress(raw)
            headers["Content-Encoding"] = "gzip"
        req = urlrequest.Request(url, data=raw, headers=headers, method="POST")
        try:
            with urlrequest.urlopen(req, timeout=self.timeout_s) as r:
                body = r.read(8 * 1024 * 1024)
            obj = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(obj, dict):
                raise CloudSyncError("unexpected server response")
            return obj
        except urlerror.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(1024).decode("utf-8", errors="ignore")
            except Exception:
                pass
            retry_after = None
            try:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                if ra is not None:
                    retry_after = max(0.0, float(str(ra).strip()))
            except (TypeError, ValueError):
                retry_after = None
            raise CloudSyncError(f"HTTP {exc.code}: {detail[:200]}", status=exc.code, retry_after_s=retry_after) from None
        except CloudSyncError:
            raise
        except Exception as exc:
            raise CloudSyncError(f"request failed: {type(exc).__name__}: {exc}") from None

    # ---------------- batch collection ----------------

    def collect_batch(self, now_ms: int | None = None) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Collect one batch of finalized local rows.

        Returns (payload, new_cursor_values) or None when nothing is pending.
        """
        now_s = int((now_ms if now_ms is not None else self._now() * 1000) // 1000)
        upper_s = now_s - self.lag_seconds
        conn = self._conn()
        try:
            pending = conn.execute(
                "SELECT batch_id, payload_json, cursors_json FROM cloud_sync_pending WHERE id=1"
            ).fetchone()
            if pending is not None:
                try:
                    return json.loads(pending["payload_json"]), json.loads(pending["cursors_json"])
                except Exception:
                    # corrupted pending row: drop so we can rebuild from local cursors
                    with conn:
                        conn.execute("DELETE FROM cloud_sync_pending WHERE id=1")
            tables: dict[str, list[dict[str, Any]]] = {}
            new_cursors: dict[str, Any] = {}

            v_ts = int(self._get_state(conn, "viewer_ts", "0") or 0)
            v_rows = conn.execute(
                """
                SELECT v.*, e.member_label AS x_member_label, e.distance_m AS x_distance_m,
                       e.sound_activity AS x_sound_activity
                FROM viewer_seconds v
                LEFT JOIN viewer_second_extra e
                  ON e.session_id = v.session_id AND e.ts_sec = v.ts_sec AND e.viewer_key = v.viewer_key
                WHERE v.ts_sec > ? AND v.ts_sec <= ?
                ORDER BY v.ts_sec, v.viewer_key
                LIMIT ?
                """,
                (v_ts, upper_s, self.batch_max_rows),
            ).fetchall()
            if v_rows:
                out_rows: list[dict[str, Any]] = []
                for r in v_rows:
                    d = dict(r)
                    d["member_label"] = d.pop("x_member_label", None)
                    d["distance_m"] = d.pop("x_distance_m", None)
                    d["sound_activity"] = d.pop("x_sound_activity", None)
                    out_rows.append(d)
                tables["viewer_seconds"] = out_rows
                new_cursors["viewer_ts"] = int(v_rows[-1]["ts_sec"])

            s_ts = int(self._get_state(conn, "session_started_ms", "0") or 0)
            s_rows = conn.execute(
                "SELECT * FROM sessions WHERE started_at_ms > ? ORDER BY started_at_ms, session_id LIMIT ?",
                (s_ts, self.batch_max_rows),
            ).fetchall()
            if s_rows:
                tables["sessions"] = [dict(r) for r in s_rows]
                new_cursors["session_started_ms"] = int(s_rows[-1]["started_at_ms"])

            e_ms = int(self._get_state(conn, "segment_end_ms", "0") or 0)
            seg_rows = conn.execute(
                """
                SELECT * FROM playback_segments
                WHERE end_ts_ms IS NOT NULL AND end_ts_ms > ? AND end_ts_ms <= ?
                ORDER BY end_ts_ms, segment_id
                LIMIT ?
                """,
                (e_ms, now_s * 1000, self.batch_max_rows),
            ).fetchall()
            if seg_rows:
                tables["playback_segments"] = [dict(r) for r in seg_rows]
                new_cursors["segment_end_ms"] = int(seg_rows[-1]["end_ts_ms"])

            a_id = int(self._get_state(conn, "audit_id", "0") or 0)
            a_rows = conn.execute(
                "SELECT * FROM model_calls_audit WHERE id > ? ORDER BY id LIMIT ?",
                (a_id, self.batch_max_rows),
            ).fetchall()
            if a_rows:
                tables["model_calls_audit"] = [dict(r) for r in a_rows]
                new_cursors["audit_id"] = int(a_rows[-1]["id"])

            if not tables:
                return None
            batch_id = self._make_batch_id()
            payload: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "batch_id": batch_id,
                "device_id": self.device_id,
                "generated_at_ms": int(now_s * 1000),
                "tables": tables,
            }
            # Persist the outbox batch BEFORE any network attempt. If the process crashes or the
            # response is lost, the next run re-sends the exact same batch_id (server deduplicates).
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO cloud_sync_pending(id,batch_id,payload_json,cursors_json,created_at_ms) VALUES (1,?,?,?,?)",
                    (batch_id, json.dumps(payload, ensure_ascii=False), json.dumps(new_cursors, ensure_ascii=False), int(now_s * 1000)),
                )
            return payload, new_cursors
        finally:
            conn.close()

    @staticmethod
    def _make_batch_id() -> str:
        import secrets

        # UUID-ish safe id (32 hex chars)
        return "b_" + secrets.token_hex(16)

    def push_batch(self, payload: Mapping[str, Any], new_cursors: Mapping[str, Any]) -> dict[str, Any]:
        resp = self._post("/v1/device/batches", payload, gzip_body=True)
        conn = self._conn()
        try:
            with conn:
                for key, value in new_cursors.items():
                    self._set_state(conn, str(key), str(value))
                conn.execute("DELETE FROM cloud_sync_pending WHERE id=1")
        finally:
            conn.close()
        return resp

    # ---------------- heartbeat / cycle ----------------

    def heartbeat(self, extra_stats: Mapping[str, Any] | None = None) -> dict[str, Any]:
        stats: dict[str, Any] = dict(extra_stats or {})
        try:
            stats["pending"] = self.pending_counts()
        except Exception as exc:
            stats["pending_error"] = type(exc).__name__
        resp = self._post(
            "/v1/device/heartbeat",
            {"app_version": self.app_version, "stats": stats, "config_version": self.config_version},
            gzip_body=False,
        )
        cmds = resp.get("commands")
        if isinstance(cmds, list):
            self.commands = [c for c in cmds if isinstance(c, dict)]
        cfg = resp.get("config")
        if isinstance(cfg, dict):
            self._apply_server_config(cfg)
        elif "config_version" in resp:
            try:
                self.config_version = int(resp["config_version"])
            except (TypeError, ValueError):
                pass
        return resp

    def _apply_server_config(self, cfg: Mapping[str, Any]) -> None:
        """Apply server-pushed runtime intervals with strict bounds; never touch base_url or secrets."""
        pairs = [
            ("heartbeat_interval_s", float, 5.0, 3600.0),
            ("sync_interval_s", float, 10.0, 86400.0),
            ("batch_max_rows", int, 10, 2000),
            ("lag_seconds", int, 0, 600),
        ]
        for key, cast, lo, hi in pairs:
            if key not in cfg:
                continue
            try:
                val = cast(cfg[key])
            except (TypeError, ValueError):
                continue
            setattr(self, key, max(lo, min(hi, val)))
        if "config_version" in cfg:
            try:
                self.config_version = int(cfg["config_version"])
            except (TypeError, ValueError):
                pass

    def _interval_with_jitter(self, base_s: float) -> float:
        r = max(0.0, min(0.9, self.jitter_ratio))
        if r == 0:
            return float(base_s)
        return max(0.5, float(base_s) * random.uniform(1.0 - r, 1.0 + r))

    def _backoff_seconds(self, base_s: float, failures: int, retry_after_s: float | None = None) -> float:
        exp = min(max(0, int(failures) - 1), 6)
        delay = min(self.max_backoff_s, max(1.0, float(base_s)) * (2 ** exp))
        delay = self._interval_with_jitter(delay)
        if retry_after_s is not None and retry_after_s > 0:
            delay = max(delay, float(retry_after_s))
        return max(1.0, delay)

    def sync_once(self, *, max_batches: int = 5, now_ms: int | None = None) -> dict[str, Any]:
        """Run one heartbeat + up to max_batches uploads."""
        result: dict[str, Any] = {"ok": True, "heartbeat": None, "batches": []}
        try:
            result["heartbeat"] = self.heartbeat()
            for _ in range(max(0, int(max_batches))):
                collected = self.collect_batch(now_ms=now_ms)
                if collected is None:
                    break
                payload, cursors = collected
                resp = self.push_batch(payload, cursors)
                counts = {k: len(v) for k, v in payload["tables"].items()}
                result["batches"].append({"batch_id": payload["batch_id"], "rows": counts, "response": resp})
            self.last_error = ""
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            result["ok"] = False
            result["error"] = self.last_error
        return result

    def run_forever(self, stop_event: threading.Event) -> None:
        """Board background loop: jittered cadence, exponential backoff, Retry-After, non-starving heartbeat."""
        start_m = time.monotonic()
        next_heartbeat = start_m + random.uniform(0.0, min(1.5, self.heartbeat_interval_s * 0.05)) if self.jitter_ratio > 0 else start_m
        next_sync = start_m + random.uniform(0.05, min(1.5, self.sync_interval_s * 0.05)) if self.jitter_ratio > 0 else start_m
        hb_failures = 0
        sync_failures = 0
        while not stop_event.is_set():
            now_m = time.monotonic()
            if now_m >= next_heartbeat:
                try:
                    self.heartbeat()
                    self.last_error = ""
                    hb_failures = 0
                    next_heartbeat = now_m + self._interval_with_jitter(self.heartbeat_interval_s)
                except Exception as exc:
                    hb_failures += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    ra = exc.retry_after_s if isinstance(exc, CloudSyncError) else None
                    next_heartbeat = now_m + self._backoff_seconds(self.heartbeat_interval_s, hb_failures, ra)
            now_m = time.monotonic()
            if now_m >= next_sync and not stop_event.is_set():
                cycle_deadline = now_m + min(self.sync_time_budget_s, max(1.0, (next_heartbeat - now_m) - 0.2))
                sent = 0
                hit_budget = False
                try:
                    while sent < self.max_batches_per_cycle and time.monotonic() < cycle_deadline and time.monotonic() < next_heartbeat:
                        if stop_event.is_set():
                            break
                        collected = self.collect_batch()
                        if collected is None:
                            break
                        payload, cursors = collected
                        self.push_batch(payload, cursors)
                        sent += 1
                    else:
                        hit_budget = True
                    self.last_error = ""
                    sync_failures = 0
                    base_next = 2.0 if hit_budget else self.sync_interval_s
                    next_sync = time.monotonic() + self._interval_with_jitter(base_next)
                except Exception as exc:
                    sync_failures += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    ra = exc.retry_after_s if isinstance(exc, CloudSyncError) else None
                    # On offline/network failure retry sooner than a long steady-state sync_interval_s (e.g. 600s).
                    base = min(self.sync_interval_s, 30.0)
                    next_sync = time.monotonic() + self._backoff_seconds(base, sync_failures, ra)
            wait_s = min(2.0, max(0.2, min(next_heartbeat, next_sync) - time.monotonic()))
            stop_event.wait(wait_s)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="PineaMeter cloud sync agent (MVP)")
    p.add_argument("--db", required=True, help="local SQLite ratings.db path")
    p.add_argument("--base-url", required=True)
    p.add_argument("--device-id", required=True)
    p.add_argument("--device-secret", required=True)
    p.add_argument("--once", action="store_true", help="heartbeat + upload pending batches once, then exit")
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--lag-seconds", type=int, default=30)
    p.add_argument("--batch-max-rows", type=int, default=500)
    args = p.parse_args(argv)

    agent = CloudSyncAgent(
        args.db,
        args.base_url,
        args.device_id,
        args.device_secret,
        heartbeat_interval_s=min(args.interval, 60.0),
        sync_interval_s=args.interval,
        batch_max_rows=args.batch_max_rows,
        lag_seconds=args.lag_seconds,
    )
    if args.once:
        res = agent.sync_once(max_batches=100)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    stop = threading.Event()
    try:
        agent.run_forever(stop)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
