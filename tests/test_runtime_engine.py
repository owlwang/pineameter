from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import urllib.request

import pytest

from board.src.agent_tools import ToolContext, run_http_tool_agent
from board.src.config import deep_merge, load_settings
from board.src.screen_ui import layout_for_screen, translate_label, wrap_text_lines, GAZE_ZH
from board.src.vision_front import SimplePersonTracker, iou_xywh, map_box_from_model, eye_points4_from_flat
from board.src.app_main import FakeAudioAdapter, FakeVisionAdapter, run_board_runtime


def test_tracker_stable_ids_and_expiry():
    tr = SimplePersonTracker(iou_match_th=0.25, expire_ms=1500, max_tracks=4, hold_gap_ms=600)
    out1 = tr.update([(10, 10, 100, 200, 0.9), (300, 20, 90, 180, 0.8)], now_ms=1000)
    assert [t["vid"] for t in out1] == ["V1", "V2"]
    out2 = tr.update([(15, 12, 100, 200, 0.9), (305, 22, 90, 180, 0.8)], now_ms=1200)
    assert [t["vid"] for t in out2] == ["V1", "V2"]
    # 500ms after last seen (<=600 hold_gap) -> both still held
    out_held = tr.update([], now_ms=1700)
    assert [t["vid"] for t in out_held] == ["V1", "V2"]
    # 800ms after last seen (>600 hold_gap but <1500 expire) -> not currently returned, history kept
    out3 = tr.update([], now_ms=2000)
    assert out3 == []
    # Reappear at 2200ms (within expire) -> same V1 identity recovered
    out4 = tr.update([(14, 10, 100, 200, 0.9)], now_ms=2200)
    assert [t["vid"] for t in out4] == ["V1"]
    # Beyond expire -> cleared
    out5 = tr.update([], now_ms=5000)
    assert out5 == []


def test_box_mapping_and_eye_points_clamp():
    bx, by, bw, bh = map_box_from_model((10, 20, 100, 50), 640, 480, 1280, 720)
    assert (bx, by, bw, bh) == (20, 30, 200, 75)
    # Clamp out-of-bounds
    bx2, by2, bw2, bh2 = map_box_from_model((-50, 460, 700, 100), 640, 480, 1280, 720)
    assert bx2 == 0 and bw2 > 0 and bx2 + bw2 <= 1280 and by2 + bh2 <= 720
    pts = eye_points4_from_flat([100, 50, 120, 52, 999], 2.0, 1.5)
    assert pts == [200, 75, 240, 78]
    assert eye_points4_from_flat([1, 2], 1, 1) is None
    assert iou_xywh((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)


def test_screen_layout_non_overlap_landscape_and_portrait():
    for sw, sh in [(640, 480), (480, 640), (320, 240)]:
        lay = layout_for_screen(sw, sh)
        rects = [lay["exit_rect"]] + [b["rect"] for b in lay["buttons"]]
        for x, y, w, h in rects:
            assert x >= 0 and y >= 0 and w > 0 and h > 0
            assert x + w <= sw and y + h <= sh
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                ax, ay, aw, ah = rects[i]
                bx, by, bw, bh = rects[j]
                overlap_x = min(ax + aw, bx + bw) - max(ax, bx)
                overlap_y = min(ay + ah, by + bh) - max(ay, by)
                assert not (overlap_x > 0 and overlap_y > 0), f"overlap in {sw}x{sh} between {i} and {j}"


def test_wrap_and_labels():
    lines = wrap_text_lines("这是一段需要换行显示的 MiniCPM5 中文回答文字，用来验证长度截断。", max_chars=12, max_lines=3)
    assert 1 <= len(lines) <= 3
    assert translate_label("phone", GAZE_ZH) == "看手机"


def test_http_tool_agent_executes_real_tools(monkeypatch):
    calls = {"sampling": [], "exports": []}
    ctx = ToolContext(
        live_status_fn=lambda: {"viewers": []},
        recent_ads_fn=lambda n: [],
        ad_detail_fn=lambda a: {},
        compare_ads_fn=lambda m, c: {},
        build_report_fn=lambda m: {},
        set_sampling_fn=lambda p: calls["sampling"].append(p) or {"ok": True, "profile": p},
        export_fn=lambda s: calls["exports"].append(s) or {"ok": True, "scope": s},
    )

    def fake_transport(url, body, headers, timeout):
        payload = json.loads(body.decode("utf-8"))
        # If tool messages exist, return final answer
        if any(m.get("role") == "tool" for m in payload["messages"]):
            resp = {"choices": [{"message": {"role": "assistant", "content": "已切换档位并导出 CSV。"}}]}
        else:
            resp = {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "t1", "type": "function", "function": {"name": "control_sampling", "arguments": '{"profile":"ad_focus"}'}},
                                {"id": "t2", "type": "function", "function": {"name": "export_report", "arguments": '{"scope":"viewer_seconds"}'}},
                            ],
                        }
                    }
                ]
            }
        return 200, json.dumps(resp).encode("utf-8")

    res = run_http_tool_agent(
        "切到广告重点档并导出",
        ctx=ctx,
        base_url="https://api.modelbest.cn/v1",
        model="MiniCPM5-2B",
        api_key="fake-key-12345",
        transport=fake_transport,
    )
    assert calls["sampling"] == ["ad_focus"]
    assert calls["exports"] == ["viewer_seconds"]
    assert res["tool_names"] == ["control_sampling", "export_report"]
    assert "已切换" in res["text"]


