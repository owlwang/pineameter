from __future__ import annotations

import json

import pytest

from board.src.agent_tools import (
    AgentRunResult,
    ToolArgumentError,
    ToolContext,
    compact_json_for_harness,
    execute_tool,
    run_tool_agent,
    validate_and_clamp,
)


def _ctx(calls: list) -> ToolContext:
    return ToolContext(
        live_status_fn=lambda: {"running": True, "channel_name": "测试频道A"},
        recent_ads_fn=lambda n: calls.append(("recent_ads", n)) or [{"creative_id": "ad1", "n": n}],
        ad_detail_fn=lambda d: {"detail": d},
        compare_ads_fn=lambda mode, cid: {"mode": mode, "creative_id": cid, "delta_attention": 0.12},
        build_report_fn=lambda m: calls.append(("build_report", m)) or {"file": "report.json", "minutes": m},
        timeline_fn=lambda m: {"segments": [], "minutes": m},
        set_sampling_fn=lambda p: calls.append(("set_sampling", p)) or {"profile": p, "applied": True},
        highlight_fn=lambda idx: calls.append(("highlight", idx)) or {"highlighted": idx},
        export_fn=lambda scope: calls.append(("export", scope)) or {"path": f"{scope}.csv"},
    )


def test_validate_and_clamp_bounds_and_role_permissions():
    assert validate_and_clamp("get_recent_ads", {"last_n": 999}, caller="harness_voice")["last_n"] == 6
    assert validate_and_clamp("get_recent_ads", {"last_n": 999}, caller="measurement_agent")["last_n"] == 20
    assert validate_and_clamp("get_recent_ads", {"last_n": -5}, caller="measurement_agent")["last_n"] == 1
    assert validate_and_clamp("build_viewing_report", {"minutes": 500}, caller="measurement_agent")["minutes"] == 60

    with pytest.raises(ToolArgumentError):
        validate_and_clamp("control_sampling", {"profile": "turbo"}, caller="measurement_agent")
    with pytest.raises(ToolArgumentError):
        # Voice review mode (shared mic/speaker with O5) cannot change sampling parameters of live measurement
        validate_and_clamp("control_sampling", {"profile": "eco"}, caller="harness_voice")
    with pytest.raises(ToolArgumentError):
        validate_and_clamp("nonexistent_tool", {}, caller="measurement_agent")
    with pytest.raises(ToolArgumentError):
        validate_and_clamp("get_recent_ads", {"last_n": True}, caller="measurement_agent")  # bool is not valid int


def test_execute_tool_dispatch_calls_injected_callbacks():
    calls: list = []
    ctx = _ctx(calls)
    r = execute_tool("control_sampling", {"profile": "ad_focus"}, ctx)
    assert r["applied"] is True
    assert ("set_sampling", "ad_focus") in calls

    r2 = execute_tool("highlight_timeline", {"ad_index": 2}, ctx)
    assert r2 == {"highlighted": 2}


def test_compact_json_for_harness_always_valid_json_under_limit():
    huge = {
        "ads": [
            {
                "creative_id": f"ad_{i}",
                "title": "很长的中文广告标题" * 30,
                "reaction_moments": [{"label": "happy", "text": "x" * 200} for _ in range(20)],
                "viewers": [{"id": f"V{j}", "desc": "y" * 300} for j in range(8)],
            }
            for i in range(20)
        ]
    }
    for limit in (3500, 1500, 800, 200):
        out = compact_json_for_harness(huge, max_chars=limit)
        assert len(out) <= limit
        obj = json.loads(out)  # must parse cleanly (never string-truncated JSON)
        assert obj is not None


def test_tool_agent_loop_native_and_fallback_protocols():
    # 1) Native OpenAI tool_calls path
    responses = [
        {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_recent_ads", "arguments": "{\"last_n\": 2}"}}]},
        {"content": "最近广告平均注意力占比是 80%。", "tool_calls": None},
    ]
    idx = {"i": 0}

    def chat_native(msgs):
        r = responses[min(idx["i"], len(responses) - 1)]
        idx["i"] += 1
        return r

    calls: list = []
    res = run_tool_agent(chat_native, [{"role": "user", "content": "最近广告怎样"}], _ctx(calls), max_rounds=4)
    assert res.text == "最近广告平均注意力占比是 80%。"
    assert ("recent_ads", 2) in calls
    assert res.tool_trace and res.reached_round_limit is False

    # 2) JSON fallback protocol (for models without native tools parameter)
    fb_resps = [
        {"content": '{"tool_call": {"name": "control_sampling", "arguments": {"profile": "ad_focus"}}}'},
        {"content": "已切换到广告重点观察档位。"},
    ]
    idx2 = {"i": 0}

    def chat_fb(msgs):
        r = fb_resps[min(idx2["i"], len(fb_resps) - 1)]
        idx2["i"] += 1
        return r

    calls2: list = []
    res2 = run_tool_agent(chat_fb, [{"role": "user", "content": "接下来重点测广告"}], _ctx(calls2), max_rounds=3)
    assert res2.text == "已切换到广告重点观察档位。"
    assert ("set_sampling", "ad_focus") in calls2

    # 3) Infinite tool-call loop capped by max_rounds
    def chat_loop(msgs):
        return {"content": "", "tool_calls": [{"id": "x", "type": "function", "function": {"name": "get_live_status", "arguments": "{}"}}]}

    res3 = run_tool_agent(chat_loop, [{"role": "user", "content": "状态"}], _ctx([]), max_rounds=3)
    assert res3.reached_round_limit is True and res3.rounds == 3
    assert len(res3.tool_trace) == 3


def test_tool_agent_survives_tool_exceptions_and_reports_error_to_model():
    seen_tool_msgs = []

    def chat(msgs):
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        if tool_msgs and len(seen_tool_msgs) < len(tool_msgs):
            seen_tool_msgs.extend(tool_msgs[len(seen_tool_msgs):])
            return {"content": "当前无法调整采样（前台未运行）。"}
        return {"content": "", "tool_calls": [{"id": "e1", "type": "function", "function": {"name": "control_sampling", "arguments": '{"profile":"eco"}'}}]}

    ctx = ToolContext(
        live_status_fn=lambda: {},
        recent_ads_fn=lambda n: [],
        ad_detail_fn=lambda d: {},
        compare_ads_fn=lambda m, c: {},
        build_report_fn=lambda m: {},
        set_sampling_fn=None,  # not running -> raises ToolArgumentError inside execute_tool
    )
    res = run_tool_agent(chat, [{"role": "user", "content": "切省电"}], ctx, max_rounds=3)
    assert res.text.startswith("当前无法调整采样")
    assert seen_tool_msgs and '"ok":false' in seen_tool_msgs[0]["content"]
