from __future__ import annotations

import json
from pathlib import Path

from scripts.window_report import compute_window_metrics, format_metrics_markdown
from scripts.ablation_replay import compare_vlm_ablation
from scripts.soak_monitor import summarize_samples, run_sampler
from board.src.config import load_settings
from board.src.app_main import run_board_runtime, FakeAudioAdapter, FakeVisionAdapter


def test_window_metrics_reuses_formal_formulas_and_renders_md():
    rows = []
    for ts in range(100, 110):
        rows.append({
            "ts_sec": ts, "viewer_key": "V1", "present": True,
            "gaze_target": "tv" if ts < 106 else "phone", "facing_tv": ts < 106,
            "posture": "sitting", "activity": "watching_tv" if ts < 106 else "using_phone",
            "expression": "neutral", "confidence": 0.9, "evidence_source": "vlm", "audio_state": "LOCAL_SOUND",
        })
    rep = compute_window_metrics(rows, 100_000, 110_000, label="测试窗口")
    assert rep["row_count"] == 10 and rep["viewer_count_distinct"] == 1
    assert rep["quality"]["vlm_coverage_pct"] == 1.0
    assert 0.4 <= rep["attention_rate_est"] <= 0.7  # 6/10 strict onscreen weighted by overlap
    md = format_metrics_markdown(rep)
    assert "attention_rate_est" in md and "V1" in md


def test_ablation_replay_detects_vlm_effect_on_same_inputs():
    events = []
    # Geometry always estimates head toward TV -> use_vlm=False tends tv_estimated
    for ts in range(100, 120):
        events.append({"type": "geom", "ts_sec": ts, "viewer_key": "V1", "present": True, "posture": "unclear", "head_toward_tv": True})
    # VLM consistently says phone for half the window
    for ts in range(100, 120):
        events.append({
            "type": "vlm", "target_ms": ts * 1000 + 200, "viewer_key": "V1",
            "gaze_target": "phone", "posture": "sitting", "activity": "using_phone",
            "expression": "neutral", "confidence": 0.95, "present": True,
        })
    res = compare_vlm_ablation(events)
    s = res["summary"]
    assert s["viewer_bin_pairs"] > 0
    assert s["gaze_changed_bins"] > 0, f"VLM phone labels should change gaze vs geometry prior: {s}"
    assert s["on"]["phone_seconds_total"] > s["off"]["phone_seconds_total"]


def test_soak_sampler_tolerates_failures_and_summarizes(tmp_path):
    calls = {"n": 0}

    def fake_fetch(url):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("simulated drop")
        return {
            "uptime_s": calls["n"] * 10, "vlm": {"calls": calls["n"] * 2, "ok": calls["n"] * 2 - 1, "latency_ms": 1000.0},
            "system": {"mem_available_mb": 300 - calls["n"], "frames_read": calls["n"] * 5, "rows_written": calls["n"] * 10},
            "audio_samples": calls["n"] * 4800, "audio_errors": 0, "viewers": [],
        }

    fake_now = [1000.0]
    fake_mono = [0.0]
    import time as _t
    orig_time = __import__("time").monotonic
    # Use short duration with immediate sleep_fn advancing fake monotonic via custom clock wrapper
    mono = [0.0]

    def sleep_fn(s):
        mono[0] += s

    # Monkeypatch module time.monotonic via simple wrapper object not needed if duration small: use real monotonic & sleep 0.01s
    jp = tmp_path / "soak.jsonl"
    sp = tmp_path / "status.json"
    import scripts.soak_monitor as sm
    real_monotonic = sm.time.monotonic
    mono2 = [0.0]
    sm.time.monotonic = lambda: mono2[0]
    try:
        res = run_sampler("http://x", duration_s=3.0, interval_s=1.0, jsonl_path=jp, status_path=sp, fetch_fn=fake_fetch,
                          sleep_fn=lambda s: mono2.__setitem__(0, mono2[0] + s),
                          now_fn=lambda: 1000.0 + mono2[0])
    finally:
        sm.time.monotonic = real_monotonic

    lines = [json.loads(l) for l in jp.read_text().splitlines() if l.strip()]
    assert len(lines) == res["summary"]["samples_total"] == 3
    assert res["summary"]["samples_ok"] == 2 and res["summary"]["samples_error"] == 1
    assert res["running"] is False


