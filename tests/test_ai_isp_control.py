from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from board.src.agent_tools import ToolArgumentError, execute_tool, validate_and_clamp
from board.src.agent_supervisor import (
    AgentSupervisor,
    build_supervisor_user_prompt,
    parse_supervisor_decision,
    plan_guarded_action,
)
from board.src.app_main import FakeAudioAdapter, FakeVisionAdapter, RuntimeEngine
from board.src.config import load_settings
from board.src.local_enrich import LocalEnricher
from board.src.vision_front import (
    AiIspFileController,
    normalize_ai_isp_mode,
    set_ini_bool_key,
    set_kv_conf_line,
)

INI_TEXT = """[sensor]
nWidth = 1280

[pipe]
nWidth = 1280
bAiIspEnable = 0
enCompressMode = 2 ; comment stays

[chn0]
bEnable = 1
"""

CFG_TEXT = "maix_wifi_ssid=demo\nmaix_npu_ai_isp=0\nother_key=keep\n"


def _make_ctrl(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    ini1 = tmp_path / "os04d10_sdr_online.ini"
    ini2 = tmp_path / "os04d10_sdr_online_720p.ini"
    ini1.write_text(INI_TEXT, encoding="utf-8")
    ini2.write_text(INI_TEXT, encoding="utf-8")
    cfg = tmp_path / "configs"
    cfg.write_text(CFG_TEXT, encoding="utf-8")
    ctrl = AiIspFileController(
        ini_paths=[ini1, ini2, tmp_path / "nonexistent.ini"],
        boot_configs_path=cfg,
        backup_dir=tmp_path / "bak",
    )
    return ctrl, (ini1, ini2, cfg), (INI_TEXT.encode(), INI_TEXT.encode(), CFG_TEXT.encode())


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _make_engine(tmp_path: Path, **overrides) -> RuntimeEngine:
    s = load_settings()
    s["ai_isp"] = {
        "mode": "auto",
        "cooldown_s": 120.0,
        "exp_on_threshold_us": 35000.0,
        "exp_off_threshold_us": 22000.0,
        "luma_on_threshold": 75.0,
        "luma_off_threshold": 100.0,
        "auto_hold_s": 15.0,
        "switch_timeout_s": 5.0,
        "restore_on_exit": True,
    }
    for k, v in overrides.items():
        s["ai_isp"][k] = v
    eng = RuntimeEngine(
        s, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "t.db", live_state_path=tmp_path / "live.json",
        busy_path=None, disable_cloud=True, use_web=False,
    )
    ctrl, paths, orig_bytes = _make_ctrl(tmp_path / "isp_files")
    eng._ai_isp_file_ctrl = ctrl
    return eng, paths, orig_bytes


class _FakeEnricher:
    def __init__(self):
        self.reloads = 0
        self.available = True

    def reload_models(self):
        self.reloads += 1
        return {"ok": True, "available": True, "init_error": "", "labels": []}


# ---------------- Pure helpers & file controller ----------------

def test_normalize_ai_isp_mode_aliases():
    assert normalize_ai_isp_mode("on") == "on"
    assert normalize_ai_isp_mode("OFF") == "off"
    assert normalize_ai_isp_mode("自动") == "auto"
    assert normalize_ai_isp_mode(True) == "on"
    assert normalize_ai_isp_mode(False) == "off"
    assert normalize_ai_isp_mode("turbo") is None
    assert normalize_ai_isp_mode(None) is None


def test_ini_and_kv_setters_preserve_layout_and_are_idempotent():
    out = set_ini_bool_key(INI_TEXT, "bAiIspEnable", 1)
    assert "bAiIspEnable = 1" in out and "bAiIspEnable = 0" not in out
    assert "enCompressMode = 2 ; comment stays" in out and "bEnable = 1" in out
    assert set_ini_bool_key(out, "bAiIspEnable", 1) == out
    assert set_ini_bool_key(out, "bAiIspEnable", 0) == INI_TEXT

    no_key = "[pipe]\nnWidth = 1\n"
    added = set_ini_bool_key(no_key, "bAiIspEnable", 1)
    assert "[pipe]\nbAiIspEnable = 1\nnWidth = 1\n" == added

    kv = set_kv_conf_line(CFG_TEXT, "maix_npu_ai_isp", "1")
    assert "maix_npu_ai_isp=1" in kv and "other_key=keep" in kv
    assert set_kv_conf_line(kv, "maix_npu_ai_isp", "1") == kv


def test_file_controller_byte_exact_restore(tmp_path):
    ctrl, paths, orig_bytes = _make_ctrl(tmp_path)
    orig_shas = [_sha(b) for b in orig_bytes]

    ctrl.apply_enabled(True)
    assert "bAiIspEnable = 1" in paths[0].read_text()
    assert "bAiIspEnable = 1" in paths[1].read_text()
    assert "maix_npu_ai_isp=1" in paths[2].read_text()
    # Repeated ON is idempotent (no file rewrites)
    assert ctrl.apply_enabled(True)["changed_files"] == []

    # Repeated OFF->ON cycles never drift bytes on restore
    ctrl.apply_enabled(False)
    assert "bAiIspEnable = 0" in paths[0].read_text()
    assert "maix_npu_ai_isp=0" in paths[2].read_text()
    ctrl.restore_baseline()
    assert [_sha(p.read_bytes()) for p in paths] == orig_shas


# ---------------- Tool & supervisor validation/guardrails ----------------

def test_tune_sampling_tool_accepts_ai_isp_and_rejects_invalid():
    assert validate_and_clamp("tune_sampling", {"ai_isp": "on"}) == {"ai_isp": "on"}
    assert validate_and_clamp("tune_sampling", {"ai_isp": True}) == {"ai_isp": "on"}
    assert validate_and_clamp("tune_sampling", {"ai_isp": False}) == {"ai_isp": "off"}
    assert validate_and_clamp("tune_sampling", {"ai_isp": "自动"}) == {"ai_isp": "auto"}
    v = validate_and_clamp("tune_sampling", {"ai_isp": "off", "sample_interval_s": 4.0, "vlm_interval_s": 2.0})
    assert v == {"ai_isp": "off", "sample_interval_s": 4.0, "vlm_interval_s": 4.0}

    with pytest.raises(ToolArgumentError):
        validate_and_clamp("tune_sampling", {"ai_isp": "turbo"})
    with pytest.raises(ToolArgumentError):
        validate_and_clamp("tune_sampling", {"ai_isp": "on"}, caller="harness_voice")

    got = {}
    from board.src.agent_tools import ToolContext

    ctx = ToolContext(
        live_status_fn=lambda: {}, recent_ads_fn=lambda n: {}, ad_detail_fn=lambda a: {},
        compare_ads_fn=lambda m, c: {}, build_report_fn=lambda m: {},
        tune_sampling_fn=lambda p: got.update(p) or {"ok": True},
    )
    execute_tool("tune_sampling", {"ai_isp": "on"}, ctx)
    assert got == {"ai_isp": "on"}


def test_supervisor_parse_ai_isp_and_prompt_context():
    d = parse_supervisor_decision('{"action":"tune","ai_isp":"on","reason_zh":"环境暗噪点多","confidence":0.9}')
    assert d["action"] == "tune" and d["ai_isp"] == "on"
    d2 = parse_supervisor_decision('{"action":"none","ai_isp":"auto","reason_zh":"交给自动","confidence":0.8}')
    assert d2["action"] == "tune" and d2["ai_isp"] == "auto"
    d3 = parse_supervisor_decision('{"action":"none","reason_zh":"保持","confidence":0.9}')
    assert d3["action"] == "none" and d3["ai_isp"] is None

    prompt = build_supervisor_user_prompt({"label": "w", "seconds_buckets": 5}, {"ai_isp": "auto", "ai_isp_active": True, "exposure_ms": 60.0, "ambient_luma": 131.0})
    assert "AI ISP" in prompt and "60.0ms" in prompt


def test_plan_guarded_action_ai_isp_independent_cooldowns():
    base = dict(
        current_profile="normal", cur_sample_s=5.0, cur_vlm_s=5.0, cur_dwell_s=10.0,
        tune_cooldown_s=60.0, switch_cooldown_s=60.0, min_confidence=0.55,
        ai_isp_cooldown_s=300.0,
    )
    now = 10000.0

    # ai_isp-only tune produces ONLY ai_isp in tool_args (no fake freq fields, no profile flip)
    p = plan_guarded_action(
        {"action": "tune", "ai_isp": "on", "confidence": 0.9, "reason_zh": "暗光增强"},
        **base, cur_ai_isp="auto", now_mono=now, last_tune_mono=-1e9, last_switch_mono=-1e9,
    )
    assert p["action"] == "tune" and p["tool_args"] == {"ai_isp": "on"}

    # same value collapses to none
    p_same = plan_guarded_action(
        {"action": "tune", "ai_isp": "on", "confidence": 0.9, "reason_zh": "一样"},
        **base, cur_ai_isp="on", now_mono=now, last_tune_mono=-1e9, last_switch_mono=-1e9,
    )
    assert p_same["action"] == "none"

    # ai_isp in its 300s cooldown is stripped; numeric freq (cooldown passed) still applies
    p_mix = plan_guarded_action(
        {"action": "tune", "ai_isp": "off", "sample_interval_s": 3.0, "confidence": 0.9, "reason_zh": "调频顺带关"},
        **base, cur_ai_isp="on", now_mono=now, last_tune_mono=now - 200, last_ai_isp_mono=now - 50, last_switch_mono=-1e9,
    )
    assert p_mix["action"] == "tune" and "ai_isp" not in p_mix["tool_args"]
    assert p_mix["tool_args"]["sample_interval_s"] == 3.0

    # freq in cooldown + ai_isp ready -> strips freq and applies ai_isp only
    p_mix2 = plan_guarded_action(
        {"action": "tune", "ai_isp": "off", "sample_interval_s": 3.0, "confidence": 0.9, "reason_zh": "暗光关增强"},
        **base, cur_ai_isp="on", now_mono=now, last_tune_mono=now - 10, last_ai_isp_mono=-1e9, last_switch_mono=-1e9,
    )
    assert p_mix2["action"] == "tune" and p_mix2["tool_args"] == {"ai_isp": "off"}
    assert any("仅调整 AI ISP" in n for n in p_mix2["guard_notes"])

    # ai_isp cooldown alone blocks when nothing else to do
    p_blk = plan_guarded_action(
        {"action": "tune", "ai_isp": "off", "confidence": 0.9, "reason_zh": "冷却中"},
        **base, cur_ai_isp="on", now_mono=now, last_tune_mono=-1e9, last_ai_isp_mono=now - 50, last_switch_mono=-1e9,
    )
    assert p_blk["action"] == "none"

    # manual override blocks ai_isp tuning
    p_mo = plan_guarded_action(
        {"action": "tune", "ai_isp": "on", "confidence": 0.9, "reason_zh": "手动期"},
        **base, cur_ai_isp="off", manual_override_until_mono=now + 60, now_mono=now,
        last_tune_mono=-1e9, last_switch_mono=-1e9,
    )
    assert p_mo["action"] == "none" and "人工手动接管" in p_mo["guard_notes"][0]


def test_supervisor_step_tracks_ai_isp_cooldown_separately():
    sup = AgentSupervisor(settings={"supervisor": {"ai_isp_cooldown_s": 300.0, "tune_cooldown_s": 60.0}})
    calls = []

    def fake_llm(msgs):
        return '{"action":"tune","ai_isp":"on","reason_zh":"弱光噪点大","confidence":0.92}', 300.0

    def fake_tool(name, args, src):
        calls.append((name, args, src))
        return {"ok": True, "ai_isp": "on", "ai_isp_active": True}

    ctx = {"profile": "normal", "sample_interval_s": 5.0, "vlm_interval_s": 5.0, "dwell_s": 10.0, "ai_isp": "auto"}
    e1 = sup.execute_step(summary={}, ctx=ctx, llm_fn=fake_llm, tool_exec_fn=fake_tool, now_mono=1000.0)
    assert e1["executed_action"] and calls == [("tune_sampling", {"ai_isp": "on"}, "supervisor")]
    assert sup.last_ai_isp_mono == 1000.0 and sup.last_tune_mono == -1e9

    # Second proposal right after (ai_isp still on) collapses to none
    e2 = sup.execute_step(summary={}, ctx=ctx, llm_fn=fake_llm, tool_exec_fn=fake_tool, now_mono=1100.0)
    assert e2["action"] == "none" and len(calls) == 1


# ---------------- RuntimeEngine integration ----------------

def test_engine_default_auto_and_manual_tune_does_not_flip_profile(tmp_path):
    eng, paths, orig = _make_engine(tmp_path)
    assert eng.ai_isp_mode == "auto" and eng.ai_isp_active is False
    eng.enricher = _FakeEnricher()

    # Runtime tune of ai_isp records next-start mode and NEVER touches running pipeline / NPU models
    r = eng._tool_tune_sampling({"ai_isp": "on"}, source="supervisor")
    assert r["ok"] and r["deferred_to_next_start"] is True and r["changed"] is False
    assert r["ai_isp"] == "on" and r["ai_isp_active"] is False and eng.ai_isp_active is False
    assert eng.ai_isp_mode == "on"
    assert eng.profile == "normal"  # no profile flip on ai_isp-only tune
    assert eng.enricher.reloads == 0  # NEVER reload models mid-run!
    # Config file on disk unchanged during run (baseline untouched until exit restore)
    assert paths[2].read_text() == orig[2].decode()
    assert "bAiIspEnable = 0" in paths[0].read_text()
    # Persisted override written for next process start
    ov_file = eng.data_dir / "ai_isp_mode_override.json"
    assert ov_file.is_file()
    assert json.loads(ov_file.read_text(encoding="utf-8"))["mode"] == "on"

    # A fresh engine instance in the same data_dir picks up the saved mode on init
    eng2 = _make_engine(tmp_path)[0]
    assert eng2.ai_isp_mode == "on"

    # Switch off override also deferred & saved; invalid mode rejected
    r_off = eng._tool_tune_sampling({"ai_isp": "off"}, source="supervisor")
    assert r_off["ok"] and r_off["ai_isp"] == "off" and r_off["deferred_to_next_start"] is True
    assert eng.enricher.reloads == 0
    bad = eng._control_web({"action": "set_ai_isp", "mode": "turbo"})
    assert not bad["ok"]

def test_engine_main_loop_queued_switch_and_rollback(tmp_path):
    eng, paths, orig = _make_engine(tmp_path)
    eng.enricher = _FakeEnricher()

    # Red-line guard: replacing vision.open / close with raising stubs must NOT be called by runtime request
    def _boom(*a, **k):
        raise AssertionError("runtime AI ISP must NEVER reopen camera mid-run")

    eng.vision.open = _boom
    eng.vision.close = _boom
    eng._main_loop_running = True

    box = {}
    def worker():
        box["r"] = eng.request_ai_isp(True, reason="worker thread", source="supervisor")

    wt = threading.Thread(target=worker)
    wt.start()
    wt.join(timeout=2.0)
    assert not wt.is_alive(), "runtime request_ai_isp must return promptly without main-loop blocking"
    assert box["r"]["ok"] and box["r"]["deferred_to_next_start"] is True
    assert box["r"]["ai_isp_active"] is False and eng.ai_isp_active is False
    assert eng.enricher.reloads == 0

    # Main loop service tick also must not touch camera/model (no-op or service only non-switching queue)
    eng._service_ai_isp_requests()
    eng._service_ai_isp_auto(1000.0)
    assert eng.ai_isp_active is False

class _ExpVisionAdapter(FakeVisionAdapter):
    def __init__(self):
        super().__init__()
        self.exp_us = 10000.0
        self.aisp = False
        self.isp_states = []

    def open(self):
        super().open()
        self.aisp = self._next_aisp
        self.isp_states.append(self.aisp)

    def get_exposure_us(self):
        return self.exp_us

    def is_aiisp_running(self):
        return self.aisp


def test_auto_mode_uses_exposure_primary_not_ae_brightened_luma(tmp_path):
    # Part A: startup auto precheck uses exposure primary over AE-brightened luma (before any model load)
    eng, paths, orig = _make_engine(tmp_path, mode="auto", auto_hold_s=10.0, cooldown_s=120.0)

    class _PreVision:
        def __init__(self, exp_us, luma):
            self._exp, self._luma = exp_us, luma
        def precheck_light_for_startup(self, n_frames=12):
            return {"exp_us": self._exp, "luma": self._luma}

    eng.vision = _PreVision(60000.0, 200.0)  # 60ms exposure (weak light) even though luma is bright 200
    eng._prepare_ai_isp_for_startup()
    assert eng._ai_isp_startup_target is True and eng.ai_isp_mode == "auto"
    assert "maix_npu_ai_isp=1" in paths[2].read_text()
    eng._ai_isp_file_ctrl.restore_baseline()

    eng.vision = _PreVision(10000.0, 120.0)  # 10ms exposure (bright light)
    eng._prepare_ai_isp_for_startup()
    assert eng._ai_isp_startup_target is False
    assert "maix_npu_ai_isp=0" in paths[2].read_text()

    # Part B: runtime _service_ai_isp_auto updates EMA & suggestion only, NEVER switches active state
    v = _ExpVisionAdapter()
    v._next_aisp = False
    eng.vision = v
    eng.enricher = _FakeEnricher()
    eng.ai_isp_active = False
    import numpy as np
    bright_bytes = np.full((640 * 480 * 3,), 200, dtype=np.uint8).tobytes()

    class _BrightFakeFrame:
        def width(self): return 640
        def height(self): return 480
        def to_bytes(self): return bright_bytes

    v.exp_us = 60000.0
    eng.latest_frame = _BrightFakeFrame()
    t = 1000.0
    for _ in range(12):
        eng._service_ai_isp_auto(t)
        t += 2.0
    assert eng._ai_isp_exp_ema_us is not None and eng._ai_isp_exp_ema_us > 55000.0  # exposure EMA tracked correctly
    assert eng._ai_isp_auto_suggested is True  # weak light suggestion on
    assert eng.ai_isp_active is False  # but NEVER switches running pipeline mid-run
    assert eng.enricher.reloads == 0

def test_run_exit_restores_original_config_bytes(tmp_path):
    eng, paths, orig_bytes = _make_engine(tmp_path, mode="on", auto_hold_s=30.0)
    orig_shas = [_sha(b) for b in orig_bytes]
    # Short 1.5s real run on fakes (mode on applies ini=1 at startup, restores baseline on exit)
    s = eng.settings
    eng.run_seconds = 1.5
    summary = eng.run()
    assert summary is not None
    assert [_sha(p.read_bytes()) for p in paths] == orig_shas


def test_supervisor_tool_exec_routes_ai_isp_through_guarded_tool(tmp_path):
    eng, paths, _ = _make_engine(tmp_path, mode="off")
    eng.enricher = _FakeEnricher()
    r = eng._supervisor_tool_exec("tune_sampling", {"ai_isp": "on"}, source="supervisor")
    assert r["ok"] and r["ai_isp"] == "on" and r["deferred_to_next_start"] is True and r["ai_isp_active"] is False
    assert eng.ai_isp_mode == "on" and eng.ai_isp_active is False
    assert eng.enricher.reloads == 0

def test_default_controller_never_touches_sensor_ini(tmp_path, monkeypatch):
    fake_ini1 = tmp_path / "fake_os04d10.ini"
    fake_ini2 = tmp_path / "fake_os04d10_720p.ini"
    fake_ini1.write_text(INI_TEXT, encoding="utf-8")
    fake_ini2.write_text(INI_TEXT, encoding="utf-8")
    monkeypatch.setattr(AiIspFileController, "DEFAULT_INI_PATHS", (str(fake_ini1), str(fake_ini2)))

    cfg = tmp_path / "configs"
    cfg.write_text(CFG_TEXT, encoding="utf-8")
    ctrl = AiIspFileController(boot_configs_path=cfg, backup_dir=tmp_path / "bak")
    assert ctrl.ini_paths == []
    assert [Path(p) for p in ctrl._targets()] == [cfg]

    r1 = ctrl.apply_enabled(True)
    assert r1["enabled"] is True and r1["changed_files"] == [str(cfg)]
    assert "maix_npu_ai_isp=1" in cfg.read_text(encoding="utf-8")
    assert fake_ini1.read_text(encoding="utf-8") == INI_TEXT
    assert fake_ini2.read_text(encoding="utf-8") == INI_TEXT

    ctrl.apply_enabled(False)
    assert "maix_npu_ai_isp=0" in cfg.read_text(encoding="utf-8")
    ctrl.restore_baseline()
    assert cfg.read_bytes() == CFG_TEXT.encode("utf-8")
    assert fake_ini1.read_text(encoding="utf-8") == INI_TEXT
    assert fake_ini2.read_text(encoding="utf-8") == INI_TEXT


def test_default_controller_empty_ini_default_and_explicit_list_still_supported(tmp_path):
    # Omitting ini_paths defaults to no sensor ini management
    ctrl = AiIspFileController(boot_configs_path=tmp_path / "nonexistent_cfg")
    assert ctrl.ini_paths == []
    assert ctrl.boot_configs_path == tmp_path / "nonexistent_cfg"


def test_no_inplace_npu_reopen_method_exists():
    from board.src.vision_front import MaixVisionFront
    assert not hasattr(MaixVisionFront, "reopen_with_aiisp"), "dangerous in-process NPU reopen method must stay removed"
    assert not hasattr(RuntimeEngine, "_reopen_pipeline_for_isp"), "engine must not have in-place pipeline reload helper"
    assert hasattr(MaixVisionFront, "precheck_light_for_startup")


def test_ai_isp_tool_description_matches_startup_only_behavior():
    from board.src.agent_tools import tool_by_name

    desc = tool_by_name("tune_sampling")["function"]["description"]
    assert "下次启动" in desc and "启动时一次定档" in desc
    assert "重启相机数秒" not in desc


def test_crash_recovery_baseline_restores_only_ai_isp_key_not_stale_wifi(tmp_path):
    cfg = tmp_path / "configs"
    bak = tmp_path / "bak"
    initial = "maix_wifi_ssid=home_wifi\nmaix_npu_ai_isp=0\nother_key=keep\n"
    cfg.write_text(initial, encoding="utf-8")

    # Run 1: sets ai_isp=1 then is hard-killed (no restore_baseline call -> simulated power loss)
    ctrl1 = AiIspFileController(ini_paths=None, boot_configs_path=cfg, backup_dir=bak)
    ctrl1.apply_enabled(True)
    assert "maix_npu_ai_isp=1" in cfg.read_text(encoding="utf-8")

    # Meanwhile user changes Wi-Fi config on disk; leftover ai_isp=1 from crash stays on disk
    cfg.write_text("maix_wifi_ssid=office_new_ssid\nmaix_npu_ai_isp=1\nother_key=keep\n", encoding="utf-8")

    # Run 2: new controller with same backup_dir detects .orig ai_isp=0 and repairs ONLY maix_npu_ai_isp line
    ctrl2 = AiIspFileController(ini_paths=None, boot_configs_path=cfg, backup_dir=bak)
    ctrl2.apply_enabled(True)  # startup wants on: crash recovery first resets baseline to orig=0, then applies 1
    # In-memory baseline should hold cleaned baseline (ai_isp=0, new wifi preserved)
    restored = ctrl2.restore_baseline()
    assert restored["restored_files"]  # live differed from baseline (had 1), so restored
    txt = cfg.read_text(encoding="utf-8")
    assert "maix_npu_ai_isp=0" in txt
    assert "maix_npu_ai_isp=1" not in txt
    assert "maix_wifi_ssid=office_new_ssid" in txt  # newer Wi-Fi NOT clobbered by stale .orig
    assert "other_key=keep" in txt


def test_auto_startup_hysteresis_remembers_choice_in_band(tmp_path):
    class _PVis:
        def __init__(self, exp_us):
            self._e = exp_us
        def precheck_light_for_startup(self, n_frames=12):
            return {"exp_us": self._e, "luma": 120.0}

    # First time in 22~35ms band (30ms): default False
    e1, p1, o1 = _make_engine(tmp_path, mode="auto")
    e1.vision = _PVis(30000.0)
    e1._prepare_ai_isp_for_startup()
    assert e1._ai_isp_startup_target is False
    e1._ai_isp_file_ctrl.restore_baseline()

    # Simulate a prior ON choice in band; a fresh engine in same data_dir keeps True at 30ms
    e1._save_last_auto_choice(True)
    e2, p2, o2 = _make_engine(tmp_path, mode="auto")
    e2.vision = _PVis(30000.0)
    e2._prepare_ai_isp_for_startup()
    assert e2._ai_isp_startup_target is True  # hysteresis keeps previous ON in band
    e2._ai_isp_file_ctrl.restore_baseline()

    # Bright threshold <=22ms overrides memory to False; dim >=35ms overrides to True
    e2.vision = _PVis(15000.0)
    e2._prepare_ai_isp_for_startup()
    assert e2._ai_isp_startup_target is False
    e2.vision = _PVis(60000.0)
    e2._prepare_ai_isp_for_startup()
    assert e2._ai_isp_startup_target is True
    e2._ai_isp_file_ctrl.restore_baseline()
