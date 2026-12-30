from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

import pytest

from board.src.cloud_sync import CloudSyncAgent, CloudSyncError
from scripts.load_test_sync import run_load_test
from server.center_server import CenterApp, create_server, now_ms


ADMIN_TOKEN = "scale-test-admin-token-0123456789"
BASE_S = 1_800_000_000


def _req(method: str, url: str, body=None, headers=None, raw: bytes | None = None, timeout: float = 10.0):
    hdrs = dict(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as r:
            raw_resp = r.read()
            return r.status, (json.loads(raw_resp.decode("utf-8")) if raw_resp else {}), dict(r.headers)
    except urlerror.HTTPError as e:
        raw_resp = e.read()
        try:
            obj = json.loads(raw_resp.decode("utf-8"))
        except Exception:
            obj = {}
        return e.code, obj, dict(e.headers or {})


class ServerHandle:
    def __init__(self, tmp_path: Path, subdir: str = "center", **kwargs):
        self.data_dir = tmp_path / subdir
        self.srv = create_server("127.0.0.1", 0, self.data_dir, admin_token=ADMIN_TOKEN, **kwargs)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.app = self.srv.app
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def ah(self):
        return {"X-Admin-Token": ADMIN_TOKEN}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def scale_center(tmp_path):
    h = ServerHandle(tmp_path)
    try:
        yield h
    finally:
        h.close()


def _make_hh(c: ServerHandle, name="家庭A") -> str:
    st, b, _ = _req("POST", c.base + "/api/admin/households", {"name": name}, c.ah())
    assert st == 201
    return b["household"]["id"]


def _enroll_one(c: ServerHandle, hid: str, uid: str) -> dict:
    st, pc, _ = _req("POST", c.base + "/api/admin/pairing-codes", {"household_id": hid}, c.ah())
    assert st == 201
    st, enr, _ = _req("POST", c.base + "/v1/device/enroll", {"pairing_code": pc["code"], "device_uid": uid})
    assert st == 201, (st, enr)
    return enr


def _dh(enr: dict, gzip_body: bool = False) -> dict[str, str]:
    h = {"X-Device-Id": enr["device_id"], "Authorization": "Bearer " + enr["device_secret"]}
    if gzip_body:
        h["Content-Type"] = "application/json"
        h["Content-Encoding"] = "gzip"
    return h


def _payload_rows(batch_id: str, device_id: str, rows: int, start_s: int = BASE_S) -> dict:
    return {
        "schema_version": 1,
        "batch_id": batch_id,
        "device_id": device_id,
        "tables": {
            "viewer_seconds": [
                {"session_id": "s1", "ts_sec": start_s + i, "viewer_key": "V1", "present": 1, "posture": "sitting"}
                for i in range(rows)
            ]
        },
    }


def _post_batch(c: ServerHandle, enr: dict, payload: dict) -> tuple[int, dict, dict]:
    raw = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return _req("POST", c.base + "/v1/device/batches", headers=_dh(enr, True), raw=raw)


def test_counters_exact_with_overlapping_rows_duplicates_and_restart(tmp_path):
    h = ServerHandle(tmp_path, "c1")
    enr = _enroll_one(h, _make_hh(h), "dev-counter-01")
    b1 = _payload_rows("b_counter_0001", enr["device_id"], 3, BASE_S)
    b2 = _payload_rows("b_counter_0002", enr["device_id"], 4, BASE_S + 2)  # overlaps 2 ts_sec with b1, adds 2 new
    st1, r1, _ = _post_batch(h, enr, b1)
    st2, r2, _ = _post_batch(h, enr, b2)
    assert st1 == 200 and st2 == 200 and r1["duplicate"] is False and r2["duplicate"] is False

    _, ov, _ = _req("GET", h.base + "/api/admin/overview", headers=h.ah())
    # b1 has ts 0,1,2; b2 has ts 2,3,4,5 -> unique ts {0,1,2,3,4,5} = 6 unique records, NOT 3+5=8
    assert ov["row_counts"]["viewer_seconds"] == 6
    assert ov["devices"][0]["batch_count"] == 2
    assert ov["devices"][0]["row_count"] == 6

    _, rdup, _ = _post_batch(h, enr, b1)
    assert rdup["duplicate"] is True and rdup["accepted_rows"]["viewer_seconds"] == 3
    _, ov2, _ = _req("GET", h.base + "/api/admin/overview", headers=h.ah())
    assert ov2["row_counts"]["viewer_seconds"] == 6 and ov2["devices"][0]["batch_count"] == 2

    # Restart on same data dir: counters persisted, match ground-truth COUNT(*)
    h.close()
    h2 = ServerHandle(tmp_path, "c1")
    try:
        conn = sqlite3.connect(str(h2.data_dir / "center.db"))
        real_b = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        real_r = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        conn.close()
        _, ov3, _ = _req("GET", h2.base + "/api/admin/overview", headers=h2.ah())
        assert ov3["devices"][0]["batch_count"] == real_b == 2
        assert ov3["row_counts"]["viewer_seconds"] == real_r == 6
        assert ov3["summary"]["batches_total"] == real_b
    finally:
        h2.close()


def test_pairing_code_concurrent_enroll_exactly_one_winner(scale_center):
    h = scale_center
    hid = _make_hh(h)
    _, pc, _ = _req("POST", h.base + "/api/admin/pairing-codes", {"household_id": hid}, h.ah())
    code = pc["code"]

    def _one(i: int) -> int:
        st, _b, _ = _req("POST", h.base + "/v1/device/enroll", {"pairing_code": code, "device_uid": f"race-dev-{i:03d}"})
        return st

    with ThreadPoolExecutor(max_workers=24) as ex:
        statuses = list(ex.map(_one, range(24)))
    assert statuses.count(201) == 1, statuses
    assert statuses.count(409) == 23, statuses

    conn = sqlite3.connect(str(h.data_dir / "center.db"))
    assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 1
    conn.close()


def test_concurrent_same_batch_id_30_ways_all_200_exactly_once(scale_center):
    h = scale_center
    enr = _enroll_one(h, _make_hh(h), "dev-race-batch")
    payload = _payload_rows("b_race_concurrent_01", enr["device_id"], 50)
    raw = gzip.compress(json.dumps(payload).encode("utf-8"))

    def _send(_i: int):
        st, b, _ = _req("POST", h.base + "/v1/device/batches", headers=_dh(enr, True), raw=raw)
        return st, b

    with ThreadPoolExecutor(max_workers=30) as ex:
        results = list(ex.map(_send, range(30)))
    codes = [r[0] for r in results]
    bodies = [r[1] for r in results]
    assert all(c == 200 for c in codes), codes
    assert all(b.get("ok") for b in bodies)
    assert sum(1 for b in bodies if b.get("duplicate") is False) == 1
    assert sum(1 for b in bodies if b.get("duplicate") is True) == 29

    _, ov, _ = _req("GET", h.base + "/api/admin/overview", headers=h.ah())
    assert ov["row_counts"]["viewer_seconds"] == 50
    assert ov["devices"][0]["batch_count"] == 1
    tmp_leftovers = list((h.data_dir / "batches" / enr["device_id"]).glob("*.tmp")) + list(
        (h.data_dir / "batches" / enr["device_id"]).glob(".*.tmp")
    )
    assert tmp_leftovers == []


def test_gzip_bomb_cap_and_no_silent_row_truncation(tmp_path):
    h = ServerHandle(tmp_path, "tight", max_uncompressed_bytes=64 * 1024, max_rows_per_table=50, max_total_rows=60)
    try:
        enr = _enroll_one(h, _make_hh(h), "dev-bomb")
        bomb_payload = {"batch_id": "b_bomb_0000001", "tables": {"viewer_seconds": [{"pad": "A" * 200_000}]}}
        st, b, _ = _post_batch(h, enr, bomb_payload)
        assert st == 413 and b["ok"] is False

        too_many = _payload_rows("b_toomany_00001", enr["device_id"], 60, BASE_S)  # > max_rows_per_table=50
        st2, b2, _ = _post_batch(h, enr, too_many)
        assert st2 == 413 and b2["ok"] is False

        # Nothing partially committed on rejected batches
        conn = sqlite3.connect(str(h.data_dir / "center.db"))
        assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
        conn.close()

        ok_p = _payload_rows("b_normal_ok_0001", enr["device_id"], 40, BASE_S + 1000)
        st3, r3, _ = _post_batch(h, enr, ok_p)
        assert st3 == 200 and r3["accepted_rows"]["viewer_seconds"] == 40
    finally:
        h.close()


def test_bounded_worker_pool_backpressure_503_and_recovery(tmp_path):
    h = ServerHandle(tmp_path, "pool", max_workers=4, max_queue=2)
    try:
        # Occupy all max_workers + max_queue permits (4 + 2 = 6)
        acquired = 0
        for _ in range(6):
            assert h.srv._pool_sem.acquire(blocking=False) is True
            acquired += 1
        try:
            st, body, hdrs = _req("GET", h.base + "/api/health")
            assert st == 503 and body["ok"] is False
            assert int(hdrs.get("Retry-After") or hdrs.get("retry-after") or 0) >= 1
        finally:
            for _ in range(acquired):
                h.srv._pool_sem.release()

        st2, body2, _ = _req("GET", h.base + "/api/health")
        assert st2 == 200 and body2["ok"] is True

        req = urlrequest.Request(h.base + "/metrics", headers=h.ah())
        with urlrequest.urlopen(req, timeout=5) as r:
            txt = r.read().decode("utf-8")
        assert "pineameter_center_busy_rejected_total 1" in txt
    finally:
        h.close()


def test_enroll_rate_limit_429_and_retry_after(tmp_path):
    h = ServerHandle(tmp_path, "rl", enroll_rate_limit=(3, 60.0))
    try:
        codes = []
        for i in range(6):
            st, _b, hdrs = _req("POST", h.base + "/v1/device/enroll", {"pairing_code": f"BADCODE{i}", "device_uid": f"rl-{i:03d}"})
            codes.append((st, hdrs))
        assert all(s != 429 for s, _ in codes[:3])
        assert codes[3][0] == 429 and codes[4][0] == 429 and codes[5][0] == 429
        assert int(codes[3][1].get("Retry-After") or codes[3][1].get("retry-after")) >= 1
    finally:
        h.close()


def test_suspend_activate_and_rotate_secret(scale_center):
    h = scale_center
    enr = _enroll_one(h, _make_hh(h), "dev-suspend-1")
    did = enr["device_id"]

    st, r, _ = _req("POST", h.base + "/api/admin/devices/manage", {"device_id": did, "action": "suspend"}, h.ah())
    assert st == 200 and r["status"] == "suspended"
    assert _req("POST", h.base + "/v1/device/heartbeat", {}, _dh(enr))[0] == 403
    assert _req("GET", h.base + "/v1/device/config", headers=_dh(enr))[0] == 403

    _, summ, _ = _req("GET", h.base + "/api/admin/summary", headers=h.ah())
    assert summ["summary"]["devices_suspended"] == 1

    _req("POST", h.base + "/api/admin/devices/manage", {"device_id": did, "action": "activate"}, h.ah())
    assert _req("GET", h.base + "/v1/device/config", headers=_dh(enr))[0] == 200

    old_sec = enr["device_secret"]
    _, rr, _ = _req("POST", h.base + "/api/admin/devices/manage", {"device_id": did, "action": "rotate_secret"}, h.ah())
    new_sec = rr["device_secret"]
    assert new_sec and new_sec != old_sec
    enr_old = dict(enr, device_secret=old_sec)
    enr_new = dict(enr, device_secret=new_sec)
    assert _req("GET", h.base + "/v1/device/config", headers=_dh(enr_old))[0] == 401
    assert _req("GET", h.base + "/v1/device/config", headers=_dh(enr_new))[0] == 200
    conn = sqlite3.connect(str(h.data_dir / "center.db"))
    hsh = conn.execute("SELECT secret_hash FROM devices WHERE device_id=?", (did,)).fetchone()[0]
    conn.close()
    assert len(hsh) == 64 and new_sec not in hsh


def test_config_rollout_delta_and_client_hot_apply_clamps(scale_center, tmp_path):
    h = scale_center
    hid = _make_hh(h)
    enr = _enroll_one(h, hid, "dev-cfg-hot")
    did = enr["device_id"]

    _, c1, _ = _req("POST", h.base + "/api/admin/config", {
        "scope": "household", "household_id": hid,
        "config": {"heartbeat_interval_s": 25, "sync_interval_s": 45, "batch_max_rows": 300, "lag_seconds": 12},
    }, h.ah())
    assert c1["ok"]
    ver = c1["config_version"]

    _, hb, _ = _req("POST", h.base + "/v1/device/heartbeat", {"config_version": 0}, _dh(enr))
    assert hb["config_version"] == ver and "config" in hb
    assert hb["config"]["batch_max_rows"] == 300 and hb["config"]["sync_interval_s"] == 45

    # Delta heartbeat with matching config_version does not resend full config
    _, hb_same, _ = _req("POST", h.base + "/v1/device/heartbeat", {"config_version": ver}, _dh(enr))
    assert hb_same["config_version"] == ver and "config" not in hb_same

    # Unknown config keys rejected
    st_bad, _, _ = _req("POST", h.base + "/api/admin/config", {"scope": "global", "config": {"evil": 1}}, h.ah())
    assert st_bad == 400

    # Board agent applies safe fields with clamping and ignores secrets/base_url
    agent = CloudSyncAgent(tmp_path / "empty_local.db", h.base, did, enr["device_secret"], jitter_ratio=0.0)
    agent._apply_server_config({
        "batch_max_rows": 999999, "heartbeat_interval_s": -10, "sync_interval_s": 50,
        "base_url": "http://evil.invalid", "device_secret": "stolen", "config_version": ver,
    })
    assert agent.batch_max_rows == 2000 and agent.heartbeat_interval_s == 5.0 and agent.sync_interval_s == 50
    assert agent.base_url == h.base and agent.device_secret == enr["device_secret"] and agent.config_version == ver

    # Full HTTP heartbeat picks up config for agent
    agent2 = CloudSyncAgent(tmp_path / "empty_local2.db", h.base, did, enr["device_secret"], jitter_ratio=0.0)
    hb_r = agent2.heartbeat()
    assert agent2.config_version == hb_r["config_version"] and agent2.batch_max_rows == 300


def test_command_lease_redelivery_broadcast_and_ack_result(tmp_path):
    h = ServerHandle(tmp_path, "cmd", command_lease_s=120.0)
    try:
        hid = _make_hh(h)
        e1 = _enroll_one(h, hid, "dev-cmd-a")
        e2 = _enroll_one(h, hid, "dev-cmd-b")

        st, bc, _ = _req("POST", h.base + "/api/admin/commands", {
            "household_id": hid, "type": "set_profile", "payload": {"profile": "eco"},
        }, h.ah())
        assert st == 201 and bc["broadcast"] is True and bc["count"] == 2

        _, hb1, _ = _req("POST", h.base + "/v1/device/heartbeat", {}, _dh(e1))
        assert len(hb1["commands"]) == 1
        cid = hb1["commands"][0]["id"]
        _, hb2, _ = _req("POST", h.base + "/v1/device/heartbeat", {}, _dh(e1))
        assert hb2["commands"] == []  # leased, not re-sent immediately

        # Expire lease by advancing ts_now_ms inside app call -> unacked command redelivered
        dev_row = h.app.authenticate_device({"X-Device-Id": e1["device_id"], "Authorization": "Bearer " + e1["device_secret"]})
        hb_expire = h.app.heartbeat(dev_row, {}, ts_now_ms=now_ms() + 121_000)
        assert len(hb_expire["commands"]) == 1 and hb_expire["commands"][0]["id"] == cid

        # Ack with result; subsequent heartbeats even past lease do not redeliver; ack idempotent
        st_a, a1, _ = _req("POST", h.base + "/v1/device/commands/ack", {"command_id": cid, "result": {"ok": True}}, _dh(e1))
        assert st_a == 200 and a1["status"] == "acked"
        assert _req("POST", h.base + "/v1/device/commands/ack", {"command_id": cid}, _dh(e1))[0] == 200
        dev_row2 = h.app.authenticate_device({"X-Device-Id": e1["device_id"], "Authorization": "Bearer " + e1["device_secret"]})
        hb_after = h.app.heartbeat(dev_row2, {}, ts_now_ms=now_ms() + 999_999)
        assert all(c["id"] != cid for c in hb_after["commands"])

        _, lst, _ = _req("GET", h.base + f"/api/admin/commands?device_id={did_q(e1)}&status=acked", headers=h.ah())
        assert len(lst["commands"]) == 1 and lst["commands"][0]["result"] == {"ok": True}

        # Second device still has its own broadcast command pending
        _, hb_e2, _ = _req("POST", h.base + "/v1/device/heartbeat", {}, _dh(e2))
        assert len(hb_e2["commands"]) == 1
    finally:
        h.close()


def did_q(enr: dict) -> str:
    return enr["device_id"]


def test_bulk_pairing_pagination_filter_and_metrics(tmp_path):
    h = ServerHandle(tmp_path)
    try:
        hid = _make_hh(h, "百户家庭")
        st, bc, _ = _req("POST", h.base + "/api/admin/pairing-codes/batch", {"household_id": hid, "count": 130}, h.ah())
        assert st == 201 and bc["count"] == 130 and len(bc["codes"]) == 130
        for i, code in enumerate(bc["codes"]):
            st_e, e, _ = _req("POST", h.base + "/v1/device/enroll", {"pairing_code": code, "device_uid": f"bulk-dev-{i:04d}"})
            assert st_e == 201
            if i < 5:
                _req("POST", h.base + "/v1/device/heartbeat", {}, _dh(e))

        _, p1, _ = _req("GET", h.base + "/api/admin/devices?page=1&page_size=25", headers=h.ah())
        assert p1["total"] == 130 and len(p1["items"]) == 25
        assert all("secret_hash" not in d for d in p1["items"])

        _, p6, _ = _req("GET", h.base + "/api/admin/devices?page=6&page_size=25", headers=h.ah())
        assert len(p6["items"]) == 5

        _, pq, _ = _req("GET", h.base + "/api/admin/devices?q=bulk-dev-0123", headers=h.ah())
        assert pq["total"] == 1

        _, pon, _ = _req("GET", h.base + "/api/admin/devices?status=online&page_size=100", headers=h.ah())
        assert pon["total"] == 5

        # overview lightweight filter used by verify_cloud_sync.py
        _, ovf, _ = _req("GET", h.base + "/api/admin/overview?device_uid=bulk-dev-0003", headers=h.ah())
        assert len(ovf["devices"]) == 1 and ovf["devices"][0]["device_uid"] == "bulk-dev-0003"
        assert ovf["summary"]["devices_total"] == 130

        # /metrics requires admin token and serves Prometheus text
        assert _req("GET", h.base + "/metrics")[0] == 401
        req = urlrequest.Request(h.base + "/metrics", headers=h.ah())
        with urlrequest.urlopen(req, timeout=5) as r:
            assert "text/plain" in r.headers.get("Content-Type", "")
            body = r.read().decode("utf-8")
        assert "pineameter_center_devices" in body and "pineameter_center_batches_received_total" in body
    finally:
        h.close()


def test_old_mvp_schema_migration_and_counter_backfill(tmp_path):
    ddir = tmp_path / "old_center"
    ddir.mkdir(parents=True)
    dbp = ddir / "center.db"
    conn = sqlite3.connect(str(dbp))
    # Minimal legacy tables without new columns and without counter tables
    conn.executescript("""
    CREATE TABLE households (id TEXT PRIMARY KEY, name TEXT NOT NULL, location TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', members_json TEXT NOT NULL DEFAULT '[]', created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL);
    CREATE TABLE pairing_codes (code TEXT PRIMARY KEY, household_id TEXT NOT NULL, created_at_ms INTEGER NOT NULL, expires_at_ms INTEGER NOT NULL, used_at_ms INTEGER);
    CREATE TABLE devices (device_id TEXT PRIMARY KEY, household_id TEXT NOT NULL, device_uid TEXT NOT NULL UNIQUE, secret_hash TEXT NOT NULL, app_version TEXT NOT NULL DEFAULT '', firmware TEXT NOT NULL DEFAULT '', created_at_ms INTEGER NOT NULL, last_seen_ms INTEGER, last_ip TEXT NOT NULL DEFAULT '', last_stats_json TEXT NOT NULL DEFAULT '{}');
    CREATE TABLE batches (device_id TEXT NOT NULL, batch_id TEXT NOT NULL, household_id TEXT NOT NULL, sha256 TEXT NOT NULL, compressed_bytes INTEGER NOT NULL, rows_json TEXT NOT NULL DEFAULT '{}', received_at_ms INTEGER NOT NULL, PRIMARY KEY (device_id, batch_id));
    CREATE TABLE records (device_id TEXT NOT NULL, table_name TEXT NOT NULL, row_key TEXT NOT NULL, household_id TEXT NOT NULL, ts_sec INTEGER, payload_json TEXT NOT NULL, batch_id TEXT NOT NULL, received_at_ms INTEGER NOT NULL, PRIMARY KEY (device_id, table_name, row_key));
    CREATE TABLE commands (id TEXT PRIMARY KEY, device_id TEXT NOT NULL, type TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending', created_at_ms INTEGER NOT NULL, delivered_at_ms INTEGER, acked_at_ms INTEGER);
    """)
    conn.execute("INSERT INTO households(id,name,created_at_ms,updated_at_ms) VALUES('hh_old','老家庭',1,1)")
    conn.execute("INSERT INTO devices(device_id,household_id,device_uid,secret_hash,created_at_ms) VALUES('dev_old','hh_old','old-uid-1','abc',1)")
    for b in ("b_old_1", "b_old_2"):
        conn.execute("INSERT INTO batches(device_id,batch_id,household_id,sha256,compressed_bytes,rows_json,received_at_ms) VALUES('dev_old',?,'hh_old','s',10,'{}',1)", (b,))
    for r in range(3):
        conn.execute("INSERT INTO records(device_id,table_name,row_key,household_id,ts_sec,payload_json,batch_id,received_at_ms) VALUES('dev_old','viewer_seconds',?,'hh_old',?, '{}','b_old_1',1)", (f"k{r}", BASE_S + r))
    conn.commit()
    conn.close()

    app = CenterApp(ddir, ADMIN_TOKEN)
    try:
        ov = app.overview()
        assert ov["devices"][0]["status"] == "active"
        assert ov["devices"][0]["batch_count"] == 2
        assert ov["devices"][0]["row_count"] == 3
        assert ov["row_counts"]["viewer_seconds"] == 3
        assert ov["summary"]["batches_total"] == 2
    finally:
        app.close()


def test_client_retry_after_parsing_and_backoff_formula(tmp_path):
    agent = CloudSyncAgent(tmp_path / "b.db", "http://127.0.0.1:1", "dev_x", "sec_x", jitter_ratio=0.0, max_backoff_s=120)
    assert agent._backoff_seconds(10, 1, None) == 10
    assert agent._backoff_seconds(10, 3, None) == 40
    assert agent._backoff_seconds(10, 20, None) == 120
    assert agent._backoff_seconds(10, 2, retry_after_s=55) == 55
    assert agent._backoff_seconds(10, 1, retry_after_s=7) == 10

    # Real HTTP 429 with Retry-After from server -> CloudSyncError carries status & retry_after_s
    rl = ServerHandle(Path(tempfile.mkdtemp(prefix="pm_rl_test_")), enroll_rate_limit=(1, 60.0))
    try:
        agent_rl = CloudSyncAgent(tmp_path / "b2.db", rl.base, "dev_x", "sec_x")
        try:
            agent_rl._post("/v1/device/enroll", {"pairing_code": "NOPECODE1", "device_uid": "rl-test-01"})
        except CloudSyncError:
            pass
        try:
            agent_rl._post("/v1/device/enroll", {"pairing_code": "NOPECODE2", "device_uid": "rl-test-02"})
            raise AssertionError("expected CloudSyncError 429")
        except CloudSyncError as e:
            assert e.status == 429 and e.retry_after_s is not None and e.retry_after_s >= 1
    finally:
        rl.close()



def test_client_run_forever_backoff_does_not_hot_spin(tmp_path):
    agent = CloudSyncAgent(tmp_path / "spin.db", "http://127.0.0.1:1", "dev_x", "sec_x", heartbeat_interval_s=5, sync_interval_s=10, jitter_ratio=0.0)
    calls = {"n": 0}
    orig_hb = agent.heartbeat

    def _fail_hb(*a, **kw):
        calls["n"] += 1
        raise CloudSyncError("simulated offline")

    agent.heartbeat = _fail_hb
    stop = threading.Event()
    t = threading.Thread(target=agent.run_forever, args=(stop,), daemon=True)
    t.start()
    time.sleep(0.6)
    stop.set()
    t.join(timeout=3)
    assert orig_hb is not None
    assert 1 <= calls["n"] <= 3, calls


def test_load_test_script_small_closed_loop(tmp_path):
    rep = run_load_test({
        "devices": 30,
        "households": 3,
        "batches_per_device": 2,
        "rows_per_batch": 10,
        "client_concurrency": 12,
        "server_workers": 32,
        "server_queue": 64,
        "retries": 3,
        "data_dir": str(tmp_path / "lt"),
    })
    assert rep["ok"] is True, rep
    assert rep["integrity"]["db_batches"] == 60 and rep["integrity"]["db_viewer_rows"] == 600
    assert rep["integrity"]["replay_unexpected_new"] == 0


def test_group_commit_savepoint_isolates_partial_failed_task(tmp_path):
    app = CenterApp(tmp_path / "sp_center", "sp-admin-token-0123456789")
    try:
        def _task(i: int, fail: bool):
            hid = f"hh_sp_{i:03d}"
            ts = now_ms()

            def _fn(conn):
                conn.execute(
                    "INSERT INTO households(id,name,created_at_ms,updated_at_ms) VALUES (?,?,?,?)",
                    (hid, f"组{i}", ts, ts),
                )
                if fail:
                    raise ValueError("injected failure after INSERT")
                return hid

            return self_or_call(app, _fn)

        def self_or_call(a, fn):
            try:
                a._submit_write(fn)
                return ("ok", None)
            except Exception as e:
                return ("err", type(e).__name__)

        with ThreadPoolExecutor(max_workers=24) as ex:
            futs = []
            for i in range(24):
                fail = i % 8 == 0  # 3 failing tasks among 24
                futs.append(ex.submit(_task, i, fail))
            results = [f.result() for f in futs]

        oks = sum(1 for r in results if r[0] == "ok")
        errs = sum(1 for r in results if r[0] == "err")
        assert oks == 21 and errs == 3, results

        conn = sqlite3.connect(str(app.db_path))
        hh_ids = {r[0] for r in conn.execute("SELECT id FROM households WHERE id LIKE 'hh_sp_%'").fetchall()}
        conn.close()
        expected_ids = {f"hh_sp_{i:03d}" for i in range(24) if i % 8 != 0}
        failed_ids = {f"hh_sp_{i:03d}" for i in range(24) if i % 8 == 0}
        # Failed tasks' INSERTs were rolled back by SAVEPOINT; good tasks committed in same group.
        assert hh_ids == expected_ids
        assert not (hh_ids & failed_ids)
    finally:
        app.close()


def test_unforced_overload_burst_recovers_exactly(tmp_path):
    h = ServerHandle(tmp_path, "burst", max_workers=4, max_queue=8)
    try:
        hid = _make_hh(h, "过载家庭")
        _, bc, _ = _req("POST", h.base + "/api/admin/pairing-codes/batch", {"household_id": hid, "count": 60}, h.ah())
        devs = []
        for i, code in enumerate(bc["codes"]):
            st, enr, _ = _req("POST", h.base + "/v1/device/enroll", {"pairing_code": code, "device_uid": f"burst-u-{i:03d}"})
            assert st == 201
            devs.append(enr)

        def _send_one(i: int, retries: int):
            enr = devs[i]
            payload = _payload_rows(f"b_uov_{i:04d}_00001", enr["device_id"], 60, BASE_S + i * 1000)
            raw = gzip.compress(json.dumps(payload).encode("utf-8"))
            hdrs = _dh(enr, True)
            statuses = []
            for att in range(retries + 1):
                try:
                    st, obj, _ = _req("POST", h.base + "/v1/device/batches", headers=hdrs, raw=raw, timeout=15)
                except Exception:
                    st, obj = -1, {}
                statuses.append(st)
                if st in (503, 429, -1) and att < retries:
                    time.sleep(0.05 * (att + 1))
                    continue
                return st, obj, statuses
            return st, obj, statuses

        with ThreadPoolExecutor(max_workers=60) as ex:
            r1 = list(ex.map(lambda i: _send_one(i, 0), range(60)))
        codes1 = [r[0] for r in r1]
        assert 503 in codes1 and 200 in codes1  # server genuinely shed excess load via 503

        with ThreadPoolExecutor(max_workers=60) as ex:
            r2 = list(ex.map(lambda i: _send_one(i, 10), range(60)))
        assert all(st == 200 and obj.get("ok") for st, obj, _ in r2)

        conn = sqlite3.connect(str(h.data_dir / "center.db"))
        b_db = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        r_db = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        b_c = conn.execute("SELECT COALESCE(SUM(batch_count),0) FROM device_counters").fetchone()[0]
        r_c = conn.execute("SELECT row_count FROM table_counters WHERE table_name='viewer_seconds'").fetchone()[0]
        conn.close()
        assert b_db == b_c == 60 and r_db == r_c == 60 * 60
    finally:
        h.close()