def test_engine_build_report_and_export_produce_formal_metrics(tmp_path):
    settings = load_settings()
    import board.src.app_main as am
    eng = am.RuntimeEngine(
        settings, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "d" / "r.db", live_state_path=tmp_path / "r" / "live.json",
        busy_path=None, disable_cloud=True, use_web=False,
    )
    eng.storage = __import__("board.src.storage", fromlist=["Storage"]).Storage(eng.db_path)
    try:
        eng.storage.insert_session(eng.session_id, 1000)
        now_s = int(__import__("time").time())
        rows = []
        for s in range(now_s - 40, now_s - 5):
            rows.append({"ts_sec": s, "viewer_key": "V1", "present": True, "facing_tv": True, "gaze_target": "tv",
                         "posture": "sitting", "activity": "watching_tv", "expression": "neutral", "confidence": 0.9,
                         "evidence_source": "vlm", "audio_state": "LOCAL_SOUND", "provisional": False})
        eng.storage.upsert_viewer_seconds(rows, session_id=eng.session_id)
        for r in rows:
            eng.recent_rows_cache[(r["ts_sec"], "V1")] = r

        rep = eng._tool_build_report(10)
        assert "attention_rate_est" in rep and "vlm_coverage_pct" in rep and rep["attention_rate_est"] > 0.5
        ex = eng._do_export("viewer_seconds")
        assert len(ex["files"]) >= 3  # csv + summary json + metrics json + metrics md
        md_files = [f for f in ex["files"] if f.endswith(".md") and "window_metrics" in f]
        assert md_files and Path(md_files[0]).is_file()
    finally:
        eng.storage.close()



def test_soak_summary_survives_app_restart_counter_reset(tmp_path):
    from scripts.soak_monitor import summarize_jsonl
    s = [
        {"ok": True, "ts_epoch": 0, "ts_iso": "t0", "uptime_s": 100, "vlm_calls": 10, "vlm_ok": 9, "vlm_latency_ms": 1000, "mem_avail_mb": 300},
        {"ok": True, "ts_epoch": 30, "ts_iso": "t1", "uptime_s": 130, "vlm_calls": 14, "vlm_ok": 13, "vlm_latency_ms": 1100, "mem_avail_mb": 299},
        # App restarts between samples -> uptime drops & counters reset to small values
        {"ok": True, "ts_epoch": 60, "ts_iso": "t2", "uptime_s": 8, "vlm_calls": 2, "vlm_ok": 1, "vlm_latency_ms": 1200, "mem_avail_mb": 285},
        {"ok": True, "ts_epoch": 90, "ts_iso": "t3", "uptime_s": 38, "vlm_calls": 5, "vlm_ok": 4, "vlm_latency_ms": 1150, "mem_avail_mb": 284},
        {"ok": False, "ts_epoch": 120, "ts_iso": "t4", "error_type": "TimeoutError"},
    ]
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in s) + "\n")
    out = summarize_jsonl(p)
    # calls: before restart +4 (10->14), after restart new process +5 (0->5) -> 9; ok: +4 (9->13) +4 (new process 4 ok) -> 8
    assert out["vlm_calls_delta"] == 9 and out["vlm_ok_delta"] == 8
    assert out["app_restarts_detected"] == 1
    assert out["samples_total"] == 5 and out["samples_error"] == 1
    assert out["vlm_success_rate_delta"] == round(8 / 9, 4)


