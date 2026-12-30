from __future__ import annotations

import csv
import gzip
import io
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from server import center_server as cs
from server.analytics import UNLOCKED_KEY, allocate_100_pct
from server.mock_mode import CH_NAME, MOCK_CHANNELS, MockFleetSimulator

ADMIN_TOKEN = "analytics-test-admin-token-0123456789"
VALID_POSTURES = {"sitting", "standing", "lying", "unclear"}
VALID_EXPR = {"neutral", "happy", "surprised", "sad", "frown", "unclear"}
VALID_GAZE = {"tv", "phone", "person", "away", "unclear", "tv_estimated"}


@pytest.fixture
def center(tmp_path: Path):
    srv = cs.create_server("127.0.0.1", 0, tmp_path, ADMIN_TOKEN, archive_batches=False, group_commit_window_ms=2.0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv, srv.server_address[1], tmp_path
    srv.shutdown()
    srv.server_close()


def http_req(port: int, path: str, method: str = "GET", body: dict | bytes | None = None, token: str | None = ADMIN_TOKEN, extra_headers: dict | None = None):
    headers = {}
    if token is not None:
        headers["X-Admin-Token"] = token
    data = None
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif isinstance(body, bytes):
        data = body
    headers.update(extra_headers or {})
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return int(r.status), r.read()
    except urllib.error.HTTPError as e:
        return int(e.code), e.read()


def seed_devices(app: cs.CenterApp, specs: list[tuple[str, str]]) -> None:
    def _tx(conn):
        now = int(time.time() * 1000)
        for did, hid in specs:
            conn.execute(
                "INSERT OR IGNORE INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                (hid, "家庭-" + hid, "", "", "[]", now, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO devices(device_id,household_id,device_uid,secret_hash,app_version,firmware,created_at_ms,last_seen_ms) VALUES (?,?,?,?,?,?,?,?)",
                (did, hid, "UID-" + did, "hash-" + did, "test", "test", now, now),
            )
        return True

    app._submit_write(_tx)


def send_vs_batch(app: cs.CenterApp, device_id: str, household_id: str, rows: list[dict], batch_id: str) -> dict:
    payload = {"batch_id": batch_id, "device_id": device_id, "tables": {"viewer_seconds": rows}}
    raw = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return app.store_batch({"device_id": device_id, "household_id": household_id}, raw, "gzip")


def make_vs(ts: int, vk: str, ch: str | None, present: int = 1, posture: str = "sitting", gaze: str = "tv", expr: str = "neutral", facing: int = 1, sess: str = "s1", dist: float = 2.5):
    return {
        "session_id": sess,
        "ts_sec": int(ts),
        "viewer_key": vk,
        "present": present,
        "posture": posture,
        "facing_tv": facing,
        "gaze_target": gaze,
        "expression": expr,
        "confidence": 0.9,
        "channel_id": ch,
        "content_type": "program",
        "distance_m": dist,
        "member_label": None,
    }


# ---------------- Auth, routes, pages ----------------

def test_analytics_auth_and_pages(center):
    srv, port, _ = center
    for ep in [
        "/api/admin/analytics/overview",
        "/api/admin/analytics/channels/now",
        "/api/admin/analytics/channels/share",
        "/api/admin/analytics/time-heatmap",
        "/api/admin/analytics/audience-profile",
        "/api/admin/analytics/report",
        "/api/admin/analytics/export.csv",
    ]:
        assert http_req(port, ep, token=None)[0] == 401
        assert http_req(port, ep, token="wrong-token")[0] == 401
        assert http_req(port, ep, token=ADMIN_TOKEN)[0] == 200

    st_a, b_a = http_req(port, "/analytics", token=None)
    st_r, b_r = http_req(port, "/report", token=None)
    st_root, b_root = http_req(port, "/", token=None)
    assert st_a == 200 and "收视洞察大屏" in b_a.decode("utf-8")
    assert st_r == 200 and "打印 / 另存为 PDF" in b_r.decode("utf-8")
    assert st_root == 200 and "/analytics" in b_root.decode("utf-8")


# ---------------- Exact share math, idempotency, late arrivals, catalog ----------------

def test_channel_share_exact_and_idempotent_and_catalog_learning(center):
    srv, port, _ = center
    app = srv.app
    seed_devices(app, [("d1", "h1"), ("d2", "h2")])

    # Choose completed minute 10 minutes ago to make exact arithmetic deterministic
    m1 = ((int(time.time()) // 60) - 10) * 60
    # chA: 2 viewers for 120s -> 240 person-s ; chB: 1 viewer for 60s -> 60 person-s ; unlocked: 1 viewer 20s
    rows_a = [make_vs(m1 + i, "V1", "chA") for i in range(120)] + [make_vs(m1 + i, "V2", "chA") for i in range(120)]
    rows_b = [make_vs(m1 + i, "V1", "chB", posture="lying", expr="happy", gaze="phone", facing=0) for i in range(60)]
    rows_u = [make_vs(m1 + i, "V3", None, expr="surprised") for i in range(20)]

    r1 = send_vs_batch(app, "d1", "h1", rows_a + rows_u, "batch_aa_0001")
    assert r1["ok"] and not r1["duplicate"]
    send_vs_batch(app, "d2", "h2", rows_b, "batch_bb_0002")

    # Duplicate batch_id retry -> no extra rows anywhere
    dup = send_vs_batch(app, "d1", "h1", rows_a + rows_u, "batch_aa_0001")
    assert dup["duplicate"] is True
    # Different batch_id with same (session, ts, viewer) keys -> fact INSERT OR REPLACE must not double-count rollups
    send_vs_batch(app, "d1", "h1", rows_a, "batch_aa_0003")
    app.analytics.rebuild_all_rollups()

    t_from, t_to = m1 - 60, m1 + 120
    d = app.analytics.channels_share(from_ts=t_from, to_ts=t_to)
    ch_map = {c["channel_key"]: c for c in d["channels"]}
    assert ch_map["chA"]["viewer_person_s"] == 240, ch_map["chA"]
    assert ch_map["chB"]["viewer_person_s"] == 60
    assert ch_map[UNLOCKED_KEY]["viewer_person_s"] == 20
    assert ch_map["chA"]["share_pct"] == 80.0 and ch_map["chB"]["share_pct"] == 20.0
    assert ch_map[UNLOCKED_KEY]["share_pct"] is None  # excluded from identified denominator
    # Identified share sums to exactly 100.0
    s_sum = sum(c["share_pct"] for c in d["channels"] if c["share_pct"] is not None)
    assert abs(s_sum - 100.0) < 1e-9

    # Late-arriving batch into already-rolled minute must update share (not double-count, not miss)
    late_b = [make_vs(m1 + 60 + i, "V1", "chB", posture="lying", expr="happy", gaze="phone", facing=0) for i in range(60)]
    send_vs_batch(app, "d2", "h2", late_b, "batch_bb_late")
    d2 = app.analytics.channels_share(from_ts=t_from, to_ts=t_to)
    m2 = {c["channel_key"]: c for c in d2["channels"]}
    assert m2["chB"]["viewer_person_s"] == 120  # doubled from 60 -> 120, total 360 -> 33.33% / 66.67%
    assert m2["chB"]["viewer_person_s"] == 120 and m2["chA"]["viewer_person_s"] == 240
    assert m2["chB"]["share_pct"] == 33.33 and m2["chA"]["share_pct"] == 66.67
    assert abs(sum(c["share_pct"] for c in d2["channels"] if c["share_pct"] is not None) - 100.0) < 1e-9

    # HTTP admin rebuild rollups endpoint
    st_rb, b_rb = http_req(port, "/api/admin/analytics/rebuild-rollups", method="POST", body={}, token=ADMIN_TOKEN)
    assert st_rb == 200 and json.loads(b_rb)["ok"] is True

    # Catalog learning from uploaded playback_segments
    seg_payload = {
        "batch_id": "batch_seg_0001",
        "device_id": "d1",
        "tables": {
            "playback_segments": [{
                "segment_id": "seg_cat_1", "session_id": "s1", "channel_id": "chA", "channel_name": "测试卫视A",
                "content_type": "program", "start_ts_ms": m1 * 1000, "end_ts_ms": (m1 + 600) * 1000,
            }]
        },
    }
    body = gzip.compress(json.dumps(seg_payload).encode("utf-8"))
    app.store_batch({"device_id": "d1", "household_id": "h1"}, body, "gzip")
    d3 = app.analytics.channels_share(from_ts=t_from, to_ts=t_to)
    lbl_a = next(c["label"] for c in d3["channels"] if c["channel_key"] == "chA")
    assert lbl_a == "测试卫视A"

    # Profile math check on chB (all 120s lying/happy/phone/facing=0)
    pf = app.analytics.audience_profile(from_ts=t_from, to_ts=t_to)
    pb = next(p for p in pf["profiles"] if p["channel_key"] == "chB")
    assert pb["posture_pct"]["lying"] == 100.0 and pb["expression_pct"]["happy"] == 100.0
    assert pb["phone_gaze_pct"] == 100.0 and pb["facing_tv_pct"] == 0.0


def test_snapshot_percentages_sum_exactly_100_and_largest_remainder():
    # Odd three-way split that would round to 99.99 or 100.01 normally
    alloc = allocate_100_pct([("a", 1), ("b", 1), ("c", 1)])
    assert abs(sum(alloc.values()) - 100.0) < 1e-9
    alloc2 = allocate_100_pct([("a", 1), ("b", 1), ("c", 1), ("d", 1), ("e", 1), ("f", 1), ("g", 1)])
    assert abs(sum(alloc2.values()) - 100.0) < 1e-9

    d = allocate_100_pct([])  # empty edge
    assert d == {}


def test_snapshot_and_now_endpoints_and_http_upload(center):
    srv, port, _ = center
    app = srv.app
    seed_devices(app, [("d1", "h1"), ("d2", "h2")])
    now_s = int(time.time()) - 10  # slightly in past to avoid current-second partial cuts

    # Upload one real batch via authenticated HTTP device endpoint (exercises HTTP route + auth + fact upsert)
    # First insert real secret_hash in DB via device auth registry -> use internal store or HTTP with secret
    rows = []
    for i in range(6):
        rows.append(make_vs(now_s + i, "V1", "ch1"))
        rows.append(make_vs(now_s + i, "V2", "ch1"))
        rows.append(make_vs(now_s + i, "V1", "ch2", sess="s2"))  # note V1 different device? Use d2 below
    # Clean unambiguous: d1 has V1,V2 on ch1; d2 has V1 on ch2 via HTTP
    rows_d1 = [make_vs(now_s + i, vk, "ch1") for i in range(6) for vk in ("V1", "V2")]
    rows_d2 = [make_vs(now_s + i, "V1", "ch2") for i in range(6)]
    send_vs_batch(app, "d1", "h1", rows_d1, "batch_http_d1")
    # HTTP path: craft secret for d2 via manage rotate_secret or direct insert secret_hash
    import hashlib as _hl

    sec = "device-secret-for-http-1234567890"
    h = _hl.sha256(sec.encode()).hexdigest()

    def _sec_tx(conn):
        conn.execute("UPDATE devices SET secret_hash=? WHERE device_id='d2'", (h,))
        return True

    app._submit_write(_sec_tx)
    payload = json.dumps({"batch_id": "batch_http_real_01", "device_id": "d2", "tables": {"viewer_seconds": rows_d2}}).encode("utf-8")
    st, body = http_req(
        port, "/v1/device/batches", method="POST", body=payload, token=None,
        extra_headers={"X-Device-Id": "d2", "Authorization": f"Bearer {sec}", "Content-Type": "application/json"},
    )
    assert st == 200 and json.loads(body)["ok"] is True

    ov = app.analytics.overview(window_s=60)
    assert ov["snapshot"]["total_people"] == 3  # 2 on ch1 + 1 on ch2 in latest complete second
    assert abs(sum(c["people_pct"] for c in ov["snapshot"]["channels"]) - 100.0) < 1e-9
    assert ov["top_channel_now"]["channel_key"] == "ch1" and ov["top_channel_now"]["people"] == 2 and ov["top_channel_now"]["people_pct"] == 66.67

    nw = app.analytics.channels_now(window_s=60)
    assert abs(sum(c["share_pct"] for c in nw["channels"] if c["share_pct"] is not None) - 100.0) < 1e-9


def test_time_heatmap_csv_and_report_structure(center):
    srv, port, _ = center
    app = srv.app
    seed_devices(app, [("d1", "h1")])
    m1 = ((int(time.time()) // 60) - 70) * 60  # ~70 minutes ago so spans >1 hour bucket
    rows = []
    for i in range(1800):  # 30 minutes x 1 viewer on chA, then 30 min on chB
        ch = "chA" if i < 900 else "chB"
        rows.append(make_vs(m1 + i, "V1", ch, posture="sitting" if ch == "chA" else "standing", expr="happy" if ch == "chA" else "sad"))
    send_vs_batch(app, "d1", "h1", rows, "batch_hm_0001")

    hm = app.analytics.time_heatmap(hours=3, top_channels=8)
    assert hm["ok"] and len(hm["channels"]) >= 2 and len(hm["rows"]) >= 2
    for r in hm["rows"]:
        if r["total_identified_person_s"] > 0:
            s = sum(c["share_pct"] for c in r["cells"].values())
            assert abs(s - 100.0) < 0.5

    for kind in ("channel_share", "hourly_channel", "channel_profile"):
        raw = app.analytics.export_csv(kind, hours=3)
        assert raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
        parsed = list(csv.reader(io.StringIO(text)))
        assert len(parsed) >= 2 and len(parsed[0]) >= 5

    with pytest.raises(ValueError):
        app.analytics.export_csv("nope")

    rp = app.analytics.report_payload(hours=3)
    for k in ("overview", "top_channels", "busiest_hours", "profiles", "definitions", "share_note"):
        assert k in rp
    assert rp["mock_mode"] is False


# ---------------- Mock simulator tests ----------------

def test_mock_simulator_taxonomy_live_and_stop(tmp_path: Path):
    srv = cs.create_server("127.0.0.1", 0, tmp_path / "mock_srv", "m" * 32, mock_mode=True, archive_batches=False, group_commit_window_ms=2.0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        app = srv.app
        assert app.mock_mode is True
        sim = MockFleetSimulator(app, households=6, devices=8, hours=4, seed=123, live=True, interval_s=0.5)
        app._mock_sim = sim
        t0 = time.time()
        sim.start()
        assert time.time() - t0 < 30.0

        with app._db(write=False) as conn:
            rows = conn.execute("SELECT payload_json FROM records WHERE table_name='viewer_seconds' LIMIT 500").fetchall()
            fact_post = [r[0] for r in conn.execute("SELECT DISTINCT posture FROM fact_viewer_second").fetchall()]
            fact_expr = [r[0] for r in conn.execute("SELECT DISTINCT expression FROM fact_viewer_second").fetchall()]
            fact_gaze = [r[0] for r in conn.execute("SELECT DISTINCT gaze_target FROM fact_viewer_second").fetchall()]
            n_fact_before = conn.execute("SELECT COUNT(*) FROM fact_viewer_second").fetchone()[0]

        assert all(p in VALID_POSTURES for p in fact_post)
        assert all(e in VALID_EXPR for e in fact_expr)
        assert all(g in VALID_GAZE for g in fact_gaze)
        assert rows  # real records table also populated via real store_batch

        ov = app.analytics.overview(window_s=60)
        assert ov["mock_mode"] is True and ov["snapshot"]["total_people"] > 0
        sh = app.analytics.channels_share(hours=4)
        assert len(sh["channels"]) >= 2 and sh["total_viewer_person_s"] > 0
        hm = app.analytics.time_heatmap(hours=4)
        assert len(hm["rows"]) >= 4
        # Physical sanity: mock fleet of 8 devices never exceeds realistic concurrent viewers
        for r in hm["rows"]:
            assert 0 <= r["avg_people_total"] <= 8 * 2.5

        # Live thread should push new facts within ~3 seconds
        deadline = time.time() + 8.0
        n_grew = False
        while time.time() < deadline:
            time.sleep(0.6)
            with app._db(write=False) as conn:
                n_now = conn.execute("SELECT COUNT(*) FROM fact_viewer_second").fetchone()[0]
            if n_now > n_fact_before:
                n_grew = True
                break
        assert n_grew, "mock live thread did not produce new fact rows"

        sim.stop()
        app._mock_sim = None
    finally:
        srv.shutdown()
        srv.server_close()
    assert srv.app._closed is True


def test_mock_cli_uses_isolated_default_data_dir_and_serve_untouched(monkeypatch):
    captured = {}

    def fake_serve(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return 0

    monkeypatch.setattr(cs, "serve", fake_serve)
    assert cs.main(["mock", "--no-mock-live", "--mock-devices", "12"]) == 0
    assert captured["args"][2] == "server/mock_data"
    assert captured["kwargs"]["mock_cfg"]["live"] is False
    assert captured["kwargs"]["mock_cfg"]["devices"] == 12
    assert captured["kwargs"]["archive_batches"] is False

    captured.clear()
    assert cs.main(["serve"]) == 0
    assert captured["args"][2] == "server/data"
    assert captured["kwargs"]["mock_cfg"] is None
    assert captured["kwargs"]["archive_batches"] is True


def test_partial_hour_mean_uses_covered_seconds_not_3600(center):
    srv, port, _ = center
    app = srv.app
    seed_devices(app, [("d1", "h1")])
    # Put 6 viewers watching chA for 5 minutes inside a single hour (only 300s of data in that hour)
    now_s = int(time.time())
    # Pick start of an hour 3 hours ago so it's fully inside a past hour
    h_start = ((now_s // 3600) - 3) * 3600
    t0 = h_start + 60  # start at :01 minute
    rows = [make_vs(t0 + i, f"V{v}", "chP") for i in range(300) for v in range(1, 7)]
    send_vs_batch(app, "d1", "h1", rows, "batch_partial_hour_1")

    hm = app.analytics.time_heatmap(hours=4, top_channels=5)
    row_h = next(r for r in hm["rows"] if r["hour_ts"] == h_start)
    # 6 concurrent people present for those 5 minutes -> avg_people must be ~6 (NOT 6*300/3600 = 0.5!)
    assert row_h["covered_s"] <= 600, row_h["covered_s"]
    assert row_h["avg_people_total"] == pytest.approx(6.0, abs=0.2), row_h
    assert row_h["cells"]["chP"]["avg_people"] == pytest.approx(6.0, abs=0.2)
