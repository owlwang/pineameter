from __future__ import annotations

import gzip
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

import pytest

from board.src.cloud_sync import CloudSyncAgent, CloudSyncError, load_cloud_config
from board.src.storage import Storage
from server.center_server import create_server


ROOT = Path(__file__).resolve().parents[1]
BASE_TS_MS = 1_800_000_000_000  # fixed timestamp for deterministic tests
BASE_TS_S = BASE_TS_MS // 1000
NOW_S = BASE_TS_S + 100


def _req(method: str, url: str, body=None, headers=None, raw: bytes | None = None):
    hdrs = dict(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlrequest.urlopen(req, timeout=5) as r:
            raw_resp = r.read()
            return r.status, json.loads(raw_resp.decode("utf-8")) if raw_resp else {}
    except urlerror.HTTPError as e:
        raw_resp = e.read()
        try:
            obj = json.loads(raw_resp.decode("utf-8"))
        except Exception:
            obj = {"raw": raw_resp[:200].decode("utf-8", "ignore")}
        return e.code, obj


class CenterFixture:
    def __init__(self, tmp_path: Path):
        self.admin_token = "test-admin-token-0123456789"
        self.srv = create_server("127.0.0.1", 0, tmp_path / "center-data", admin_token=self.admin_token)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=2)

    def admin_headers(self):
        return {"X-Admin-Token": self.admin_token}


@pytest.fixture
def center(tmp_path):
    c = CenterFixture(tmp_path)
    try:
        yield c
    finally:
        c.close()


def _create_household_and_enroll(center: CenterFixture, device_uid="sim-device-001"):
    code, hh = _req("POST", center.base + "/api/admin/households",
                    {"name": "测试家庭A", "location": "北京", "members": [{"member_id": "M1", "label": "本人", "age_band": "25-34", "gender": "男"}]},
                    center.admin_headers())
    assert code == 201 and hh["ok"]
    household_id = hh["household"]["id"]
    code, pc = _req("POST", center.base + "/api/admin/pairing-codes", {"household_id": household_id}, center.admin_headers())
    assert code == 201 and pc["ok"]
    code, enr = _req("POST", center.base + "/v1/device/enroll",
                     {"pairing_code": pc["code"], "device_uid": device_uid, "app_version": "0.1.0", "firmware": "test"})
    assert code == 201 and enr["ok"]
    return household_id, pc["code"], enr


def _seed_local_db(db_path: Path, count: int = 4, start_ts: int = BASE_TS_S):
    st = Storage(db_path)
    st.insert_session("sess-sim-1", BASE_TS_MS, consent_ack=True, app_version="0.1.0", note="sim")
    rows = []
    extras = []
    for i in range(count):
        ts = start_ts + i
        rows.append({
            "session_id": "sess-sim-1", "ts_sec": ts, "viewer_key": "V1", "present": 1,
            "posture": "sitting", "facing_tv": 1, "gaze_target": "tv", "activity": "watching_tv",
            "expression": "happy", "confidence": 0.9, "evidence_source": "vlm",
            "channel_id": "ch1", "content_type": "program", "creative_id": None,
            "audio_state": "CHANNEL_LOCKED_PROGRAM", "provisional": 0,
        })
        extras.append({"session_id": "sess-sim-1", "ts_sec": ts, "viewer_key": "V1",
                       "member_label": "本人", "distance_m": 1.34, "sound_activity": "节目有声"})
    st.upsert_viewer_seconds(rows, session_id="sess-sim-1")
    st.upsert_viewer_extra(extras, session_id="sess-sim-1")
    st.upsert_segments([{
        "segment_id": "seg-1", "session_id": "sess-sim-1", "channel_id": "ch1", "channel_name": "CCTV1",
        "content_type": "program", "start_ts_ms": BASE_TS_MS, "end_ts_ms": BASE_TS_MS + 5000,
        "end_reason": "switch", "score": 99.0, "source": "acr_lcd", "audio_state": "CHANNEL_LOCKED_PROGRAM",
    }], session_id="sess-sim-1")
    st.record_model_call({"ts_ms": BASE_TS_MS + 1000, "model_id": "MiniCPM-V-4.7-1B", "kind": "vlm", "latency_ms": 578.4, "ok": True})
    st.close()