def test_sampling_cadence_zoh_keeps_vlm_and_presence_across_interval():
    from board.src.fusion import FusionEngine, FusionConfig, VlmRecord, GeometrySample
    from board.src.app_main import RuntimeEngine
    import board.src.app_main as am

    settings = load_settings()
    eng = RuntimeEngine(
        settings, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=Path("unused.db"), live_state_path=Path("unused_live.json"),
        busy_path=None, disable_cloud=True, use_web=False,
    )
    assert abs(eng._current_sample_interval_s() - 5.0) < 1e-6

    # Verify ZOH fusion math at normal 5s interval: VLM at t=100s, close 101..105
    eng.fusion = FusionEngine(FusionConfig.from_settings(settings))
    eng._apply_fusion_cadence()
    assert eng.fusion.cfg.gaze_ttl_ms == 7000 and eng.fusion.cfg.presence_hold_ms == 7000
    assert eng.fusion.cfg.posture_ttl_ms == 10500 and eng.dwell_gate.bridge_s >= 6.0

    eng.fusion.ingest_vlm([
        VlmRecord(viewer_key="V1", target_mono_ms=100_000, gaze_target="phone", posture="sitting",
                  activity="using_phone", expression="neutral", confidence=0.95, present=True)
    ])
    g = [GeometrySample(viewer_key="V1", present=True, posture="unclear", head_toward_tv=True,
                        emotion_label="unclear", emotion_conf=0.0)]
    for s in range(101, 106):
        eng.fusion.ingest_geometry(s, g)
        eng.fusion.close_second(s, {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"})
    rows = eng.fusion.collect_rows(up_to_ts_exclusive=106)
    assert len(rows) == 5
    assert all(r["present"] for r in rows), "presence must not flicker between 4s samples"
    # Documented non_tv_hysteresis_bins=2: first bin counts hysteresis, bins 2..5 hold stable phone gaze
    assert [r["gaze_target"] for r in rows] == ["unclear", "phone", "phone", "phone", "phone"], rows
    assert all(r["evidence_source"] == "vlm" for r in rows), f"all 5 bins should be covered by fresh VLM within 6.5s TTL: {[r['evidence_source'] for r in rows]}"
    assert all(r["activity"] == "using_phone" for r in rows), "activity uses fresh VLM without hysteresis lag"

    # Profile switching changes real sampling cadence
    assert eng._tool_set_sampling("ad_focus")["sample_interval_s"] == 2.5
    assert eng.fusion.cfg.gaze_ttl_ms == 4500
    assert eng._tool_set_sampling("eco")["sample_interval_s"] == 8.0


def test_runtime_geometry_throttled_but_camera_preview_continues(tmp_path):
    settings = load_settings()
    settings["sampling"]["interval_normal_s"] = 5.0
    settings["sampling"]["idle_geom_interval_s"] = 5.0
    vision = FakeVisionAdapter()
    summary = run_board_runtime(
        settings, vision=vision, audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "d" / "r.db", live_state_path=tmp_path / "r" / "live.json",
        busy_path=None, run_seconds=2.5, disable_cloud=True, use_web=False,
    )
    # With 5s sampling interval in a 2.5s run: NPU geometry runs once on startup; frames still read continuously
    assert summary["scene_detects"] == 1, summary
    assert summary["frames_read"] >= 10, summary


def test_soak_main_cli_accepts_status_and_summarize(tmp_path, monkeypatch):
    import scripts.soak_monitor as sm

    def fake_fetch(url):
        return {"uptime_s": 10, "vlm": {"calls": 2, "ok": 2, "latency_ms": 900},
                "system": {"mem_available_mb": 300}, "sample_interval_s": 5.0}

    monkeypatch.setattr(sm, "default_fetch", fake_fetch)
    jp = tmp_path / "cli.jsonl"
    sp = tmp_path / "cli_status.json"
    rc = sm.main(["--url", "http://fake/state", "--duration-s", "0.05", "--interval-s", "0.02",
                  "--jsonl", str(jp), "--status", str(sp)])
    assert rc == 0 and sp.is_file()
    st = json.loads(sp.read_text())
    assert st["running"] is False and st["summary"]["samples_total"] >= 1

    # --summarize CLI mode also works
    rc2 = sm.main(["--summarize", str(jp)])
    assert rc2 == 0
