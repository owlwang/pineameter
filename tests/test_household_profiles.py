from __future__ import annotations

import gzip
import json
import time
from pathlib import Path

import pytest

from server import center_server as cs
from server.analytics import UNLOCKED_KEY
from server.mock_mode import MockFleetSimulator

ADMIN = "hh-profile-admin-token-0123456789"
VALID_POSTURES = {"sitting", "standing", "lying", "unclear"}
VALID_EXPR = {"neutral", "happy", "surprised", "sad", "frown", "unclear"}


@pytest.fixture
def app(tmp_path: Path):
    srv = cs.create_server("127.0.0.1", 0, tmp_path / "srv", ADMIN, archive_batches=False, group_commit_window_ms=2.0)
    yield srv.app
    srv.server_close()


def _seed_hhs(app: cs.CenterApp, specs: list[tuple[str, str]]) -> None:
    def _tx(conn):
        now = int(time.time() * 1000)
        for did, hid in specs:
            conn.execute(
                "INSERT OR IGNORE INTO households(id,name,location,note,members_json,created_at_ms,updated_at_ms) VALUES (?,?,?,?,?,?,?)",
                (hid, f"测试家庭-{hid}", "", "", "[]", now, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO devices(device_id,household_id,device_uid,secret_hash,app_version,firmware,created_at_ms,last_seen_ms) VALUES (?,?,?,?,?,?,?,?)",
                (did, hid, "UID-" + did, "h-" + did, "t", "t", now, now),
            )
        return True

    app._submit_write(_tx)


def _vs(ts: int, vk: str, ch: str | None, posture: str = "sitting", expr: str = "neutral", gaze: str = "tv", facing: int = 1, sess: str = "s1") -> dict:
    return {
        "session_id": sess, "ts_sec": int(ts), "viewer_key": vk, "present": 1,
        "posture": posture, "facing_tv": facing, "gaze_target": gaze, "expression": expr,
        "confidence": 0.9, "channel_id": ch, "content_type": "program", "distance_m": 2.4, "member_label": None,
    }


def _send(app: cs.CenterApp, did: str, hid: str, rows: list[dict], bid: str) -> dict:
    body = gzip.compress(json.dumps({"batch_id": bid, "device_id": did, "tables": {"viewer_seconds": rows}}).encode())
    return app.store_batch({"device_id": did, "household_id": hid}, body, "gzip")


def test_household_profiles_rules_filters_idempotency_and_genre(app: cs.CenterApp):
    _seed_hhs(app, [("dA", "hhA"), ("dB", "hhB")])
    now_s = int(time.time())
    base_min = ((now_s // 60) - 60) * 60  # 1 hour ago rounded to minute boundary

    # Household A: 120s sitting/neutral/tv on chNews + 20s standing/surprised/away on chNews
    rows_a = [_vs(base_min + i, "V1", "chNews", "sitting", "neutral", "tv", 1) for i in range(120)]
    # Use distinct timestamps for second batch on chNews with V2 (no overwrite of V1 rows!)
    rows_a2 = [_vs(base_min + 120 + i, "V2", "chNews", "standing", "surprised", "away", 0) for i in range(20)]

    # Household B: 100s lying/happy/phone on chDrama (all timestamps non-overlapping)
    rows_b = [_vs(base_min + i, "V1", "chDrama", "lying", "happy", "phone", 0) for i in range(100)]

    r1 = _send(app, "dA", "hhA", rows_a, "batch_hh_a1")
    assert r1["ok"]
    _send(app, "dA", "hhA", rows_a2, "batch_hh_a2")
    _send(app, "dB", "hhB", rows_b, "batch_hh_b1")

    # Duplicate batch_id retry -> idempotent
    _send(app, "dB", "hhB", rows_b, "batch_hh_b1")

    # Genre via uploaded playback_segments with genre field
    seg_body = gzip.compress(json.dumps({
        "batch_id": "batch_seg_genre_1", "device_id": "dB",
        "tables": {"playback_segments": [{
            "segment_id": "seg_g1", "session_id": "s1", "channel_id": "chDrama", "channel_name": "剧迷频道",
            "genre": "drama", "content_type": "program", "start_ts_ms": base_min * 1000, "end_ts_ms": (base_min + 600) * 1000,
        }]},
    }).encode())
    app.store_batch({"device_id": "dB", "household_id": "hhB"}, seg_body, "gzip")

    lst = app.analytics.households_list(hours=4, limit=50)
    assert lst["total"] == 2
    m = {s["household_id"]: s for s in lst["items"]}
    sa, sb = m["hhA"], m["hhB"]

    # Posture & expression shares exact
    assert sa["posture_pct"]["sitting"] == pytest.approx(120.0 / 140.0 * 100.0, abs=0.2)  # 120s sitting + 20s standing
    assert sb["posture_pct"]["lying"] == pytest.approx(100.0, abs=0.5)
    assert sb["expression_pct"]["happy"] == pytest.approx(100.0, abs=0.5)
    assert sb["phone_gaze_pct"] == pytest.approx(100.0, abs=0.5)
    assert sb["facing_tv_pct"] == pytest.approx(0.0, abs=0.5)

    # Tags rule-driven for hhB: lying, happy, phone
    assert "偏好躺卧观看" in sb["tags"]
    assert "观看情绪偏愉悦" in sb["tags"]
    assert "手机分心偏多" in sb["tags"]
    det_b = app.analytics.household_detail("hhB", hours=4)
    assert det_b["profile"]["tag_details"], "tag_details must explain rule basis"
    assert all(d["why"] and any(ch.isdigit() for ch in d["why"]) for d in det_b["profile"]["tag_details"])

    # Genre preference label mapped via channel_catalog genre
    assert det_b["profile"]["genre_prefs"][0]["label"] == "电视剧", det_b["profile"]["genre_prefs"]

    # Channel label learned from segments catalog
    assert det_b["profile"]["top_channel_label"] == "剧迷频道"

    # Filters: search, tag filter, sort
    q_res = app.analytics.households_list(hours=4, q="hhB")
    assert q_res["total"] == 1 and q_res["items"][0]["household_id"] == "hhB"
    t_res = app.analytics.households_list(hours=4, tag="偏好躺卧观看")
    assert t_res["total"] == 1 and t_res["items"][0]["household_id"] == "hhB"
    s_res = app.analytics.households_list(hours=4, sort="phone_high")
    assert s_res["items"][0]["household_id"] == "hhB"

    # Detail structure & daypart shares exact 100
    det_a = app.analytics.household_detail("hhA", hours=4)
    assert len(det_a["profile"]["hourly_curve"]) == 24
    assert abs(sum(d["pct"] for d in det_a["profile"]["dayparts"]) - 100.0) < 1e-6
    assert abs(sum(d["share_pct"] for d in det_a["all_channels"] if d["share_pct"] is not None) - 100.0) < 1e-6

    # Late arrival into household A updates aggregates without double counting existing rows
    new_a = [_vs(base_min + 300 + i, "V1", "chNews", "lying", "neutral", "tv", 1) for i in range(60)]
    _send(app, "dA", "hhA", new_a, "batch_hh_a_late")
    det_a2 = app.analytics.household_detail("hhA", hours=4)
    # hhA total person-seconds should now equal previous (120+20+60=200) vs previous 140
    assert det_a2["profile"]["viewer_hours"] == pytest.approx(200.0 / 3600.0, abs=0.02), det_a2["profile"]["viewer_hours"]

    with pytest.raises(ValueError):
        app.analytics.household_detail("does_not_exist_hh", hours=4)


def test_household_http_auth_and_pages(tmp_path: Path):
    import threading
    import urllib.error
    import urllib.request

    srv = cs.create_server("127.0.0.1", 0, tmp_path / "srv", ADMIN, archive_batches=False, group_commit_window_ms=2.0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    try:
        _seed_hhs(srv.app, [("d1", "h1")])
        _send(srv.app, "d1", "h1", [_vs(int(time.time()) - 120 + i, "V1", "ch1") for i in range(60)], "batch_http_hh1")

        def get(path, tok=ADMIN):
            h = {"X-Admin-Token": tok} if tok is not None else {}
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=h)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.read()

        assert get("/households", tok=None)[0] == 200
        assert "家庭用户画像" in get("/households", tok=None)[1].decode("utf-8")
        assert get("/api/admin/analytics/households", tok=None)[0] == 401
        assert get("/api/admin/analytics/households/detail?household_id=h1", tok=None)[0] == 401
        assert get("/api/admin/analytics/households?hours=4")[0] == 200
        st_d, b_d = get("/api/admin/analytics/households/detail?household_id=h1&hours=4")
        assert st_d == 200 and json.loads(b_d)["profile"]["household_id"] == "h1"
        # Missing household returns 400 (not 500) via ValueError mapping
        assert get("/api/admin/analytics/households/detail?household_id=unknown_999&hours=4")[0] == 400
        assert get("/api/admin/analytics/households/detail?hours=4")[0] == 400  # missing household_id
    finally:
        srv.shutdown()
        srv.server_close()


def test_mock_household_archetype_diversity(tmp_path: Path):
    srv = cs.create_server("127.0.0.1", 0, tmp_path / "mock", "m" * 32, mock_mode=True, archive_batches=False, group_commit_window_ms=2.0)
    try:
        app = srv.app
        sim = MockFleetSimulator(app, households=16, devices=16, hours=24, seed=42, live=False)
        sim.start()
        lst = app.analytics.households_list(hours=24, limit=100)
        assert lst["mock_mode"] is True and lst["total"] == 16

        tag_sets = {tuple(s["tags"]) for s in lst["items"]}
        top_chs = {s["top_channel_label"] for s in lst["items"]}
        top_genres = {s["genre_prefs"][0]["genre"] for s in lst["items"] if s["genre_prefs"]}

        assert len(tag_sets) >= 5, f"expected diverse archetype tag sets, got {len(tag_sets)}"
        assert len(top_chs) >= 4, f"expected varied preferred channels, got {top_chs}"
        assert len(top_genres) >= 4, f"expected varied genre preferences, got {top_genres}"

        for s in lst["items"]:
            assert 0.2 <= s["daily_active_hours"] <= 12.0
            assert 0.0 <= s["avg_people_when_active"] <= 5.0
            assert sum(s["posture_pct"].values()) == pytest.approx(100.0, abs=0.5)
            assert sum(s["expression_pct"].values()) == pytest.approx(100.0, abs=1.0)
        # Also check taxonomy in stored fact rows
        with app._db(write=False) as conn:
            post_vals = [r[0] for r in conn.execute("SELECT DISTINCT posture FROM fact_viewer_second").fetchall()]
            expr_vals = [r[0] for r in conn.execute("SELECT DISTINCT expression FROM fact_viewer_second").fetchall()]
        assert all(v in VALID_POSTURES for v in post_vals)
        assert all(v in VALID_EXPR for v in expr_vals)
    finally:
        srv.server_close()