def test_enroll_enforces_one_time_code_and_device_auth(center):
    household_id, pair_code, enr = _create_household_and_enroll(center)
    assert enr["household_id"] == household_id
    assert enr["device_id"].startswith("dev_")
    assert len(enr["device_secret"]) >= 32
    assert enr["config"]["household"]["id"] == household_id

    # pairing code is one-time
    code, body = _req("POST", center.base + "/v1/device/enroll",
                      {"pairing_code": pair_code, "device_uid": "sim-device-002"})
    assert code == 409 and body["ok"] is False

    dev_h = {"X-Device-Id": enr["device_id"], "Authorization": "Bearer " + enr["device_secret"]}
    # wrong / missing secret rejected
    assert _req("GET", center.base + "/v1/device/config")[0] == 401
    assert _req("GET", center.base + "/v1/device/config", headers={"X-Device-Id": enr["device_id"], "Authorization": "Bearer wrong"})[0] == 401
    code, cfg = _req("GET", center.base + "/v1/device/config", headers=dev_h)
    assert code == 200 and cfg["ok"] and cfg["members"][0]["member_id"] == "M1"
    # admin overview requires admin token
    assert _req("GET", center.base + "/api/admin/overview")[0] == 401
    code, ov = _req("GET", center.base + "/api/admin/overview", headers=center.admin_headers())
    assert code == 200 and len(ov["devices"]) == 1
    assert "secret_hash" not in ov["devices"][0]


def test_sync_agent_batches_cursor_and_incremental(center, tmp_path):
    household_id, _, enr = _create_household_and_enroll(center, device_uid="sim-dev-sync")
    db = tmp_path / "local.db"
    _seed_local_db(db, count=4)
    agent = CloudSyncAgent(
        db, center.base, enr["device_id"], enr["device_secret"],
        heartbeat_interval_s=60, sync_interval_s=600, batch_max_rows=100, lag_seconds=0,
        now_fn=lambda: NOW_S,
    )
    assert agent.pending_counts()["viewer_seconds"] == 4

    res = agent.sync_once(max_batches=10, now_ms=NOW_S * 1000)
    assert res["ok"] is True
    assert res["heartbeat"]["ok"] is True
    assert len(res["batches"]) >= 1
    assert agent.pending_counts()["viewer_seconds"] == 0
    assert agent.pending_counts()["model_calls_audit"] == 0
    assert agent.pending_counts()["playback_segments"] == 0
    assert agent.pending_counts()["sessions"] == 0

    code, ov = _req("GET", center.base + "/api/admin/overview", headers=center.admin_headers())
    assert code == 200
    assert ov["row_counts"]["viewer_seconds"] == 4
    assert ov["row_counts"]["playback_segments"] == 1
    assert ov["row_counts"]["sessions"] == 1
    assert ov["row_counts"]["model_calls_audit"] == 1
    dev = ov["devices"][0]
    assert dev["device_id"] == enr["device_id"]
    assert dev["last_seen_ms"] is not None and dev["batch_count"] >= 1
    assert dev["last_stats"]["pending"]["viewer_seconds"] == 4  # heartbeat sent before upload in the same cycle
    hb_after = agent.heartbeat()
    assert hb_after["ok"] is True
    code, ov_after = _req("GET", center.base + "/api/admin/overview", headers=center.admin_headers())
    assert ov_after["devices"][0]["last_stats"]["pending"]["viewer_seconds"] == 0
    # local staged batch file exists on server
    batch_files = list((tmp_path / "center-data" / "batches" / enr["device_id"]).glob("*.json.gz"))
    assert batch_files

    # nothing new -> no batch
    res2 = agent.sync_once(max_batches=10, now_ms=NOW_S * 1000)
    assert res2["ok"] is True and res2["batches"] == []

    # add one more local second -> only one new row uploaded
    st = Storage(db)
    st.upsert_viewer_seconds([{
        "session_id": "sess-sim-1", "ts_sec": BASE_TS_S + 4, "viewer_key": "V1", "present": 1,
        "posture": "sitting", "facing_tv": 1, "gaze_target": "tv", "activity": "watching_tv",
        "expression": "happy", "confidence": 0.9, "evidence_source": "vlm",
        "channel_id": "ch1", "content_type": "program", "audio_state": "CHANNEL_LOCKED_PROGRAM", "provisional": 0,
    }], session_id="sess-sim-1")
    st.close()
    res3 = agent.sync_once(max_batches=10, now_ms=NOW_S * 1000)
    assert res3["ok"] is True and len(res3["batches"]) == 1
    assert res3["batches"][0]["rows"].get("viewer_seconds") == 1
    code, ov2 = _req("GET", center.base + "/api/admin/overview", headers=center.admin_headers())
    assert ov2["row_counts"]["viewer_seconds"] == 5


