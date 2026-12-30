from __future__ import annotations

import time
from pathlib import Path

import pytest

from board.src.agent_tools import ToolArgumentError, validate_and_clamp, execute_tool, ToolContext
from board.src.agent_supervisor import (
    AgentSupervisor, parse_supervisor_decision, plan_guarded_action,
)
from board.src.fusion import compute_vlm_contribution, FusionConfig
from board.src.config import load_settings
from board.src.app_main import RuntimeEngine, FakeVisionAdapter, FakeAudioAdapter


def _make_engine(tmp_path: Path, **kw) -> RuntimeEngine:
    settings = load_settings()
    return RuntimeEngine(
        settings, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "t.db", live_state_path=tmp_path / "live.json",
        busy_path=None, disable_cloud=kw.get("disable_cloud", True), use_web=False,
    )


def test_tune_sampling_tool_validation_bounds_and_roles():
    v = validate_and_clamp("tune_sampling", {"sample_interval_s": 99, "vlm_interval_s": 1}, caller="measurement_agent")
    assert v["sample_interval_s"] == 15.0 and v["vlm_interval_s"] == 15.0  # clamped to 15 and raised to >= sample

    v2 = validate_and_clamp("tune_sampling", {"sample_interval_s": 4.0, "vlm_interval_s": 3.0}, caller="measurement_agent")
    assert v2 == {"sample_interval_s": 4.0, "vlm_interval_s": 4.0}  # vlm raised to sample

    with pytest.raises(ToolArgumentError):
        validate_and_clamp("tune_sampling", {}, caller="measurement_agent")
    with pytest.raises(ToolArgumentError):
        validate_and_clamp("tune_sampling", {"sample_interval_s": True}, caller="measurement_agent")
    with pytest.raises(ToolArgumentError):
        validate_and_clamp("tune_sampling", {"sample_interval_s": 5}, caller="harness_voice")


def test_supervisor_guardrails_cooldown_manual_override_and_conf():
    base = dict(
        current_profile="normal", cur_sample_s=5.0, cur_vlm_s=5.0, cur_dwell_s=10.0,
        tune_cooldown_s=60.0, switch_cooldown_s=60.0, min_confidence=0.55,
    )
    now = 1000.0
    # Manual override blocks tuning
    p1 = plan_guarded_action(
        {"action": "tune", "sample_interval_s": 3.0, "confidence": 0.9, "reason_zh": "加密"},
        **base, now_mono=now, last_tune_mono=-1e9, last_switch_mono=-1e9,
        manual_override_until_mono=now + 120,
    )
    assert p1["action"] == "none" and "人工手动接管" in p1["guard_notes"][0]

    # Cooldown blocks second tune right after previous tune
    p2 = plan_guarded_action(
        {"action": "tune", "sample_interval_s": 3.0, "confidence": 0.9, "reason_zh": "加密"},
        **base, now_mono=now, last_tune_mono=now - 20, last_switch_mono=-1e9,
    )
    assert p2["action"] == "none" and "冷却中" in p2["guard_notes"][0]

    # Almost identical parameters collapse to none (no fake changes)
    p3 = plan_guarded_action(
        {"action": "tune", "sample_interval_s": 5.1, "confidence": 0.9, "reason_zh": "微调"},
        **base, now_mono=now, last_tune_mono=-1e9, last_switch_mono=-1e9,
    )
    assert p3["action"] == "none"

    # Low confidence blocks
    p4 = plan_guarded_action(
        {"action": "tune", "sample_interval_s": 3.0, "confidence": 0.2, "reason_zh": "猜"},
        **base, now_mono=now, last_tune_mono=-1e9, last_switch_mono=-1e9,
    )
    assert p4["action"] == "none"


def test_supervisor_execute_step_success_and_error_isolation():
    sup = AgentSupervisor(model_name="MiniCPM5-2B")
    calls = []

    def fake_llm(msgs):
        assert msgs[0]["role"] == "system"
        return '{"action":"tune","sample_interval_s":3.5,"vlm_interval_s":6.0,"reason_zh":"动作波动变大加密观察","confidence":0.91}', 420.0

    def fake_tool(name, args, source):
        calls.append((name, args, source))
        return {"ok": True, "sample_interval_s": args.get("sample_interval_s"), "vlm_interval_s": args.get("vlm_interval_s"), "profile": "custom"}

    ctx = {"profile": "normal", "sample_interval_s": 5.0, "vlm_interval_s": 5.0, "dwell_s": 10.0}
    e1 = sup.execute_step(summary={"label": "w", "seconds_buckets": 10}, ctx=ctx, llm_fn=fake_llm, tool_exec_fn=fake_tool, now_mono=1000.0)
    assert e1["ok"] and e1["executed_action"] and e1["action"] == "tune"
    assert calls == [("tune_sampling", {"sample_interval_s": 3.5, "vlm_interval_s": 6.0}, "supervisor")]
    assert sup.runs == 1 and sup.ok_calls == 1 and sup.applied_actions == 1

    # LLM failure never crashes or triggers tool execution
    def bad_llm(msgs):
        raise RuntimeError("HTTP 429 rate limit")

    e2 = sup.execute_step(summary={}, ctx=ctx, llm_fn=bad_llm, tool_exec_fn=fake_tool, now_mono=2000.0)
    assert e2["ok"] is False and not e2["executed_action"]
    assert len(calls) == 1 and sup.fail_calls == 1 and "429" in sup.last_error

    # Budget cap stops LLM calls
    sup.runs = int(sup.cfg["max_runs_per_session"])
    e3 = sup.execute_step(summary={}, ctx=ctx, llm_fn=fake_llm, tool_exec_fn=fake_tool, now_mono=3000.0)
    assert e3.get("skipped") == "budget_reached"


