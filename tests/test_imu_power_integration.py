from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from board.src.app_main import FakeAudioAdapter, FakeVisionAdapter, RuntimeEngine
from board.src.config import load_settings
from board.src.local_enrich import LocalEnricher
from board.src.vision_front import AiIspFileController


def _make_engine(tmp_path: Path, settings_mut=None) -> RuntimeEngine:
    s = load_settings()
    s["ai_isp"] = {"mode": "auto", "restore_on_exit": True}
    if settings_mut:
        settings_mut(s)
    eng = RuntimeEngine(
        s,
        vision=FakeVisionAdapter(),
        audio=FakeAudioAdapter(),
        screen=None,
        db_path=tmp_path / "t.db",
        live_state_path=tmp_path / "live.json",
        busy_path=None,
        disable_cloud=True,
        use_web=False,
        run_seconds=1.4,
    )
    cfg = tmp_path / "boot_configs"
    cfg.write_text("maix_npu_ai_isp=0\n", encoding="utf-8")
    ctrl = AiIspFileController(ini_paths=[], boot_configs_path=cfg, backup_dir=tmp_path / "bak")
    eng._ai_isp_file_ctrl = ctrl
    eng.agent_supervisor.enabled = False
    return eng


def test_imu_default_disabled_and_web_toggle(tmp_path):
    eng = _make_engine(tmp_path)
    assert eng.imu_monitor.snapshot()["enabled"] is False

    r_on = eng._control_web({"action": "set_imu", "enabled": True, "reset_baseline": True})
    assert r_on["ok"] is True and r_on["enabled"] is True
    assert eng.imu_monitor.snapshot()["enabled"] is True

    # Recalibrate without passing enabled keeps current on-state
    r_cal = eng._control_web({"action": "set_imu", "reset_baseline": True})
    assert r_cal["ok"] is True and r_cal["enabled"] is True

    r_off = eng._control_web({"action": "set_imu", "enabled": False})
    assert r_off["ok"] is True and r_off["enabled"] is False
    assert eng.imu_monitor.snapshot()["enabled"] is False


def test_imu_default_off_config_keeps_off_after_startup_path(tmp_path):
    eng = _make_engine(tmp_path)
    assert eng.imu_enabled_cfg is False  # from settings.example.json default


def test_state_payloads_expose_imu_and_power(tmp_path):
    eng = _make_engine(tmp_path)
    dash = eng._dashboard_payload()
    assert "imu_state" in dash and "power_state" in dash
    assert dash["imu_state"]["enabled"] is False


def test_local_enrich_tilt_hook_changes_distance_not_raw(tmp_path):
    class FakeDM:
        def get_depth(self, img, fit=None):
            return object()

        def get_distance(self, depth_t, x, y, w, h, fit=None):
            return 2.0

    class FakeFR:
        labels = []

        def detect_faces(self, *a, **kw):
            return []

        def recognize(self, *a, **kw):
            return (None, 0.0)

    en = LocalEnricher(tmp_path / "en", face_enabled=False, depth_enabled=True, backend={"depth": FakeDM()})
    en._dm = FakeDM()
    en._init_tried = True

    class Frame:
        def width(self):
            return 1280

        def height(self):
            return 720

    people = [{"id": "V1", "box": (200, 200, 100, 200)}]
    out_before = en.process_frame(Frame(), people, time.monotonic())
    d_before = out_before["V1"]["distance_m"]
    assert out_before["V1"]["raw_distance_m"] == 2.0

    # Attach adjuster simulating scale x1.25 from tilt compensation
    en.tilt_depth_adjuster = lambda raw, cx, cy, w, h: raw * 1.25
    out_after = en.process_frame(Frame(), people, time.monotonic() + 1.0)
    assert out_after["V1"]["raw_distance_m"] == 2.0  # raw model value untouched
    assert out_after["V1"]["distance_m"] == pytest.approx(d_before * 1.25, rel=1e-3)


def test_low_battery_protect_event_sets_graceful_flags(tmp_path):
    eng = _make_engine(tmp_path)
    eng._on_power_monitor_event({"type": "low_battery_protect", "text": "电量过低", "poweroff_after_exit": True, "flush_data": True})
    assert eng.stop_event.is_set() is True
    assert eng.exit_reason == "low_battery_protect"
    assert eng._request_poweroff_after_exit is True
    assert eng._power_flush_requested is True


def test_clean_exit_restores_baseline_before_poweroff(tmp_path, monkeypatch):
    calls = []

    def mut(s):
        s["ai_isp"]["restore_on_exit"] = True

    eng = _make_engine(tmp_path, settings_mut=mut)
    orig_restore = eng._ai_isp_file_ctrl.restore_baseline

    def wrapped_restore():
        calls.append("restore")
        return orig_restore()

    monkeypatch.setattr(eng._ai_isp_file_ctrl, "restore_baseline", wrapped_restore)
    eng._request_poweroff_after_exit = True

    def fake_popen(args, **kw):
        if args and "poweroff" in args:
            calls.append("poweroff")
        class P:
            pass
        return P()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    # Also avoid cloud sync Popen etc.; disable cloud already set.
    summary = eng.run()
    assert summary.get("self_test_ok", True) is not False
    assert "restore" in calls and "poweroff" in calls, f"missing calls: {calls}"
    assert calls.index("restore") < calls.index("poweroff"), f"poweroff happened before restore: {calls}"
    assert eng.imu_monitor.snapshot()["enabled"] is False