def test_end_to_end_runtime_vlm_to_sqlite_and_clean_release(tmp_path, monkeypatch):
    import board.src.app_main as am
    import board.src.contact_sheet as cs

    # Mock MAP key present so VLM enabled, monkeypatch JPEG composer (no maix on Mac)
    monkeypatch.setattr(am, "load_map_personal_key", lambda: "sk-" + "fake-personal-key-12345678")
    monkeypatch.setattr(cs, "compose_contact_sheet_jpeg", lambda frame, people, face_crops, quality=80: b"\xff\xd8fake_jpeg_bytes\xff\xd9")

    vlm_calls = {"n": 0}

    def fake_vlm_transport(url, body, headers, timeout):
        vlm_calls["n"] += 1
        assert "Authorization" in headers
        payload = json.loads(body.decode("utf-8"))
        assert payload["stream"] is False
        resp = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"viewers": [{"id": "V1", "gaze_target": "phone", "posture": "sitting", "activity": "using_phone", "expression": "happy", "confidence": 0.95}]},
                            ensure_ascii=False,
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40},
        }
        return 200, json.dumps(resp).encode("utf-8")

    settings = deep_merge(
        load_settings(),
        {
            "vlm": {"interval_program_s": 0.6, "interval_ad_s": 0.5},
            "fusion": {"non_tv_hysteresis_bins": 1},
            "sampling": {"dwell_before_vlm_s": 0.2, "interval_normal_s": 0.8},
        },
    )

    vision = FakeVisionAdapter()
    audio = FakeAudioAdapter()
    busy_file = tmp_path / "busy"

    summary = run_board_runtime(
        settings,
        vision=vision,
        audio=audio,
        screen=None,
        db_path=tmp_path / "data" / "ratings.db",
        live_state_path=tmp_path / "run" / "live_state.json",
        busy_path=busy_file,
        run_seconds=3.0,
        disable_cloud=False,
        use_web=True,
        web_port=0,
        transport=fake_vlm_transport,
    )

    assert summary["exit_reason"] == "run_seconds_done"
    assert summary["vlm_calls"] >= 1 and summary["vlm_ok"] >= 1, summary
    assert summary["audio_samples"] > 0 and summary["frames_read"] > 5
    assert vision.closed and audio.closed, "vision/audio must be closed after run"
    assert not busy_file.exists(), "busy file must be cleaned on exit"
    assert Path(summary["live_state_path"]).is_file()

    # Verify MiniCPM-V semantic JSON actually landed in SQLite viewer_seconds
    conn = sqlite3.connect(summary["db_path"])
    try:
        gazes = [r[0] for r in conn.execute("SELECT DISTINCT gaze_target FROM viewer_seconds")]
        audits = list(conn.execute("SELECT ok, model_id FROM model_calls_audit"))
    finally:
        conn.close()
    assert "phone" in gazes, f"expected VLM phone gaze persisted, got {gazes}"
    assert len(audits) >= 1 and any(r[0] == 1 for r in audits)