def test_runtime_custom_tuning_and_manual_preset_restore(tmp_path):
    eng = _make_engine(tmp_path)
    clean = validate_and_clamp("tune_sampling", {"sample_interval_s": 4.0, "vlm_interval_s": 12.0}, caller="measurement_agent")
    r = eng._tool_tune_sampling(clean, source="supervisor")
    assert r["ok"] and r["profile"] == "custom"
    assert abs(eng._current_sample_interval_s() - 4.0) < 1e-6
    assert abs(eng._current_vlm_interval_s() - 12.0) < 1e-6
    assert eng.fusion.cfg.gaze_ttl_ms == 14000  # follows 12s VLM cadence
    assert eng.profile == "custom" and eng.agent_supervisor.enabled is True

    # Manual preset button restores preset and activates 3-minute manual protection
    eng._tool_set_sampling("normal", source="manual")
    assert eng.profile == "normal" and abs(eng._current_sample_interval_s() - 5.0) < 1e-6
    assert eng._manual_override_until_mono > time.monotonic()

    # Web control toggles supervisor
    res = eng._control_web({"action": "set_supervisor", "enabled": False})
    assert res["ok"] and res["supervisor"]["enabled"] is False
    res2 = eng._control_web({"action": "set_supervisor", "enabled": True, "interval_s": 45})
    assert res2["supervisor"]["enabled"] is True and res2["supervisor"]["interval_s"] == 45.0


def test_compute_vlm_contribution_counterfactual():
    events = []
    for ts in range(1000, 1012):
        events.append({
            "type": "geom", "ts_sec": ts, "viewer_key": "V1", "present": True,
            "posture": "sitting", "head_toward_tv": True, "emotion_label": None, "emotion_conf": 0.0,
            "content": {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"},
        })
    for ts in (1002, 1003, 1004, 1005):
        events.append({
            "type": "vlm", "target_ms": ts * 1000 + 200.0, "viewer_key": "V1",
            "gaze_target": "phone", "posture": "sitting", "activity": "using_phone",
            "expression": "neutral", "confidence": 0.9, "present": True,
        })
    res = compute_vlm_contribution(events, cfg=FusionConfig())
    assert res["ok"] and res["geom_events"] == 12 and res["vlm_events"] == 4
    assert res["off"]["phone_person_s"] == 0, "pure local geometry never identifies phone gaze"
    assert res["on"]["phone_person_s"] >= 2, "MiniCPM-V loop identifies phone distraction seconds"
    assert res["delta"]["phone_person_s"] == res["on"]["phone_person_s"] - res["off"]["phone_person_s"]
    assert res["diff_cells"]["gaze_changed"] > 0


def test_parse_real_minicpm5_outputs_from_map():
    real_samples = [
        '{"action":"none","sample_interval_s":5.0,"vlm_interval_s":5.0,"dwell_s":10.0,"profile":null,"ad_index":0,"reason_zh":"状态平稳，参数合适，无需调整","confidence":1.0}',
        '```json\n{"action":"tune","sample_interval_s":3.0,"vlm_interval_s":5.0,"dwell_s":null,"profile":null,"ad_index":0,"reason_zh":"多人互动增多","confidence":0.88}\n```',
    ]
    for s in real_samples:
        d = parse_supervisor_decision(s)
        assert d["action"] in ("none", "tune") and d["reason_zh"]


def test_supervisor_llm_call_disables_thinking_and_parses_fenced_json(tmp_path):
    import json as _json
    settings = load_settings()
    settings["vlm"]["base_url"] = "http://127.0.0.1:9/v1"
    seen = {}

    def fake_transport(url, body, hdrs, timeout):
        seen["payload"] = _json.loads(body.decode("utf-8"))
        resp = {"choices": [{"finish_reason": "stop", "message": {"content": '```json\n{"action":"none","reason_zh":"当前平稳无需调整","confidence":0.95}\n```'}}], "usage": {"completion_tokens": 32, "reasoning_tokens": 0}}
        return 200, _json.dumps(resp).encode("utf-8")

    eng = RuntimeEngine(
        settings, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "r.db", live_state_path=tmp_path / "live.json",
        busy_path=None, disable_cloud=True, use_web=False, transport=fake_transport,
    )
    eng.map_key = "fake_key_for_test"
    txt, _lat = eng._supervisor_llm_call([{"role": "user", "content": "hi"}])
    assert seen["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    d = parse_supervisor_decision(txt)
    assert d["action"] == "none" and d["reason_zh"] == "当前平稳无需调整"
