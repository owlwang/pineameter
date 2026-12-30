#!/usr/bin/env python3
"""End-to-end local simulation of the PineaMeter cloud sync MVP.

Starts the center server in-process, creates a household + pairing code, enrolls a
simulated device, seeds a local SQLite database with sample rows, runs the
CloudSyncAgent (heartbeat + gzip batch upload), then prints the server overview.

Run:
  python3 scripts/simulate_sync.py
  python3 scripts/simulate_sync.py --data-dir /tmp/pineameter_sim
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from urllib import request as urlrequest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from board.src.cloud_sync import CloudSyncAgent  # noqa: E402
from board.src.storage import Storage  # noqa: E402
from server.center_server import create_server  # noqa: E402


def _req(method: str, url: str, body=None, headers=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    h = dict(headers or {})
    if body is not None:
        h.setdefault("Content-Type", "application/json")
    req = urlrequest.Request(url, data=data, headers=h, method=method)
    with urlrequest.urlopen(req, timeout=5) as r:
        raw = r.read()
        return r.status, (json.loads(raw.decode("utf-8")) if raw else {})


def seed_device_db(db_path: Path, base_ts_ms: int, viewer_count: int = 6):
    st = Storage(db_path)
    session_id = "sess_sim_001"
    st.insert_session(session_id, base_ts_ms, consent_ack=True, app_version="0.1.0", note="simulated device")
    rows, extras = [], []
    for i in range(viewer_count):
        ts = base_ts_ms // 1000 + i
        rows.append({
            "session_id": session_id, "ts_sec": ts, "viewer_key": "V1", "present": 1,
            "posture": "sitting", "facing_tv": 1, "gaze_target": "tv", "activity": "watching_tv",
            "expression": "happy", "confidence": 0.9, "evidence_source": "vlm",
            "channel_id": "ch_cctv1", "content_type": "program", "creative_id": None,
            "audio_state": "CHANNEL_LOCKED_PROGRAM", "provisional": 0,
        })
        extras.append({"session_id": session_id, "ts_sec": ts, "viewer_key": "V1",
                       "member_label": "本人", "distance_m": 1.34, "sound_activity": "节目有声"})
    st.upsert_viewer_seconds(rows, session_id=session_id)
    st.upsert_viewer_extra(extras, session_id=session_id)
    st.upsert_segments([{
        "segment_id": "seg_sim_001", "session_id": session_id, "channel_id": "ch_cctv1", "channel_name": "CCTV1",
        "content_type": "program", "start_ts_ms": base_ts_ms, "end_ts_ms": base_ts_ms + viewer_count * 1000,
        "end_reason": "session_end", "score": 99.0, "source": "acr_lcd", "audio_state": "CHANNEL_LOCKED_PROGRAM",
    }], session_id=session_id)
    st.record_model_call({"ts_ms": base_ts_ms + 500, "model_id": "MiniCPM-V-4.7-1B", "kind": "vlm", "latency_ms": 578.4, "ok": True})
    st.close()
    return session_id


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="PineaMeter sync MVP local simulation")
    p.add_argument("--data-dir", default=None, help="data dir (default: temporary directory)")
    p.add_argument("--keep-data", action="store_true", help="keep the temporary data dir")
    args = p.parse_args(argv)

    tmp = None
    if args.data_dir:
        data_dir = Path(args.data_dir)
        if data_dir.exists():
            shutil.rmtree(data_dir)
        data_dir.mkdir(parents=True)
    else:
        tmp = Path(tempfile.mkdtemp(prefix="pineameter_sync_sim_"))
        data_dir = tmp

    admin_token = "sim-admin-token-0123456789"
    srv = create_server("127.0.0.1", 0, data_dir / "center", admin_token=admin_token)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        admin_h = {"X-Admin-Token": admin_token}
        # 1) household + pairing code
        code, hh = _req("POST", base + "/api/admin/households", {
            "name": "模拟家庭·1号", "location": "北京·客厅",
            "members": [{"member_id": "M1", "label": "本人", "age_band": "25-34", "gender": "男"}],
        }, admin_h)
        assert code == 201, (code, hh)
        household_id = hh["household"]["id"]
        code, pc = _req("POST", base + "/api/admin/pairing-codes", {"household_id": household_id}, admin_h)
        assert code == 201, (code, pc)
        # 2) device enrollment
        code, enr = _req("POST", base + "/v1/device/enroll", {
            "pairing_code": pc["code"], "device_uid": "sim-device-001",
            "app_version": "0.1.0", "firmware": "sim",
        })
        assert code == 201, (code, enr)
        print(f"[1] 已创建家庭 {household_id} / 配对码 {pc['code']} / 设备 {enr['device_id']} 注册成功")

        # 2) seed local SQLite & sync
        db_path = data_dir / "device" / "ratings.db"
        base_ts_ms = int(time.time() * 1000) - 60 * 1000
        seed_device_db(db_path, base_ts_ms, viewer_count=6)
        agent = CloudSyncAgent(
            db_path, base, enr["device_id"], enr["device_secret"],
            heartbeat_interval_s=60, sync_interval_s=600, batch_max_rows=100,
            lag_seconds=0, app_version="0.1.0",
        )
        res1 = agent.sync_once(max_batches=10)
        assert res1["ok"], res1
        print(f"[2] 第一次同步: 心跳 OK, 批次={len(res1['batches'])}, 行数={[b['rows'] for b in res1['batches']]}")

        # 3) add more local rows and sync incrementally
        st = Storage(db_path)
        extra_ts = base_ts_ms // 1000 + 6
        st.upsert_viewer_seconds([{
            "session_id": "sess_sim_001", "ts_sec": extra_ts, "viewer_key": "V1", "present": 1,
            "posture": "sitting", "facing_tv": 1, "gaze_target": "tv", "activity": "watching_tv",
            "expression": "happy", "confidence": 0.9, "evidence_source": "vlm",
            "channel_id": "ch_cctv1", "content_type": "program", "audio_state": "CHANNEL_LOCKED_PROGRAM",
            "provisional": 0,
        }], session_id="sess_sim_001")
        st.close()
        res2 = agent.sync_once(max_batches=10)
        assert res2["ok"], res2
        print(f"[3] 增量同步: 批次={len(res2['batches'])}, 行数={[b['rows'] for b in res2['batches']]}")

        # 4) verify server overview
        code, ov = _req("GET", base + "/api/admin/overview", headers=admin_h)
        assert code == 200 and ov["ok"]
        dev = ov["devices"][0]
        print(f"[4] 服务端概览: 设备={dev['device_id']} 在线心跳={dev['last_seen_ms'] is not None} "
              f"批次数={dev['batch_count']} 记录数={dev['row_count']}")
        print("    行统计:", json.dumps(ov["row_counts"], ensure_ascii=False))
        print("    本地剩余待同步:", json.dumps(agent.pending_counts(), ensure_ascii=False))
        assert ov["row_counts"].get("viewer_seconds") == 7
        print("[PASS] 本地模拟设备 → 中心服务 同步闭环验证通过（enroll/heartbeat/gzip batch/增量游标）")
        print(f"    服务端数据目录: {data_dir / 'center'}")
        print("    启动真实服务: python3 server/center_server.py serve --host 127.0.0.1 --port 8787 --data-dir server/data")
        return 0
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
        if tmp is not None and not args.keep_data:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