def test_normalize_keypoints_rel_hip_anchor_isotropic_and_invalid_none():
    from board.src.vision_front import normalize_keypoints_rel

    pts = [0.0] * 34
    for i in range(17):
        pts[2 * i] = 220.0
        pts[2 * i + 1] = 120.0
    pts[22], pts[23] = 200.0, 200.0  # left hip
    pts[24], pts[25] = 240.0, 200.0  # right hip
    # Make knee 13 invalid (-1)
    pts[26], pts[27] = -1.0, -1.0
    out = normalize_keypoints_rel(pts, 640, 480, 1280, 960, (200, 100, 200, 400))
    assert out is not None and len(out) == 17
    assert out[13] is None, "invalid negative point must be None, never [0,0]"
    assert abs(out[11][0] + out[12][0]) < 1e-6 and abs(out[11][1] + out[12][1]) < 1e-6
    assert out[0][0] == 0.0 and out[0][1] == -0.4

    # Pair-list format & all-invalid returns None
    pairs = [(220.0, 200.0)] * 17
    out2 = normalize_keypoints_rel(pairs, 640, 480, 1280, 960, (200, 100, 200, 400))
    assert out2 is not None and all(p == [0.0, 0.0] for p in out2)
    assert normalize_keypoints_rel([-1.0] * 34, 640, 480, 640, 480, (0, 0, 10, 10)) is None
    assert normalize_keypoints_rel([1, 2, 3], 640, 480, 640, 480, (0, 0, 10, 10)) is None




def test_sigint_sigterm_flag_graceful_exit_code_path(tmp_path, monkeypatch):
    import threading, time, signal
    import board.src.app_main as am

    am.reset_external_stop()
    settings = load_settings()
    # Install signal handler & simulate external signal mid-run from another thread after 0.8s
    am.install_sigterm_handler()

    def fire_signal():
        time.sleep(0.8)
        os.kill(os.getpid(), signal.SIGTERM)

    import os
    th = threading.Thread(target=fire_signal, daemon=True)
    th.start()

    try:
        summary = run_board_runtime(
            settings,
            vision=FakeVisionAdapter(),
            audio=FakeAudioAdapter(),
            screen=None,
            db_path=tmp_path / "data" / "r.db",
            live_state_path=tmp_path / "run" / "live.json",
            busy_path=tmp_path / "run" / "busy",
            run_seconds=10.0,
            disable_cloud=True,
            use_web=False,
        )
    finally:
        am.reset_external_stop()
    th.join(timeout=2)

    assert summary["exit_reason"] == "signal_stop", summary["exit_reason"]
    assert summary["wall_elapsed_s"] < 5.0
    assert Path(summary["live_state_path"]).parent.exists()
    assert not (tmp_path / "run" / "busy").exists()


def test_systemexit_zero_from_maix_signal_handler_still_saves_summary(tmp_path):
    import json
    import board.src.app_main as am

    class LeaveVision(FakeVisionAdapter):
        def detect_scene(self, frame, now_wall_ms, max_people_for_sheet=4):
            if getattr(self, "count", 0) > 8:
                raise SystemExit(0)
            self.count = getattr(self, "count", 0) + 1
            return super().detect_scene(frame, now_wall_ms, max_people_for_sheet)

    v = LeaveVision()
    a = FakeAudioAdapter()
    st = load_settings()
    st["sampling"]["interval_normal_s"] = 1.0  # explicit 1 Hz cadence for signal-branch test
    summary = run_board_runtime(
        st,
        vision=v,
        audio=a,
        screen=None,
        db_path=tmp_path / "d" / "r.db",
        live_state_path=tmp_path / "r" / "live.json",
        busy_path=tmp_path / "r" / "busy",
        run_seconds=12.0,
        disable_cloud=True,
        use_web=False,
    )
    assert summary["exit_reason"] == "signal_exit_0", summary
    assert v.closed and a.closed and not (tmp_path / "r" / "busy").exists()


