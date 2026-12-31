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
from server.mock_mode import MockFleetSimulator

ADMIN = "tam-dash-admin-token-0123456789"


def _mk_app(tmp_path: Path, mock: bool = False):
    srv = cs.create_server(
        "127.0.0.1", 0, tmp_path / "data", ADMIN,
        mock_mode=mock, archive_batches=False, group_commit_window_ms=1.0,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _http(method: str, url: str, token: str | None = None, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    hdr = {}
    if token is not None:
        hdr["X-Admin-Token"] = token
    if data is not None:
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type", "")
            return r.status, (json.loads(raw) if "application/json" in ct else raw)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


def _send_rows(app, device_id: str, household_id: str, rows: list[dict], tag: str):
    payload = {"batch_id": f"b_{tag}_{time.time_ns()}", "device_id": device_id, "tables": {"viewer_seconds": rows}}
    body = gzip.compress(json.dumps(payload).encode("utf-8"))
    r1 = app.store_batch({"device_id": device_id, "household_id": household_id}, body, "gzip")
    assert r1["ok"]


def _vrow(ts: int, vk: str, ch: str | None, ct: str = "program", gaze: str = "tv") -> dict:
    return {
        "session_id": "sess1", "ts_sec": ts, "viewer_key": vk, "present": 1,
        "posture": "sitting", "facing_tv": 1 if gaze == "tv" else 0, "gaze_target": gaze,
        "expression": "neutral", "channel_id": ch, "content_type": ct,
    }


def test_trends_bucket_average_terminal_rating_and_yesterday(tmp_path: Path):
    srv, _ = _mk_app(tmp_path)
    app = srv.app
    try:
        # 10 registered devices for terminal rating denominator
        def _ins_dev(conn):
            for i in range(10):
                conn.execute(
                    "INSERT INTO devices(device_id,household_id,device_uid,secret_hash,created_at_ms) VALUES (?,?,?,?,?)",
                    (f"d{i}", "h1", f"uid_{i}", "x" * 64, int(time.time() * 1000)),
                )
            return True
        app._submit_write(_ins_dev)

        base_min = ((int(time.time()) - 2 * 3600) // 600) * 600
        # 10 consecutive minutes: chA has 6 viewers on odd minutes, 2 viewers on even minutes
        rows_by_dev: dict[str, list[dict]] = {}
        for m in range(10):
            ts = base_min + m * 60
            n_a = 6 if m % 2 == 1 else 2
            for vi in range(1, n_a + 1):
                for s in range(60):
                    rows_by_dev.setdefault(f"vd{vi}", []).append(_vrow(ts + s, f"V{vi}", "chA"))

        for did, rs in rows_by_dev.items():
            _send_rows(app, did, "h1", rs, f"cur_{did}")
        # Add sparse yesterday marker across full 10 min so yesterday total_people is computable at same buckets
        def _ins_y_rollups(conn):
            for m in range(10):
                conn.execute(
                    "INSERT OR REPLACE INTO rollup_minute_channel(minute_ts,channel_key,viewer_person_s,device_cnt) VALUES (?,?,?,?)",
                    ((base_min + m * 60 - 86400) // 60 * 60, "chA", 8 * 60, 2),
                )
            return True
        app.analytics.refresh_rollups(force=True)
        app._submit_write(_ins_y_rollups)

        tr = app.analytics.trends(from_ts=base_min, to_ts=base_min + 600, bucket_s=60, channel_keys=["chA"], top_channels=1)
        assert tr["bucket_s"] == 60 and len(tr["ts"]) == 10
        # Odd minute index 1 has 6 people on chA; even minute index 0 has 2 people
        assert tr["ch_people"]["chA"][1] == 6.0
        assert tr["ch_people"]["chA"][0] == 2.0
        # Terminal rating: in 1-minute bucket with 6 people from 6 distinct devices? device_cnt = distinct devices with present rows
        # 6 viewers map to vd1..vd6 = 6 devices out of 10 -> 60% terminal rating
        assert tr["ch_ratings_terminal"]["chA"][1] == 60.0
        assert tr["ch_ratings_terminal"]["chA"][0] == 20.0  # 2 devices / 10 registered

        # 10-minute bucket aggregates all 10 covered minutes: mean of ten values [2,6,2,6,2,6,2,6,2,6] = 4.0
        tr10 = app.analytics.trends(from_ts=base_min, to_ts=base_min + 600, bucket_s=600, channel_keys=["chA"], top_channels=1)
        assert tr10["bucket_s"] == 600 and len(tr10["ts"]) == 1
        assert tr10["ch_people"]["chA"][0] == 4.0
        assert tr10["total_people"][0] == 4.0
        assert tr10["summary"]["peak_total_people"] == 4.0
        # Yesterday pre-seeded rollup has 8 people per minute -> 8.0 average, yesterday comparison available
        assert tr10["yesterday"]["available"] is True
        assert tr10["yesterday"]["total_people"][0] == 8.0
    finally:
        app.close()
        srv.server_close()


def test_stay_reach_switch_and_unlocked_bridge(tmp_path: Path):
    srv, _ = _mk_app(tmp_path)
    app = srv.app
    try:
        t0 = ((int(time.time()) - 3600) // 60) * 60
        # Viewer A (hh1): chA 1000..1059 (60s) + unlocked 2s + chA 1062..1079 (18s) => 78s on chA, one continuous 78s bout
        rows_a = []
        for ts in range(t0 + 1000, t0 + 1060):
            rows_a.append(_vrow(ts, "VA", "chA"))
        for ts in range(t0 + 1060, t0 + 1062):
            rows_a.append(_vrow(ts, "VA", None))  # channel_id None -> UNLOCKED_KEY in fact_row_tuple
        for ts in range(t0 + 1062, t0 + 1080):
            rows_a.append(_vrow(ts, "VA", "chA"))
        # Switch chA -> chB at t0+1080 (1s after last identified chA ts 1079) -> chB for 10s (below 60s reach)
        for ts in range(t0 + 1080, t0 + 1090):
            rows_a.append(_vrow(ts, "VA", "chB"))
        _send_rows(app, "devA", "hh1", rows_a, "va")

        # Viewer B (same household hh1): chB for 70s -> hh1 reaches chB via viewer B
        rows_b = [_vrow(t0 + 1000 + i, "VB", "chB") for i in range(70)]
        _send_rows(app, "devB", "hh1", rows_b, "vb")

        # Viewer C (hh2): chA 30s, gap 20s absent (>10s), then chB -> NOT a direct switch, starts new bout
        rows_c = [_vrow(t0 + 2000 + i, "VC", "chA") for i in range(30)] + [_vrow(t0 + 2050 + i, "VC", "chB") for i in range(30)]
        _send_rows(app, "devC", "hh2", rows_c, "vc")

        am = app.analytics.audience_metrics(from_ts=t0, to_ts=t0 + 3600, reach_min_s=60)
        cm = {r["channel_key"]: r for r in am["channels"]}
        assert "chA" in cm and "chB" in cm

        # chA reach: VA (78s) yes, VC (30s) no -> reach_viewers = 1; reach_households = 1 (hh1)
        assert cm["chA"]["reach_viewers"] == 1
        assert cm["chA"]["reach_households"] == 1
        assert cm["chA"]["reach_hh_pct"] is None or 0 <= cm["chA"]["reach_hh_pct"] <= 100

        # chA average stay: VA has ONE 78s bout (unlocked 2s bridged and NOT counted into bout seconds!), VC has 30s bout
        # -> bouts [78, 30] -> mean 54s = 0.9 min
        assert cm["chA"]["avg_stay_min"] == pytest.approx(0.9, abs=0.01)

        # Switch flows: VA switched chA->chB (1); VC gap >10s not counted
        assert cm["chA"]["switch_out"] == 1 and cm["chA"]["switch_in"] == 0
        assert cm["chB"]["switch_in"] == 1 and cm["chB"]["switch_out"] == 0
        assert cm["chB"]["net_switch"] == 1
        assert am["summary"]["total_switches"] == 1
        assert am["flows_top"][0]["from_key"] == "chA" and am["flows_top"][0]["to_key"] == "chB" and am["flows_top"][0]["count"] == 1

        # chB reach_viewers: VA on chB only 10s (<60) -> 0; VB on chB 70s -> 1 => total 1 viewer; hh_reach: hh1 via VB = 1
        assert cm["chB"]["reach_viewers"] == 1
        assert cm["chB"]["reach_households"] == 1
        # chB raw viewers = VA(10s) + VB(70s) + VC(30s) = 3 viewers, person_s = 110s -> ATV = 110/60/3 = 0.61 min
        assert cm["chB"]["raw_viewers"] == 3
        assert cm["chB"]["atv_minutes"] == pytest.approx(round(110 / 60.0 / 3.0, 2), abs=0.001)

        # Overall household reach: hh1 (VA/VB >=60s) and hh2? hh2 only 30s+30s on separate channels but any-TV total present = 60s -> >=60 => 2 households
        assert am["summary"]["raw_reach_households"] == 2
        assert 0 <= (am["summary"]["raw_reach_hh_pct"] or 0) <= 100
    finally:
        app.close()
        srv.server_close()


def test_universe_settings_guard_and_population_rating(tmp_path: Path):
    srv, _ = _mk_app(tmp_path)
    app = srv.app
    try:
        def _hh(conn):
            conn.execute(
                "INSERT INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                ("hh1", "H1", "北京", "", json.dumps(["a", "b", "c"]), 1, 1),
            )
            conn.execute(
                "INSERT INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                ("hh2", "H2", "上海", "", json.dumps(["x", "y"]), 1, 1),
            )
            return True
        app._submit_write(_hh)
        st0 = app.analytics.get_analytics_settings()
        assert st0["panel_members_population"] == 5 and st0["effective_population"] == 5 and st0["population_source"] == "household_members"

        t0 = ((int(time.time()) - 3600) // 60) * 60
        # 2 viewers on chA for 120s -> avg concurrent over 120s = 2 (full window covered 2 minutes -> avg_p = 2)
        for d in ("d1", "d2"):
            _send_rows(app, d, "hh1", [_vrow(t0 + 60 + i, "V1", "chA") for i in range(120)], d)
        am0 = app.analytics.audience_metrics(from_ts=t0 + 60, to_ts=t0 + 180, reach_min_s=60)
        assert am0["channels"][0]["rating_pop_pct"] == 40.0  # 2 people / 5 panel members = 40%
        # Population reach% guarded unless explicit custom universe set
        assert am0["channels"][0]["reach_rate_pct"] is None
        assert am0["summary"]["raw_reach_rate_pct"] is None

        st1 = app.analytics.update_analytics_settings(universe_population=1000, reach_min_s=30)
        assert st1["population_source"] == "custom_universe" and st1["reach_min_s"] == 30
        am1 = app.analytics.audience_metrics(from_ts=t0 + 60, to_ts=t0 + 180)
        assert am1["channels"][0]["rating_pop_pct"] == 0.2  # 2 / 1000
        assert am1["channels"][0]["reach_rate_pct"] is not None

        with pytest.raises(ValueError):
            app.analytics.update_analytics_settings(universe_population=-1)
        with pytest.raises(ValueError):
            app.analytics.update_analytics_settings(reach_min_s=0)
        with pytest.raises(ValueError):
            app.analytics.update_analytics_settings(reach_min_s=99999)
    finally:
        app.close()
        srv.server_close()


def test_ad_program_attention_and_legacy_migration(tmp_path: Path):
    srv, _ = _mk_app(tmp_path)
    app = srv.app
    try:
        t0 = ((int(time.time()) - 3600) // 60) * 60
        rows = []
        # 10 ad seconds: 2 gaze tv, 8 phone -> ad attention 20%
        for i in range(10):
            rows.append(_vrow(t0 + i, "V1", "chA", ct="ad", gaze="tv" if i < 2 else "phone"))
        # 10 program seconds: 7 gaze tv, 3 phone -> program attention 70%
        for i in range(10, 20):
            rows.append(_vrow(t0 + i, "V1", "chA", ct="program", gaze="tv" if i < 17 else "phone"))
        _send_rows(app, "devAd", "hhAd", rows, "admix")
        app.analytics.refresh_rollups(force=True)

        with app._db(write=False) as c:
            r = c.execute("SELECT SUM(ad_person_s), SUM(prog_person_s), SUM(ad_gaze_tv_person_s), SUM(prog_gaze_tv_person_s) FROM rollup_minute_channel").fetchone()
            assert int(r[0]) == 10 and int(r[1]) == 10 and int(r[2]) == 2 and int(r[3]) == 7

        am = app.analytics.audience_metrics(from_ts=t0, to_ts=t0 + 60)
        ch = am["channels"][0]
        assert ch["ad_attention_pct"] == 20.0 and ch["prog_attention_pct"] == 70.0 and ch["prog_minus_ad_pp"] == 50.0

        # Simulate legacy DB missing the 4 new columns -> reopen via create_server and verify migration
        app.close()
        srv.server_close()

        # Use raw sqlite3 to avoid writer queue after close
        import sqlite3
        rawc = sqlite3.connect(str(app.db_path), isolation_level=None)
        rawc.execute("PRAGMA journal_mode=WAL")
        with rawc:
            # inline DDL outside executemany transaction helper
            rawc.execute("ALTER TABLE rollup_minute_channel RENAME TO rmc_new")
            rawc.execute(
                "CREATE TABLE rollup_minute_channel (minute_ts INTEGER NOT NULL, channel_key TEXT NOT NULL, "
                "viewer_person_s INTEGER NOT NULL DEFAULT 0, facing_person_s INTEGER NOT NULL DEFAULT 0, "
                "gaze_tv_person_s INTEGER NOT NULL DEFAULT 0, phone_gaze_person_s INTEGER NOT NULL DEFAULT 0, "
                "dist_sum REAL NOT NULL DEFAULT 0, dist_cnt INTEGER NOT NULL DEFAULT 0, "
                "p_sit INTEGER NOT NULL DEFAULT 0, p_stand INTEGER NOT NULL DEFAULT 0, p_lie INTEGER NOT NULL DEFAULT 0, "
                "p_post_other INTEGER NOT NULL DEFAULT 0, e_happy INTEGER NOT NULL DEFAULT 0, e_neutral INTEGER NOT NULL DEFAULT 0, "
                "e_surp INTEGER NOT NULL DEFAULT 0, e_sad INTEGER NOT NULL DEFAULT 0, e_frown INTEGER NOT NULL DEFAULT 0, "
                "e_expr_other INTEGER NOT NULL DEFAULT 0, viewers_distinct INTEGER NOT NULL DEFAULT 0, "
                "household_cnt INTEGER NOT NULL DEFAULT 0, device_cnt INTEGER NOT NULL DEFAULT 0, peak_concurrent REAL NOT NULL DEFAULT 0, "
                "PRIMARY KEY (minute_ts, channel_key))"
            )
            rawc.execute("INSERT INTO rollup_minute_channel SELECT minute_ts,channel_key,viewer_person_s,facing_person_s,gaze_tv_person_s,phone_gaze_person_s,dist_sum,dist_cnt,p_sit,p_stand,p_lie,p_post_other,e_happy,e_neutral,e_surp,e_sad,e_frown,e_expr_other,viewers_distinct,household_cnt,device_cnt,peak_concurrent FROM rmc_new")
            rawc.execute("DROP TABLE rmc_new")
        rawc.close()

        srv2, _ = _mk_app(tmp_path)
        app2 = srv2.app
        try:
            with app2._db(write=False) as c:
                cols = {r[1] for r in c.execute("PRAGMA table_info(rollup_minute_channel)").fetchall()}
                assert {"ad_person_s", "prog_person_s", "ad_gaze_tv_person_s", "prog_gaze_tv_person_s"} <= cols
            app2.analytics.refresh_rollups(force=True)
            am2 = app2.analytics.audience_metrics(from_ts=t0, to_ts=t0 + 60)
            assert am2["channels"][0]["ad_attention_pct"] == 20.0 and am2["channels"][0]["prog_attention_pct"] == 70.0
        finally:
            app2.close()
            srv2.server_close()
    finally:
        if not app._closed:
            app.close()
        srv.server_close()


def test_mock_global_dashboard_datasets_and_physical_bounds(tmp_path: Path):
    srv, _ = _mk_app(tmp_path, mock=True)
    app = srv.app
    try:
        sim = MockFleetSimulator(app, households=16, devices=24, hours=24, seed=99, live=False)
        app._mock_sim = sim
        t0 = time.time()
        sim.start()
        assert time.time() - t0 < 30.0

        with app._db(write=False) as c:
            cities = {r[0] for r in c.execute("SELECT DISTINCT location FROM households").fetchall()}
            ad_rows = c.execute("SELECT COUNT(*) FROM fact_viewer_second WHERE present=1 AND content_type='ad'").fetchone()[0]
            ad_rb = c.execute("SELECT COALESCE(SUM(ad_person_s),0) FROM rollup_minute_channel").fetchone()[0]
        assert len(cities) >= 4 and "MOCK-示例城市" not in cities
        assert ad_rows > 0 and ad_rb > 0

        tr = app.analytics.trends(hours=24)
        assert tr["yesterday"]["available"] is True and len(tr["series"]) >= 5
        assert 0 <= tr["summary"]["peak_total_people"] <= 24 * 4

        am = app.analytics.audience_metrics(hours=24)
        assert am["settings"]["population_source"] == "household_members" and am["settings"]["effective_population"] > 0
        for ch in am["channels"]:
            if ch["share_pct"] is not None:
                assert 0 <= ch["share_pct"] <= 100
            if ch["reach_hh_pct"] is not None:
                assert 0 <= ch["reach_hh_pct"] <= 100
            if ch["rating_terminal_pct"] is not None:
                assert 0 <= ch["rating_terminal_pct"] <= 100
        assert am["summary"]["ad_attention_pct"] < am["summary"]["prog_attention_pct"]
        assert am["reach_curve"]["available"] and len(am["reach_curve"]["points"]) >= 3

        rg = app.analytics.regions_breakdown(hours=24)
        assert rg["available"] and len(rg["regions"]) >= 1
        known_cities = set(cities)
        for r in rg["regions"]:
            assert r["region"] in known_cities and r["avg_people"] >= 0
        assert abs(sum(r["share_of_present_pct"] for r in rg["regions"]) - 100.0) < 0.2

        for kind in ("trends", "tam_metrics", "flow", "regions"):
            raw = app.analytics.export_csv(kind, hours=24)
            assert raw.startswith(b"\xef\xbb\xbf")
            parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
            assert len(parsed) >= 2
    finally:
        app.close()
        srv.server_close()


def test_new_endpoints_auth_validation_and_page_markers(tmp_path: Path):
    srv, base = _mk_app(tmp_path)
    app = srv.app
    try:
        for ep in ("/api/admin/analytics/trends", "/api/admin/analytics/audience-metrics", "/api/admin/analytics/regions", "/api/admin/analytics/settings"):
            assert _http("GET", base + ep, token=None)[0] == 401
            st, body = _http("GET", base + ep, token=ADMIN)
            assert st == 200 and body["ok"] is True

        assert _http("POST", base + "/api/admin/analytics/settings", token=None, body={"universe_population": 100})[0] == 401
        assert _http("POST", base + "/api/admin/analytics/settings", token=ADMIN, body={"universe_population": -5})[0] == 400
        assert _http("POST", base + "/api/admin/analytics/settings", token=ADMIN, body={"reach_min_s": "abc"})[0] == 400
        st_ok, ok_body = _http("POST", base + "/api/admin/analytics/settings", token=ADMIN, body={"universe_population": 2000, "reach_min_s": 120})
        assert st_ok == 200 and ok_body["effective_population"] == 2000 and ok_body["reach_min_s"] == 120

        st_p, html_b = _http("GET", base + "/analytics", token=None)
        assert st_p == 200
        txt = html_b.decode("utf-8")
        assert "各频道观看人数历史趋势" in txt and "单台独立视图" in txt and "收视洞察大屏" in txt and "累计有效到达曲线" in txt

        for kind in ("trends", "tam_metrics", "flow", "regions"):
            st_c, raw = _http("GET", base + f"/api/admin/analytics/export.csv?kind={kind}&hours=24", token=ADMIN)
            assert st_c == 200 and isinstance(raw, bytes) and raw.startswith(b"\xef\xbb\xbf")
        assert _http("GET", base + "/api/admin/analytics/export.csv?kind=bad_kind", token=ADMIN)[0] == 400
    finally:
        app.close()
        srv.server_close()