def test_batch_is_idempotent_by_batch_id_and_upsert(center):
    _, _, enr = _create_household_and_enroll(center, device_uid="sim-dev-idem")
    dev_h = {"X-Device-Id": enr["device_id"], "Authorization": "Bearer " + enr["device_secret"], "Content-Type": "application/json", "Content-Encoding": "gzip"}
    payload = {
        "schema_version": 1, "batch_id": "b_idem_12345678", "device_id": enr["device_id"],
        "tables": {"viewer_seconds": [{
            "session_id": "s1", "ts_sec": BASE_TS_S, "viewer_key": "V1", "present": 1,
            "posture": "sitting", "facing_tv": 1, "gaze_target": "tv", "expression": "happy",
        }]},
    }
    raw = gzip.compress(json.dumps(payload).encode("utf-8"))
    code1, r1 = _req("POST", center.base + "/v1/device/batches", headers=dev_h, raw=raw)
    code2, r2 = _req("POST", center.base + "/v1/device/batches", headers=dev_h, raw=raw)
    assert code1 == 200 and r1["ok"] and r1["duplicate"] is False and r1["accepted_rows"]["viewer_seconds"] == 1
    assert code2 == 200 and r2["ok"] and r2["duplicate"] is True
    code, ov = _req("GET", center.base + "/api/admin/overview", headers=center.admin_headers())
    assert ov["row_counts"]["viewer_seconds"] == 1
    assert len(ov["batches"]) == 1
    # malformed device match is rejected
    bad = dict(payload); bad["batch_id"] = "b_bad_12345678"; bad["device_id"] = "dev_other"
    code3, r3 = _req("POST", center.base + "/v1/device/batches", headers=dev_h, raw=gzip.compress(json.dumps(bad).encode()))
    assert code3 == 400 and r3["ok"] is False


def test_heartbeat_command_queue_and_ack(center):
    _, _, enr = _create_household_and_enroll(center, device_uid="sim-dev-cmd")
    dev_h = {"X-Device-Id": enr["device_id"], "Authorization": "Bearer " + enr["device_secret"]}
    code, cm = _req("POST", center.base + "/api/admin/commands",
                    {"device_id": enr["device_id"], "type": "set_profile", "payload": {"profile": "ad_focus"}},
                    center.admin_headers())
    assert code == 201 and cm["ok"]
    cid = cm["command"]["id"]

    # heartbeat via HTTP returns pending command, second heartbeat no longer lists it as pending
    code, hb = _req("POST", center.base + "/v1/device/heartbeat", {"app_version": "0.1.0", "stats": {"pending": {"viewer_seconds": 0}}}, dev_h)
    assert code == 200 and hb["ok"] and len(hb["commands"]) == 1 and hb["commands"][0]["id"] == cid
    assert hb["commands"][0]["payload"] == {"profile": "ad_focus"}
    code, hb2 = _req("POST", center.base + "/v1/device/heartbeat", {"app_version": "0.1.0"}, dev_h)
    assert code == 200 and hb2["commands"] == []
    code, ack = _req("POST", center.base + "/v1/device/commands/ack", {"command_id": cid}, dev_h)
    assert code == 200 and ack["ok"] and ack["status"] == "acked"


def test_cloud_config_resolution_env(monkeypatch):
    monkeypatch.setenv("PINEAMETER_CLOUD_BASE_URL", "https://center.example.test")
    monkeypatch.setenv("PINEAMETER_DEVICE_ID", "dev_env")
    monkeypatch.setenv("PINEAMETER_DEVICE_SECRET", "secret_env_value_long")
    cfg = load_cloud_config({"cloud": {"enabled": True}})
    assert cfg["enabled"] is True and cfg["base_url"] == "https://center.example.test"
    assert cfg["device_id"] == "dev_env" and cfg["device_secret"] == "secret_env_value_long"
    cfg2 = load_cloud_config({"cloud": {"enabled": False}})
    assert cfg2["enabled"] is False

