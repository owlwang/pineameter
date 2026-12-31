from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

from board.src.app_main import EmbeddedWebServer
from board.src.storage import Storage

ROOT = Path(__file__).resolve().parents[1]


def _seed_db(db_path: Path) -> Storage:
    st = Storage(db_path)
    st.insert_session("sess_old", 1_700_000_000_000)
    st.insert_session("sess_live", 1_700_000_100_000)
    rows_old = []
    rows_live = []
    extras_live = []
    for sec in range(10):
        ts = 1_700_000_100 + sec
        rows_live.append({
            "ts_sec": ts, "viewer_key": "V1", "present": 1,
            "posture": "sitting" if sec < 5 else "standing",
            "facing_tv": 1 if sec % 2 == 0 else 0,
            "gaze_target": "tv" if sec % 2 == 0 else "person",
            "expression": "neutral" if sec % 3 else "happy",
            "channel_id": "ch_cctv1", "audio_state": "CHANNEL_LOCKED_PROGRAM",
        })
        extras_live.append({
            "ts_sec": ts, "viewer_key": "V1",
            "distance_m": 1.5 + sec * 0.1, "sound_activity": "人声活动",
        })
        if sec < 3:
            rows_live.append({
                "ts_sec": ts, "viewer_key": "V2", "present": 1,
                "posture": "sitting", "facing_tv": 1, "gaze_target": "tv",
                "expression": "happy", "channel_id": "ch_cctv1", "audio_state": "CHANNEL_LOCKED_PROGRAM",
            })
    rows_old.append({
        "ts_sec": 1_700_000_000, "viewer_key": "V1", "present": 1,
        "posture": "sitting", "facing_tv": 1, "gaze_target": "tv",
        "expression": "neutral", "channel_id": None, "audio_state": "SILENT",
    })
    st.upsert_viewer_seconds(rows_old, session_id="sess_old")
    st.upsert_viewer_seconds(rows_live, session_id="sess_live")
    st.upsert_viewer_extra(extras_live, session_id="sess_live")
    st.upsert_segments([
        {"segment_id": "seg1", "session_id": "sess_live", "channel_id": "ch_cctv1", "channel_name": "CCTV1",
         "start_ts_ms": 1_700_000_100_000, "end_ts_ms": 1_700_000_110_000, "content_type": "program"},
    ], session_id="sess_live")
    return st


def test_storage_replay_sessions_and_frames(tmp_path):
    st = _seed_db(tmp_path / "r.db")
    try:
        sessions = st.replay_sessions(limit=10)
        assert len(sessions) == 2
        assert sessions[0]["session_id"] == "sess_live"  # newest first
        s_map = {s["session_id"]: s for s in sessions}
        assert s_map["sess_live"]["seconds"] == 10 and s_map["sess_live"]["rows"] == 13

        res = st.replay_session_rows("sess_live", limit=100)
        assert res["ok"] is True and res["count"] == 10 and res["truncated"] is False
        frames = res["seconds"]
        assert frames[0]["channel"] == "CCTV1"
        assert frames[0]["present"] == 2 and frames[0]["facing"] == 2  # V1 + V2 both facing at sec 0
        assert frames[3]["present"] == 1 and frames[3]["facing"] == 0  # V2 left, only V1 at sec 3 (facing=0)
        assert frames[5]["viewers"][0]["posture"] == "standing"
        assert frames[0]["avg_dist"] == 1.5

        lim_res = st.replay_session_rows("sess_live", limit=4)
        assert lim_res["count"] == 4 and lim_res["truncated"] is True
        bad = st.replay_session_rows("", limit=10)
        assert bad["ok"] is False
    finally:
        st.close()


def test_embedded_web_server_replay_endpoint_and_auth():
    calls = []

    def replay_fn(q):
        calls.append(dict(q))
        if q.get("mode") == "sessions":
            return {"ok": True, "sessions": [{"session_id": "s1"}]}
        return {"ok": True, "session_id": q.get("session_id"), "limit": q.get("limit")}

    srv = EmbeddedWebServer("127.0.0.1", 0, lambda: {}, auth_token="tok_replay_test_123456", replay_fn=replay_fn)
    srv.start()
    try:
        port = srv.actual_port or srv.httpd.server_address[1]
        # Without token -> 401
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/replay?mode=sessions")
        r = conn.getresponse()
        r.read()
        assert r.status == 401
        conn.close()

        # With token -> query params forwarded
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/replay?mode=data&session_id=sess_a&limit=50", headers={"Authorization": "Bearer tok_replay_test_123456"})
        r = conn.getresponse()
        body = json.loads(r.read().decode("utf-8"))
        assert r.status == 200 and body["session_id"] == "sess_a" and body["limit"] == "50"
        conn.close()
    finally:
        srv.httpd.shutdown()
        srv.httpd.server_close()

    # Default None replay_fn -> 503 (no crash)
    srv2 = EmbeddedWebServer("127.0.0.1", 0, lambda: {})
    srv2.start()
    try:
        port2 = srv2.actual_port or srv2.httpd.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port2, timeout=5)
        conn.request("GET", "/api/replay?mode=sessions")
        r = conn.getresponse()
        r.read()
        assert r.status == 503
        conn.close()
    finally:
        srv2.httpd.shutdown()
        srv2.httpd.server_close()


def test_host_proxy_allowlist_and_query_forwarding_and_html_tab():
    from scripts import host_control

    assert "/api/replay" in host_control.BOARD_GET_ALLOWLIST
    captured = {}

    class FakeMgr:
        def _http_json(self, method, path, body=None, timeout=6.0):
            captured["method"] = method
            captured["path"] = path
            return 200, b'{"ok": true, "seconds": []}'

    handler_cls = host_control.HostHandler
    inst = object.__new__(handler_cls)
    inst.manager = FakeMgr()
    inst.path = "/api/replay?mode=data&session_id=sess_x&limit=100"
    sent = {}

    def fake_send(code, body, ctype):
        sent["code"] = code
        sent["body"] = body

    inst._send = fake_send
    inst._auth_ok = lambda: True
    inst._json = lambda obj, code=200: sent.update({"json": obj, "code": code})
    inst.do_GET()
    assert captured["path"] == "/api/replay?mode=data&session_id=sess_x&limit=100", captured

    html = (ROOT / "board" / "src" / "web_assets" / "index.html").read_text(encoding="utf-8")
    assert 'data-tab="replay"' in html and 'id="tab-replay"' in html
    assert "['monitor', 'enroll', 'registry', 'replay']" in html
    assert "drawReplayCanvases" in html and "compute_vlm_contribution" not in html.split("Historical session replay")[1][:200]
