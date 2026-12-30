#!/usr/bin/env python3
"""PineaMeter Center Server MVP (stdlib only: SQLite + JSON/gzip batch files).

Features (MVP):
- Household/member registry (server is the source of truth)
- One-time pairing codes and device enrollment (per-device random secret)
- Device heartbeat, version/config sync and simple command queue
- Idempotent gzip/JSON batch ingest with immutable batch files + indexed rows
- Minimal admin JSON API + single-page dashboard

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
import base64
import gzip
import hashlib
import hmac
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_MAX_BATCH_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_JSON_BYTES = 2 * 1024 * 1024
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

SCHEMA_SQL = """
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
CREATE INDEX IF NOT EXISTS idx_records_household_table ON records(household_id, table_name);
CREATE INDEX IF NOT EXISTS idx_records_device_ts ON records(device_id, ts_sec);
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
"""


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


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class CenterApp:
    """State + SQLite operations for the center server."""

    def __init__(self, data_dir: str | Path, admin_token: str):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir = self.data_dir / "batches"
        self.batches_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "center.db"
        self.admin_token = str(admin_token)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    # ---------------- Admin: households / pairing codes / commands ----------------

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
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                (hid, name, location, note, json.dumps(clean_members, ensure_ascii=False), ts, ts),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_household(hid)

    def get_household(self, household_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM households WHERE id=?", (household_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ApiError(404, "household not found")
        return self._household_dict(row)

    @staticmethod
    def _household_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["members"] = json.loads(d.pop("members_json") or "[]")
        except Exception:
            d["members"] = []
        return d

    def create_pairing_code(self, body: dict[str, Any]) -> dict[str, Any]:
        household_id = str(body.get("household_id") or "").strip()
        ttl_s = body.get("ttl_s", 86400)
        try:
            ttl_s = max(60, min(7 * 86400, int(ttl_s)))
        except (TypeError, ValueError):
            ttl_s = 86400
        conn = self._connect()
        try:
            hh = conn.execute("SELECT id FROM households WHERE id=?", (household_id,)).fetchone()
            if hh is None:
                raise ApiError(404, "household not found")
            # short, easy-to-type one-time code: 8 chars from unambiguous alphabet
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            code = "".join(secrets.choice(alphabet) for _ in range(8))
            ts = now_ms()
            conn.execute(
                "INSERT INTO pairing_codes(code,household_id,created_at_ms,expires_at_ms,used_at_ms) VALUES (?,?,?,?,NULL)",
                (code, household_id, ts, ts + ttl_s * 1000),
            )
            conn.commit()
        finally:
            conn.close()
        return {"code": code, "household_id": household_id, "expires_at_ms": ts + ttl_s * 1000}

    def create_command(self, body: dict[str, Any]) -> dict[str, Any]:
        device_id = str(body.get("device_id") or "").strip()
        ctype = str(body.get("type") or "").strip()
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        if not device_id or not ctype or len(ctype) > 40:
            raise ApiError(400, "device_id and type are required")
        conn = self._connect()
        try:
            dev = conn.execute("SELECT device_id FROM devices WHERE device_id=?", (device_id,)).fetchone()
            if dev is None:
                raise ApiError(404, "device not found")
            cid = "cmd_" + secrets.token_hex(6)
            ts = now_ms()
            conn.execute(
                "INSERT INTO commands(id,device_id,type,payload_json,status,created_at_ms) VALUES (?,?,?,?,?,?)",
                (cid, device_id, ctype, json.dumps(payload, ensure_ascii=False), "pending", ts),
            )
            conn.commit()
        finally:
            conn.close()
        return {"id": cid, "device_id": device_id, "type": ctype, "payload": payload, "status": "pending", "created_at_ms": ts}

    # ---------------- Device: enroll / auth / config / heartbeat ----------------

    def enroll(self, body: dict[str, Any]) -> dict[str, Any]:
        code = str(body.get("pairing_code") or "").strip().upper()
        device_uid = str(body.get("device_uid") or "").strip()
        app_version = str(body.get("app_version") or "").strip()[:40]
        firmware = str(body.get("firmware") or "").strip()[:80]
        if not code:
            raise ApiError(400, "pairing_code is required")
        if not DEVICE_UID_RE.match(device_uid):
            raise ApiError(400, "device_uid is required (4-80 chars: letters/digits/._:-)")
        conn = self._connect()
        try:
            pc = conn.execute("SELECT * FROM pairing_codes WHERE code=?", (code,)).fetchone()
            ts = now_ms()
            if pc is None:
                raise ApiError(404, "pairing code not found")
            if pc["used_at_ms"] is not None:
                raise ApiError(409, "pairing code already used")
            if int(pc["expires_at_ms"]) < ts:
                raise ApiError(410, "pairing code expired")
            if conn.execute("SELECT 1 FROM devices WHERE device_uid=?", (device_uid,)).fetchone():
                raise ApiError(409, "device_uid already registered")
            device_id = "dev_" + secrets.token_hex(6)
            secret = secrets.token_urlsafe(32)
            secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO devices(device_id,household_id,device_uid,secret_hash,app_version,firmware,created_at_ms,last_seen_ms,last_ip,last_stats_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (device_id, pc["household_id"], device_uid, secret_hash, app_version, firmware, ts, None, "", "{}"),
            )
            conn.execute("UPDATE pairing_codes SET used_at_ms=? WHERE code=?", (ts, code))
            conn.commit()
            household_id = str(pc["household_id"])
        finally:
            conn.close()
        return {
            "ok": True,
            "device_id": device_id,
            "device_secret": secret,
            "household_id": household_id,
            "config": self.build_device_config(household_id),
            "server_time_ms": ts,
        }

    def authenticate_device(self, headers: Any, device_id_header: str | None = None) -> dict[str, Any]:
        device_id = str(device_id_header or headers.get("X-Device-Id") or "").strip()
        auth = str(headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not device_id or not token:
            raise ApiError(401, "device auth required (X-Device-Id + Bearer secret)")
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ApiError(401, "unknown device")
        expected = str(row["secret_hash"])
        got = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(got, expected):
            raise ApiError(401, "invalid device secret")
        return dict(row)

    def build_device_config(self, household_id: str) -> dict[str, Any]:
        hh = self.get_household(household_id)
        return {
            "config_version": 1,
            "heartbeat_interval_s": 60,
            "sync_interval_s": 600,
            "batch_max_rows": 500,
            "lag_seconds": 30,
            "household": {"id": hh["id"], "name": hh["name"], "location": hh.get("location", "")},
            "members": hh.get("members", []),
        }

    def get_config(self, device: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **self.build_device_config(str(device["household_id"])), "server_time_ms": now_ms()}

    def heartbeat(self, device: dict[str, Any], body: dict[str, Any], remote_ip: str = "") -> dict[str, Any]:
        ts = now_ms()
        app_version = str(body.get("app_version") or device.get("app_version") or "")[:40]
        firmware = str(body.get("firmware") or device.get("firmware") or "")[:80]
        stats = body.get("stats") if isinstance(body.get("stats"), dict) else {}
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE devices SET last_seen_ms=?, last_ip=?, app_version=?, firmware=?, last_stats_json=? WHERE device_id=?",
                (ts, remote_ip[:64], app_version, firmware, json.dumps(stats, ensure_ascii=False)[:8000], device["device_id"]),
            )
            cmds = conn.execute(
                "SELECT id,type,payload_json,created_at_ms FROM commands WHERE device_id=? AND status='pending' ORDER BY created_at_ms LIMIT 10",
                (device["device_id"],),
            ).fetchall()
            for c in cmds:
                conn.execute("UPDATE commands SET status='delivered', delivered_at_ms=? WHERE id=?", (ts, c["id"]))
            conn.commit()
        finally:
            conn.close()
        out_cmds = []
        for c in cmds:
            try:
                payload = json.loads(c["payload_json"] or "{}")
            except Exception:
                payload = {}
            out_cmds.append({"id": c["id"], "type": c["type"], "payload": payload, "created_at_ms": c["created_at_ms"]})
        return {"ok": True, "server_time_ms": ts, "config_version": 1, "commands": out_cmds}

    def ack_command(self, device: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("command_id") or body.get("id") or "").strip()
        if not cid:
            raise ApiError(400, "command_id is required")
        conn = self._connect()
        try:
            cur = conn.execute(
                "UPDATE commands SET status='acked', acked_at_ms=? WHERE id=? AND device_id=?",
                (now_ms(), cid, device["device_id"]),
            )
            conn.commit()
        finally:
            conn.close()
        if cur.rowcount == 0:
            raise ApiError(404, "command not found for device")
        return {"ok": True, "command_id": cid, "status": "acked"}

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
            if table == "playback_segments":
                v = row.get("start_ts_ms")
                return int(v) // 1000 if v is not None else None
            if table == "ad_reports":
                v = row.get("start_ts_ms")
                return int(v) // 1000 if v is not None else None
        except (TypeError, ValueError):
            return None
        return None

    def store_batch(self, device: dict[str, Any], raw_body: bytes, content_encoding: str) -> dict[str, Any]:
        if not raw_body:
            raise ApiError(400, "empty batch body")
        if len(raw_body) > DEFAULT_MAX_BATCH_BYTES:
            raise ApiError(413, "batch too large")
        enc = (content_encoding or "").lower().strip()
        if "gzip" in enc:
            try:
                plain = gzip.decompress(raw_body)
            except Exception:
                raise ApiError(400, "invalid gzip body")
        else:
            plain = raw_body
        try:
            payload = json.loads(plain.decode("utf-8"))
        except Exception:
            raise ApiError(400, "batch body must be JSON (optionally gzip compressed)")
        if not isinstance(payload, dict):
            raise ApiError(400, "batch JSON root must be an object")
        batch_id = str(payload.get("batch_id") or "").strip()
        if not BATCH_ID_RE.match(batch_id):
            raise ApiError(400, "invalid or missing batch_id")
        payload_device = str(payload.get("device_id") or "").strip()
        if payload_device and payload_device != device["device_id"]:
            raise ApiError(400, "payload device_id does not match authenticated device")
        tables = payload.get("tables") if isinstance(payload.get("tables"), dict) else {}
        device_id = str(device["device_id"])
        household_id = str(device["household_id"])
        ts = now_ms()
        sha = hashlib.sha256(raw_body).hexdigest()

        conn = self._connect()
        try:
            dup = conn.execute("SELECT * FROM batches WHERE device_id=? AND batch_id=?", (device_id, batch_id)).fetchone()
            if dup is not None:
                try:
                    counts = json.loads(dup["rows_json"] or "{}")
                except Exception:
                    counts = {}
                return {"ok": True, "batch_id": batch_id, "duplicate": True, "accepted_rows": counts, "server_time_ms": ts}

            counts: dict[str, int] = {}
            to_insert: list[tuple[Any, ...]] = []
            for table_name, rows in tables.items():
                if table_name not in ALLOWED_TABLES:
                    raise ApiError(400, f"unsupported table: {table_name}")
                if rows is None:
                    rows = []
                if not isinstance(rows, list):
                    raise ApiError(400, f"table {table_name} must be a list")
                accepted = 0
                for row in rows[:5000]:
                    if not isinstance(row, dict):
                        continue
                    row_key = self._row_key(table_name, row)
                    if not row_key:
                        continue
                    to_insert.append((
                        device_id,
                        table_name,
                        row_key,
                        household_id,
                        self._row_ts_sec(table_name, row),
                        json.dumps(row, ensure_ascii=False),
                        batch_id,
                        ts,
                    ))
                    accepted += 1
                counts[table_name] = accepted

            batch_dir = self.batches_dir / device_id
            batch_dir.mkdir(parents=True, exist_ok=True)
            batch_file = batch_dir / f"{batch_id}.json.gz"
            if not batch_file.exists():
                tmp = batch_file.with_suffix(".tmp")
                tmp.write_bytes(raw_body if "gzip" in enc else gzip.compress(plain))
                os.replace(tmp, batch_file)

            conn.execute(
                "INSERT INTO batches(device_id,batch_id,household_id,sha256,compressed_bytes,rows_json,received_at_ms) VALUES (?,?,?,?,?,?,?)",
                (device_id, batch_id, household_id, sha, len(raw_body), json.dumps(counts, ensure_ascii=False), ts),
            )
            conn.executemany(
                "INSERT OR REPLACE INTO records(device_id,table_name,row_key,household_id,ts_sec,payload_json,batch_id,received_at_ms) VALUES (?,?,?,?,?,?,?,?)",
                to_insert,
            )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "batch_id": batch_id, "duplicate": False, "accepted_rows": counts, "server_time_ms": ts}

    # ---------------- Admin overview ----------------

    def overview(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            households = [self._household_dict(r) for r in conn.execute("SELECT * FROM households ORDER BY created_at_ms").fetchall()]
            devices = []
            for r in conn.execute("SELECT * FROM devices ORDER BY created_at_ms").fetchall():
                d = dict(r)
                d.pop("secret_hash", None)
                try:
                    d["last_stats"] = json.loads(d.pop("last_stats_json") or "{}")
                except Exception:
                    d["last_stats"] = {}
                d["batch_count"] = conn.execute("SELECT COUNT(*) FROM batches WHERE device_id=?", (d["device_id"],)).fetchone()[0]
                d["row_count"] = conn.execute("SELECT COUNT(*) FROM records WHERE device_id=?", (d["device_id"],)).fetchone()[0]
                devices.append(d)
            batches = [dict(r) for r in conn.execute(
                "SELECT * FROM batches ORDER BY received_at_ms DESC LIMIT 50"
            ).fetchall()]
            for b in batches:
                try:
                    b["rows"] = json.loads(b.pop("rows_json") or "{}")
                except Exception:
                    b["rows"] = {}
            row_counts = {
                r["table_name"]: r["cnt"]
                for r in conn.execute("SELECT table_name, COUNT(*) AS cnt FROM records GROUP BY table_name").fetchall()
            }
        finally:
            conn.close()
        return {
            "ok": True,
            "server_time_ms": now_ms(),
            "households": households,
            "devices": devices,
            "batches": batches,
            "row_counts": row_counts,
        }


DASHBOARD_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>PineaMeter Center · MVP</title>
<style>
body{margin:0;background:#0f141a;color:#e8edf2;font-family:-apple-system,"PingFang SC",sans-serif;font-size:14px}
.wrap{max-width:1180px;margin:0 auto;padding:28px 22px}
h1{font-size:22px;margin:0 0 16px}h2{font-size:16px;margin:24px 0 10px;color:#93c5fd}
.bar{display:flex;gap:10px;margin-bottom:18px}
input{background:#171e26;border:1px solid #2a3541;border-radius:6px;color:#e8edf2;padding:8px 10px;width:320px}
button{background:#24a87a;border:0;border-radius:6px;color:#fff;padding:8px 16px;font-weight:700;cursor:pointer}
table{width:100%;border-collapse:collapse;background:#151b22;border-radius:8px;overflow:hidden}
th,td{padding:9px 10px;border-bottom:1px solid #232d38;text-align:left;font-size:13px}
th{background:#1b242e;color:#94a3b2;font-weight:600}
.muted{color:#8b98a5}.pill{display:inline-block;background:#1d4ed8;color:#fff;padding:2px 8px;border-radius:99px;font-size:12px}
pre{background:#101820;border:1px solid #232d38;border-radius:8px;padding:12px;overflow:auto;font-size:12px;max-height:260px}
</style></head><body><div class="wrap">
<h1>PineaMeter Center <span class="pill">MVP</span></h1>
<div class="bar"><input id="tok" type="password" placeholder="Admin Token（server/data/admin_token）"><button onclick="load()">刷新</button><span id="msg" class="muted"></span></div>
<div id="out"><div class="muted">输入 admin token 后点击刷新</div></div>
</div><script>
let timer=null;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmt(ms){if(!ms)return '-';return new Date(ms).toLocaleString()}
async function load(){
  const tok=document.getElementById('tok').value.trim();
  if(!tok)return;
  try{
    const r=await fetch('/api/admin/overview',{headers:{'X-Admin-Token':tok}});
    if(!r.ok)throw new Error('HTTP '+r.status);
    const d=await r.json();
    document.getElementById('msg').textContent='已更新 '+new Date().toLocaleTimeString();
    let h='<h2>设备（'+d.devices.length+'）</h2><table><tr><th>device_id</th><th>家庭</th><th>版本</th><th>最后心跳</th><th>批次数</th><th>记录数</th><th>状态</th></tr>';
    for(const dv of d.devices){
      const hh=d.households.find(x=>x.id===dv.household_id)||{};
      const lag=dv.last_seen_ms?(Date.now()-dv.last_seen_ms):99999999;
      const st='<span style="color:'+(lag<180000?'#34d399':'#fbbf24')+'">'+(lag<180000?'在线':'离线')+'</span>';
      h+='<tr><td>'+esc(dv.device_id)+'</td><td>'+esc(hh.name||dv.household_id)+'</td><td>'+esc(dv.app_version||'-')+'</td><td>'+fmt(dv.last_seen_ms)+'</td><td>'+dv.batch_count+'</td><td>'+dv.row_count+'</td><td>'+st+'</td></tr>';
    }
    h+='</table><h2>家庭（'+d.households.length+'）</h2><table><tr><th>id</th><th>名称</th><th>位置</th><th>成员</th></tr>';
    for(const hh of d.households)h+='<tr><td>'+esc(hh.id)+'</td><td>'+esc(hh.name)+'</td><td>'+esc(hh.location||'-')+'</td><td>'+esc((hh.members||[]).map(m=>m.member_id+' '+m.label).join('；')||'-')+'</td></tr>';
    h+='</table><h2>最近批次</h2><table><tr><th>设备</th><th>batch_id</th><th>收到时间</th><th>行数</th></tr>';
    for(const b of d.batches.slice(0,20))h+='<tr><td>'+esc(b.device_id)+'</td><td>'+esc(b.batch_id)+'</td><td>'+fmt(b.received_at_ms)+'</td><td>'+esc(JSON.stringify(b.rows))+'</td></tr>';
    h+='</table><h2>行统计</h2><pre>'+esc(JSON.stringify(d.row_counts,null,2))+'</pre>';
    document.getElementById('out').innerHTML=h;
  }catch(e){document.getElementById('msg').textContent='加载失败: '+e.message;}
}
document.getElementById('tok').value=localStorage.getItem('pm_admin_token')||'';
document.getElementById('tok').addEventListener('change',e=>localStorage.setItem('pm_admin_token',e.target.value));
setInterval(()=>{if(document.getElementById('tok').value.trim())load();},5000);
if(document.getElementById('tok').value.trim())load();
</script></body></html>"""