def test_pending_batch_reused_after_lost_response(center, tmp_path):
    _, _, enr = _create_household_and_enroll(center, device_uid="sim-dev-retry")
    db = tmp_path / "local_retry.db"
    _seed_local_db(db, count=4)
    agent = CloudSyncAgent(
        db, center.base, enr["device_id"], enr["device_secret"],
        batch_max_rows=100, lag_seconds=0, now_fn=lambda: float(NOW_S),
    )
    payload, cursors = agent.collect_batch(now_ms=NOW_S * 1000)
    assert payload is not None and payload["batch_id"]
    batch_id = payload["batch_id"]
    # Calling collect again before ack returns the persisted pending batch (same batch_id)
    p2, c2 = agent.collect_batch(now_ms=NOW_S * 1000)
    assert p2["batch_id"] == batch_id and c2 == cursors

    # Simulate: server already accepted the batch, but the client response was lost.
    direct = agent._post("/v1/device/batches", payload, gzip_body=True)
    assert direct["ok"] is True and direct["duplicate"] is False
    orig_post = agent._post

    def _drop(*a, **kw):
        raise CloudSyncError("simulated lost response")

    agent._post = _drop
    with pytest.raises(CloudSyncError):
        agent.push_batch(payload, cursors)
    # cursor did NOT advance, pending batch still exists
    assert agent.pending_counts()["viewer_seconds"] == 4
    p3, _ = agent.collect_batch(now_ms=NOW_S * 1000)
    assert p3["batch_id"] == batch_id

    # Network restored: next sync reuses the same batch_id; server deduplicates.
    agent._post = orig_post
    res = agent.sync_once(max_batches=10, now_ms=NOW_S * 1000)
    assert res["ok"] is True and len(res["batches"]) == 1
    assert res["batches"][0]["batch_id"] == batch_id
    assert res["batches"][0]["response"]["duplicate"] is True
    assert agent.pending_counts()["viewer_seconds"] == 0

    code, ov = _req("GET", center.base + "/api/admin/overview", headers=center.admin_headers())
    assert code == 200
    assert len(ov["batches"]) == 1, "lost-response retry must not create a duplicate batch"
    assert ov["row_counts"]["viewer_seconds"] == 4

def test_onboard_and_verify_cli_end_to_end(center, tmp_path):
    cfg_path = tmp_path / "cloud_settings.json"
    cmd = [
        sys.executable, str(ROOT / "scripts" / "cloud_onboard.py"),
        "--base-url", center.base, "--admin-token", center.admin_token,
        "--household-name", "CLI家庭", "--location", "北京",
        "--device-uid", "sim-cli-001", "--out-config", str(cfg_path),
        "--sync-interval-s", "15",
    ]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    assert cfg_path.is_file()
    assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))["cloud"]
    assert cfg["enabled"] is True and cfg["base_url"] == center.base
    assert cfg["device_id"].startswith("dev_") and len(cfg["device_secret"]) >= 32

    # Device sync using the generated config
    db = tmp_path / "onboard_local.db"
    _seed_local_db(db, count=3)
    agent = CloudSyncAgent(
        db, cfg["base_url"], cfg["device_id"], cfg["device_secret"],
        heartbeat_interval_s=cfg["heartbeat_interval_s"], sync_interval_s=cfg["sync_interval_s"],
        batch_max_rows=cfg["batch_max_rows"], lag_seconds=0, now_fn=lambda: float(NOW_S),
    )
    res = agent.sync_once(max_batches=10, now_ms=NOW_S * 1000)
    assert res["ok"] is True and len(res["batches"]) >= 1

    # verify_cloud_sync CLI polls center and exits 0
    cmd2 = [
        sys.executable, str(ROOT / "scripts" / "verify_cloud_sync.py"),
        "--base-url", center.base, "--admin-token", center.admin_token,
        "--device-uid", "sim-cli-001", "--timeout", "10", "--interval", "0.3",
    ]
    r2 = subprocess.run(cmd2, cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "[PASS]" in r2.stdout and "batch" in r2.stdout