def test_busy_guard_clears_stale_cross_boot_dead_pid_and_pid_reuse(tmp_path, monkeypatch):
    import time as _t
    import board.src.app_main as am
    from board.src.http_util import Notice

    now = _t.time()
    boot_epoch = now - 600.0  # booted 10 minutes ago
    monkeypatch.setattr(am, "_system_boot_epoch", lambda: boot_epoch)
    proc = tmp_path / "proc"
    proc.mkdir()
    bp = tmp_path / "run" / "busy"
    bp.parent.mkdir()

    # Case 1: cross-boot leftover busy file (mtime before boot), even if PID looks numeric
    bp.write_text("117730")
    old_t = boot_epoch - 3600
    import os as _os
    _os.utime(bp, (old_t, old_t))
    with am.BusyGuard(bp, proc_root=proc):
        assert bp.read_text() == str(_os.getpid())
    assert not bp.exists()

    # Case 2: current-boot busy file with DEAD pid -> cleared
    bp.write_text("424242")
    import os as _os2
    _os2.utime(bp, (now - 30, now - 30))
    with am.BusyGuard(bp, proc_root=proc):
        assert bp.exists()
    assert not bp.exists()

    # Case 3: current-boot busy with LIVE pid -> respected (Notice raised), file NOT deleted
    live_pid = 999
    pdir = proc / str(live_pid)
    pdir.mkdir(parents=True)
    # /proc/<pid>/stat: state is field 3, starttime is field 22 -> index 19 after ')'
    rest_fields = ["S"] + ["0"] * 40
    rest_fields[19] = "1000"  # 1000 jiffies after boot -> started long after busy mtime? We'll set busy mtime BEFORE proc start for reuse case first
    (pdir / "stat").write_text(f"{live_pid} (python3) " + " ".join(rest_fields))
    # Subcase 3a: PID reused (busy written at boot+2s, process started at boot+10s -> proc_start - mtime = 8s > 5s)
    bp.write_text(str(live_pid))
    mt = boot_epoch + 2.0
    import os as _os3
    _os3.utime(bp, (mt, mt))
    with am.BusyGuard(bp, proc_root=proc):
        assert bp.exists()
    assert not bp.exists()

    # Subcase 3b: genuinely live process holding busy (started BEFORE busy mtime) -> raises Notice, keeps file
    rest_fields[19] = "100"  # boot + 1s
    (pdir / "stat").write_text(f"{live_pid} (python3) " + " ".join(rest_fields))
    bp.write_text(str(live_pid))
    mt2 = boot_epoch + 30.0
    _os3.utime(bp, (mt2, mt2))
    with pytest.raises(Notice):
        with am.BusyGuard(bp, proc_root=proc):
            pass
    assert bp.read_text() == str(live_pid)

    # Case 4: garbage non-numeric busy older than 10s -> cleared; fresh (<10s) -> respected
    bp.write_text("junk")
    _os3.utime(bp, (now - 60, now - 60))
    with am.BusyGuard(bp, proc_root=proc):
        pass
    assert not bp.exists()


import pytest  # noqa: E402 (used in test above)



def test_live_viewers_never_ghosts_stale_people_box(tmp_path):
    from board.src.app_main import RuntimeEngine
    s = load_settings()
    eng = RuntimeEngine(s, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
                        db_path=tmp_path / "d" / "r.db", live_state_path=tmp_path / "l.json",
                        busy_path=None, disable_cloud=True, use_web=False)
    # Simulate stale people list containing V1 but geom_samples says V1 not present (chair/clothes false track)
    eng.people = [{"id": "V1", "box": (100, 100, 80, 160), "score": 0.4}]
    class _G:
        viewer_key = "V1"
        present = False
    eng.geom_samples = [_G()]
    eng.last_closed_rows = {"V1": {"viewer_key": "V1", "present": False, "gaze_target": "unclear"}}
    live = eng._live_viewers_locked()
    assert len(live) == 1 and live[0]["present"] is False

    # When geometry confirms present, it shows present=True
    class _G2:
        viewer_key = "V1"
        present = True
    eng.geom_samples = [_G2()]
    live2 = eng._live_viewers_locked()
    assert live2[0]["present"] is True