class CenterHandler(BaseHTTPRequestHandler):
    server_version = "PineaMeterCenter/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    @property
    def app(self) -> CenterApp:
        return self.server.app  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj: Any, status: int = 200) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_body(self, max_bytes: int = DEFAULT_MAX_JSON_BYTES) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError(400, "invalid Content-Length")
        if length < 0 or length > max_bytes:
            raise ApiError(413, "request body too large")
        return self.rfile.read(length) if length else b""

    def _read_json(self, max_bytes: int = DEFAULT_MAX_JSON_BYTES) -> dict[str, Any]:
        raw = self._read_body(max_bytes)
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "invalid JSON body")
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

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path
        try:
            if method == "GET":
                if path == "/":
                    return self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/health":
                    return self._json({"ok": True, "service": "pineameter-center", "server_time_ms": now_ms()})
                if path == "/api/admin/overview":
                    self._require_admin()
                    return self._json(self.app.overview())
                if path == "/api/admin/households":
                    self._require_admin()
                    return self._json({"ok": True, "households": self.app.overview()["households"]})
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
                if path == "/api/admin/commands":
                    self._require_admin()
                    return self._json({"ok": True, "command": self.app.create_command(self._read_json())}, 201)
                if path == "/v1/device/enroll":
                    return self._json(self.app.enroll(self._read_json()), 201)
                if path == "/v1/device/heartbeat":
                    dev = self._require_device()
                    return self._json(self.app.heartbeat(dev, self._read_json(), remote_ip=self.client_address[0] if self.client_address else ""))
                if path == "/v1/device/batches":
                    dev = self._require_device()
                    raw = self._read_body(DEFAULT_MAX_BATCH_BYTES)
                    return self._json(self.app.store_batch(dev, raw, str(self.headers.get("Content-Encoding") or "")))
                if path == "/v1/device/commands/ack":
                    dev = self._require_device()
                    return self._json(self.app.ack_command(dev, self._read_json()))
                return self._json({"ok": False, "error": "not found"}, 404)

            return self._json({"ok": False, "error": "method not allowed"}, 405)
        except ApiError as exc:
            return self._json({"ok": False, "error": exc.message}, exc.status)
        except Exception as exc:  # keep server alive, don't leak stack traces to clients
            return self._json({"ok": False, "error": f"internal error: {type(exc).__name__}"}, 500)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


class CenterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], app: CenterApp):
        self.app = app
        super().__init__(server_address, CenterHandler)


def create_server(host: str = "127.0.0.1", port: int = 8787, data_dir: str | Path = "server/data", admin_token: str | None = None) -> CenterHTTPServer:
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
    app = CenterApp(data_path, admin_token)
    srv = CenterHTTPServer((host, port), app)
    return srv


def serve(host: str = "127.0.0.1", port: int = 8787, data_dir: str = "server/data", admin_token: str | None = None) -> int:
    try:
        httpd = create_server(host, port, data_dir, admin_token)
    except Exception as exc:
        print(f"启动失败: {exc}", file=sys.stderr)
        return 2
    actual_port = httpd.server_address[1]
    print(f"PineaMeter Center MVP listening: http://{host}:{actual_port}", flush=True)
    print(f"data_dir: {Path(data_dir).resolve()}", flush=True)
    print(f"admin_token file: {Path(data_dir).resolve() / 'admin_token'}", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="PineaMeter Center Server MVP")
    p.add_argument("action", choices=["serve"], nargs="?", default="serve")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--data-dir", default="server/data")
    p.add_argument("--admin-token", default=None)
    args = p.parse_args(argv)
    return serve(args.host, args.port, args.data_dir, args.admin_token)


if __name__ == "__main__":
    raise SystemExit(main())
