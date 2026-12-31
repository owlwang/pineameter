from __future__ import annotations

"""MiniCPM5 active measurement supervisor: proposes tuning decisions, Python guardrails enforce safety.

Pure stdlib module (no maix imports at module top level) so it runs both inside the board bundle and in Mac unit tests.
One decision cycle makes exactly ONE text LLM call (no multi-round tool loops -> predictable quota cost).
Tool execution is always delegated through injected `tool_exec_fn` backed by agent_tools.execute_tool.
"""

import time
from typing import Any, Callable, Mapping


SUPERVISOR_SYSTEM_PROMPT = (
    "你是家庭电视收视测量系统的主动调参大脑（MiniCPM）。你负责根据最近真实统计决定下一步观测策略。\n"
    "你可以调整的参数：\n"
    "- sample_interval_s：本地几何/深度/人脸采样间隔，允许 2~15 秒（越小本地看得越密，越大越省电）。\n"
    "- vlm_interval_s：云端 MiniCPM-V 视觉复核间隔，允许 3~30 秒（越小语义标签越新鲜，越大越省云端配额）。\n"
    "- dwell_s：首次驻留确认秒数，允许 0~30 秒（过滤路人后再启动云端 VLM）。\n"
    "- ai_isp：暗光 AI 画质增强档位，取 \"off\" / \"auto\" / \"on\"（启动时一次定档，运行中下发保存到下次启动生效，不在运行中重开相机或模型）。开启后模型走 VNPU 切片降噪（同曝光噪点可降约七成），推理略慢。昏暗噪多建议 \"on\" 或 \"auto\"，亮光建议 \"off\" 或 \"auto\"。\n"
    "- 也可以直接给 profile 切预设档（normal 常规 / ad_focus 加密观察 / eco 省电），或直接保持现状。\n"
    "决策原则：\n"
    "1) 当前参数已经合适时不要为了改而改，action 用 none。\n"
    "2) 在场观众多、手机分心上升、视线/姿势波动大、信息陈旧时倾向缩短间隔（如本地 3~4s、VLM 4~6s）。\n"
    "3) 状态长期平稳、坐姿稳定看屏幕时用正常或略慢节奏省配额（如本地 5~8s、VLM 10~15s）。\n"
    "4) 注意人工手动接管期内不要建议改采样频率。\n"
    "严格只输出一个 JSON 对象，不要 Markdown 围栏：\n"
    '{"action":"none|tune|set_profile|highlight","sample_interval_s":数值或null,"vlm_interval_s":数值或null,'
    '"dwell_s":数值或null,"ai_isp":null,"profile":null,"ad_index":0,"reason_zh":"不超过45字的具体理由","confidence":0.0到1.0}'
)


def default_supervisor_config(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    base = {
        "enabled": True,
        "interval_s": 60.0,
        "initial_delay_s": 35.0,
        "tune_cooldown_s": 60.0,
        "ai_isp_cooldown_s": 300.0,
        "switch_cooldown_s": 60.0,
        "manual_override_s": 180.0,
        "window_seconds": 120,
        "min_confidence": 0.55,
        "max_runs_per_session": 100,
    }
    if isinstance(settings, Mapping) and isinstance(settings.get("supervisor"), Mapping):
        for k, v in settings["supervisor"].items():
            if k in base and isinstance(v, (bool, int, float)):
                base[k] = v
    base["interval_s"] = max(20.0, min(600.0, float(base["interval_s"])))
    base["initial_delay_s"] = max(5.0, min(300.0, float(base["initial_delay_s"])))
    base["window_seconds"] = max(30, min(600, int(base["window_seconds"])))
    base["max_runs_per_session"] = max(1, min(1000, int(base["max_runs_per_session"])))
    return base


def parse_supervisor_decision(raw_text: str) -> dict[str, Any]:
    from .vlm_client import extract_json_object

    obj = extract_json_object(str(raw_text or ""))
    action_raw = str(obj.get("action") or "none").strip().lower()
    alias = {
        "keep": "none", "保持": "none", "保持现状": "none", "do_nothing": "none",
        "switch": "set_profile", "profile": "set_profile", "control_sampling": "set_profile",
        "tune_sampling": "tune", "adjust": "tune", "调参": "tune",
        "mark": "highlight", "highlight_timeline": "highlight", "高亮": "highlight",
    }
    action = alias.get(action_raw, action_raw)
    if action not in ("none", "tune", "set_profile", "highlight"):
        action = "none"

    def opt_float(name: str) -> float | None:
        v = obj.get(name)
        if v is None or isinstance(v, bool):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f and abs(f) != float("inf") else None

    prof_raw = obj.get("profile")
    profile = str(prof_raw).strip() if isinstance(prof_raw, str) and str(prof_raw).strip() in ("normal", "ad_focus", "eco") else None
    from .vision_front import normalize_ai_isp_mode

    ai_isp = normalize_ai_isp_mode(obj.get("ai_isp")) if obj.get("ai_isp") is not None else None
    try:
        ad_index = int(obj.get("ad_index") or 0)
    except (TypeError, ValueError):
        ad_index = 0
    ad_index = max(0, min(200, ad_index))
    try:
        conf = float(obj.get("confidence", 0.6))
    except (TypeError, ValueError):
        conf = 0.6
    conf = max(0.0, min(1.0, conf)) if conf == conf else 0.6
    reason = str(obj.get("reason_zh") or obj.get("reason") or "未给出具体理由").strip().replace("\n", " ")[:120]

    # If model gave numeric tuning fields under action=none, honor the structured intent when explicit numbers present
    has_nums = any(opt_float(k) is not None for k in ("sample_interval_s", "vlm_interval_s", "dwell_s"))
    if action == "none" and has_nums and action_raw not in ("none", "keep", "保持", "保持现状"):
        action = "tune"
    if action == "none" and ai_isp is not None:
        action = "tune"
    if action == "set_profile" and profile is None:
        action = "none"
        reason += "（预设档位名无效，护栏改为保持）"

    return {
        "action": action,
        "sample_interval_s": opt_float("sample_interval_s"),
        "vlm_interval_s": opt_float("vlm_interval_s"),
        "dwell_s": opt_float("dwell_s"),
        "ai_isp": ai_isp,
        "profile": profile,
        "ad_index": ad_index,
        "reason_zh": reason,
        "confidence": round(conf, 4),
    }


def plan_guarded_action(
    parsed: Mapping[str, Any],
    *,
    current_profile: str,
    cur_sample_s: float,
    cur_vlm_s: float,
    cur_dwell_s: float,
    now_mono: float,
    last_tune_mono: float,
    last_switch_mono: float,
    tune_cooldown_s: float = 60.0,
    switch_cooldown_s: float = 60.0,
    min_confidence: float = 0.55,
    manual_override_until_mono: float = 0.0,
    last_highlight_idx: int | None = None,
    last_highlight_mono: float = -1e9,
    cur_ai_isp: str = "off",
    last_ai_isp_mono: float = -1e9,
    ai_isp_cooldown_s: float = 300.0,
) -> dict[str, Any]:
    """Pure guardrail planner: turns raw model proposal into safe executable plan (or none)."""
    raw_action = str(parsed.get("action") or "none")
    reason = str(parsed.get("reason_zh") or "")
    conf = float(parsed.get("confidence", 0.6))
    guard_notes: list[str] = []

    def _none(note: str) -> dict[str, Any]:
        guard_notes.append(note)
        return {
            "action": "none", "tool_name": None, "tool_args": {}, "guard_notes": list(guard_notes),
        }

    if raw_action == "none":
        return {"action": "none", "tool_name": None, "tool_args": {}, "guard_notes": []}

    if raw_action in ("tune", "set_profile") and now_mono < manual_override_until_mono:
        remain = max(1, int(round(manual_override_until_mono - now_mono)))
        return _none(f"人工手动接管保护中（还需 {remain}s 恢复自动调参）")

    if raw_action == "highlight":
        if conf < min_confidence:
            return _none(f"高亮建议置信度 {conf:.2f} 低于阈值 {min_confidence}")
        ad_idx = max(0, min(200, int(parsed.get("ad_index") or 0)))
        if last_highlight_idx == ad_idx and (now_mono - last_highlight_mono) < 90.0:
            return _none(f"区间 #{ad_idx} 近期已高亮，去重跳过")
        return {
            "action": "highlight",
            "tool_name": "highlight_timeline",
            "tool_args": {"ad_index": ad_idx},
            "guard_notes": [],
        }

    if raw_action == "tune":
        from .vision_front import normalize_ai_isp_mode

        raw_s = parsed.get("sample_interval_s")
        raw_v = parsed.get("vlm_interval_s")
        raw_d = parsed.get("dwell_s")
        raw_isp = parsed.get("ai_isp")
        ai_isp_val = normalize_ai_isp_mode(raw_isp) if raw_isp is not None else None

        s_val = max(2.0, min(15.0, float(raw_s))) if raw_s is not None else None
        v_val = max(3.0, min(30.0, float(raw_v))) if raw_v is not None else None
        d_val = max(0.0, min(30.0, float(raw_d))) if raw_d is not None else None
        if (raw_s is not None and s_val != raw_s) or (raw_v is not None and v_val != raw_v) or (raw_d is not None and d_val != raw_d):
            guard_notes.append("超界数值已按硬边界截断（几何2-15s、VLM3-30s、驻留0-30s）")

        eff_s = s_val if s_val is not None else cur_sample_s
        eff_v = v_val if v_val is not None else (cur_vlm_s if s_val is None else max(cur_vlm_s, s_val))
        if eff_v < eff_s:
            eff_v = eff_s
            guard_notes.append("VLM 间隔自动对齐为不小于本地几何间隔")
        eff_v = round(max(3.0, min(30.0, eff_v)), 2)
        eff_s = round(eff_s, 2)
        if d_val is None:
            d_val = round(cur_dwell_s, 2)
        else:
            d_val = round(d_val, 2)

        freq_changed = (s_val is not None and abs(eff_s - cur_sample_s) >= 0.3) or (v_val is not None and abs(eff_v - cur_vlm_s) >= 0.5)
        dwell_changed = d_val is not None and abs(d_val - cur_dwell_s) >= 1.0
        cur_isp_norm = normalize_ai_isp_mode(cur_ai_isp) or "off"
        ai_isp_changed = ai_isp_val is not None and ai_isp_val != cur_isp_norm

        if not freq_changed and not dwell_changed and not ai_isp_changed:
            return _none("目标参数与当前参数基本一致，归为保持现状")

        # Independent cooldowns: strip cooled-down dimension when another valid dimension can still change
        if ai_isp_changed and (now_mono - last_ai_isp_mono) < ai_isp_cooldown_s:
            remain_i = max(1, int(round(ai_isp_cooldown_s - (now_mono - last_ai_isp_mono))))
            guard_notes.append(f"AI ISP 切换冷却中（还需 {remain_i}s），本次不动 AI ISP")
            ai_isp_changed = False
            ai_isp_val = None

        if freq_changed and (now_mono - last_tune_mono) < tune_cooldown_s:
            remain = int(round(tune_cooldown_s - (now_mono - last_tune_mono)))
            if ai_isp_changed:
                guard_notes.append(f"采样调参防抖冷却中（还需 {remain}s），本次仅调整 AI ISP")
                freq_changed = False
                dwell_changed = False
                s_val = v_val = d_val = None
            else:
                return _none(f"调参防抖冷却中（还需 {remain}s）")

        if not freq_changed and not dwell_changed and not ai_isp_changed:
            return _none("冷却过滤后无可执行变更")
        if conf < min_confidence:
            return _none(f"调参置信度 {conf:.2f} 低于阈值 {min_confidence}，未执行")

        # If preset is switched away from custom defaults when only vlm/dwell given, preserve current effective geom
        args: dict[str, Any] = {}
        if freq_changed:
            if s_val is not None or (current_profile != "custom" and v_val is not None):
                args["sample_interval_s"] = eff_s
            if v_val is not None:
                args["vlm_interval_s"] = max(eff_v, args.get("sample_interval_s", cur_sample_s))
        if dwell_changed:
            args["dwell_s"] = d_val
        if ai_isp_changed and ai_isp_val is not None:
            args["ai_isp"] = ai_isp_val
        if not args:
            return _none("无可执行的有效参数变更")

        return {
            "action": "tune",
            "tool_name": "tune_sampling",
            "tool_args": args,
            "guard_notes": guard_notes,
        }

    if raw_action == "set_profile":
        prof = str(parsed.get("profile") or "")
        if prof not in ("normal", "ad_focus", "eco"):
            return _none("预设档位名非法")
        if prof == current_profile:
            return _none(f"当前已经是 {prof} 档，保持现状")
        if (now_mono - last_switch_mono) < switch_cooldown_s:
            remain = int(round(switch_cooldown_s - (now_mono - last_switch_mono)))
            return _none(f"切档冷却中（还需 {remain}s）")
        if conf < min_confidence:
            return _none(f"切档置信度 {conf:.2f} 低于阈值 {min_confidence}")
        return {
            "action": "set_profile",
            "tool_name": "control_sampling",
            "tool_args": {"profile": prof},
            "guard_notes": guard_notes,
        }

    return _none(f"未知动作 {raw_action} 被忽略")


def build_supervisor_user_prompt(summary: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
    recent_lines = []
    for d in (ctx.get("recent_decisions") or [])[-3:]:
        recent_lines.append(f"- [{d.get('t_wall')}] 动作={d.get('action')} 参数={d.get('applied_args') or {}} 理由={d.get('reason_zh')}")
    recent_text = "\n".join(recent_lines) if recent_lines else "（本次 session 尚无历史决策）"
    return (
        f"窗口范围：{summary.get('label')}（覆盖 {summary.get('seconds_buckets')} 个秒桶）\n"
        f"平均在场人数：{summary.get('avg_present_people')}，平均面向屏幕人数：{summary.get('avg_facing_tv_people')}\n"
        f"在场总观众·秒：{ctx.get('present_person_s')}，面向屏幕观众·秒：{ctx.get('facing_tv_person_s')}，看手机观众·秒：{ctx.get('phone_person_s')}\n"
        f"姿势分布：{summary.get('posture_distribution')}，视线分布：{summary.get('gaze_distribution')}\n"
        f"声场状态：{ctx.get('sound_label')}（VAD激活={ctx.get('vad_active')}），当前采样档位：{ctx.get('profile')}\n"
        f"当前生效参数：本地几何间隔 {ctx.get('sample_interval_s')}s、MiniCPM-V 复核间隔 {ctx.get('vlm_interval_s')}s、驻留门槛 {ctx.get('dwell_s')}s\n"
        f"AI ISP 暗光画质增强：当前模式 {ctx.get('ai_isp', 'auto')}（管线实际={'开' if ctx.get('ai_isp_active') else '关'}，相机当前曝光 {ctx.get('exposure_ms')}ms（弱光一般≥35ms、亮光约10ms），画面亮度均值 {ctx.get('ambient_luma')}）\n"
        f"门控状态：{ctx.get('dwell_state')}（allow_vlm={ctx.get('allow_vlm')}），最近2分钟窗口模型调用成功情况：{ctx.get('vlm_brief')}\n"
        f"人工接管保护状态：{ctx.get('manual_override_text')}\n"
        f"最近几次你的历史决策（避免短时间重复改来改去）：\n{recent_text}\n"
        "请基于以上真实数据给出下一步调参 JSON（只输出 JSON）。"
    )


class AgentSupervisor:
    """Stateful but transport-agnostic supervisor loop body (inject llm_fn & tool_exec_fn)."""

    def __init__(self, settings: Mapping[str, Any] | None = None, model_name: str = "MiniCPM5-2B"):
        self.cfg = default_supervisor_config(settings)
        self.enabled = bool(self.cfg["enabled"])
        self.interval_s = float(self.cfg["interval_s"])
        self.model_name = str(model_name or "MiniCPM5-2B")

        self.runs = 0
        self.ok_calls = 0
        self.fail_calls = 0
        self.skipped_no_viewer = 0
        self.skipped_paused = 0
        self.skipped_manual_override = 0
        self.applied_actions = 0
        self.blocked_by_guard = 0

        self.busy = False
        self.last_error = ""
        self.started_mono = time.monotonic()
        self.next_due_mono = self.started_mono + float(self.cfg["initial_delay_s"])
        self.last_run_mono = 0.0
        self.last_tune_mono = -1e9
        self.last_ai_isp_mono = -1e9
        self.last_switch_mono = -1e9
        self.last_highlight_idx: int | None = None
        self.last_highlight_mono = -1e9
        self.last_decision: dict[str, Any] | None = None
        self.decisions: list[dict[str, Any]] = []

    def set_enabled(self, enabled: bool, interval_s: float | None = None, run_soon: bool = True) -> dict[str, Any]:
        self.enabled = bool(enabled)
        if interval_s is not None:
            self.interval_s = max(20.0, min(600.0, float(interval_s)))
        if run_soon and self.enabled:
            self.next_due_mono = time.monotonic() + 2.0
        return self.snapshot()

    def snapshot(self, now_mono: float | None = None) -> dict[str, Any]:
        nm = time.monotonic() if now_mono is None else now_mono
        remain_next = max(0.0, self.next_due_mono - nm) if self.enabled else None
        return {
            "enabled": self.enabled,
            "interval_s": round(self.interval_s, 1),
            "next_in_s": round(remain_next, 1) if remain_next is not None else None,
            "model": self.model_name,
            "runs": self.runs,
            "ok_calls": self.ok_calls,
            "fail_calls": self.fail_calls,
            "skipped_no_viewer": self.skipped_no_viewer,
            "skipped_manual_override": self.skipped_manual_override,
            "applied_actions": self.applied_actions,
            "blocked_by_guard": self.blocked_by_guard,
            "max_runs_per_session": int(self.cfg["max_runs_per_session"]),
            "busy": self.busy,
            "last_error": self.last_error,
            "decisions": list(reversed(self.decisions[-10:])),
        }

    def record_skip(self, kind: str, now_mono: float | None = None) -> None:
        nm = time.monotonic() if now_mono is None else now_mono
        if kind == "no_viewer":
            self.skipped_no_viewer += 1
        elif kind == "manual_override":
            self.skipped_manual_override += 1
        self.next_due_mono = nm + self.interval_s

    def execute_step(
        self,
        *,
        summary: Mapping[str, Any],
        ctx: Mapping[str, Any],
        llm_fn: Callable[[list[dict[str, Any]]], tuple[str, float]],
        tool_exec_fn: Callable[[str, dict[str, Any], str], Any],
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Run one complete decision cycle. Always releases busy flag; never applies unsafe actions."""
        nm = time.monotonic() if now_mono is None else now_mono
        self.next_due_mono = nm + self.interval_s
        if self.runs >= int(self.cfg["max_runs_per_session"]):
            return {"ok": False, "skipped": "budget_reached", "error": "达到本 session 主动决策调用预算上限"}

        manual_until = float(ctx.get("manual_override_until_mono") or 0.0)
        self.busy = True
        t0 = time.monotonic()
        try:
            msgs = [
                {"role": "system", "content": SUPERVISOR_SYSTEM_PROMPT},
                {"role": "user", "content": build_supervisor_user_prompt(summary, ctx)},
            ]
            self.runs += 1
            self.last_run_mono = nm
            try:
                raw_text, lat_ms = llm_fn(msgs)
            except Exception as exc:
                self.fail_calls += 1
                self.last_error = f"{type(exc).__name__}: {str(exc)[:80]}"
                entry = {
                    "ok": False, "t_wall": time.strftime("%H:%M:%S"), "ts_ms": int(time.time() * 1000),
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1), "action": "error",
                    "raw_action": "error", "reason_zh": f"MiniCPM5 决策请求失败：{self.last_error}",
                    "guard_notes": [], "applied_args": {}, "tool_result": None, "executed_action": False,
                }
                self.decisions.append(entry)
                self.decisions = self.decisions[-40:]
                self.last_decision = entry
                return entry

            self.ok_calls += 1
            self.last_error = ""
            try:
                parsed = parse_supervisor_decision(raw_text)
            except Exception as exc:
                entry = {
                    "ok": False, "t_wall": time.strftime("%H:%M:%S"), "ts_ms": int(time.time() * 1000),
                    "latency_ms": round(float(lat_ms), 1), "action": "parse_error",
                    "raw_action": "parse_error", "reason_zh": f"决策 JSON 解析失败已忽略：{type(exc).__name__}",
                    "guard_notes": [], "applied_args": {}, "tool_result": None, "executed_action": False,
                    "raw_preview": raw_text[:200],
                }
                self.decisions.append(entry)
                self.decisions = self.decisions[-40:]
                self.last_decision = entry
                return entry

            plan = plan_guarded_action(
                parsed,
                current_profile=str(ctx.get("profile") or "normal"),
                cur_sample_s=float(ctx.get("sample_interval_s") or 5.0),
                cur_vlm_s=float(ctx.get("vlm_interval_s") or 5.0),
                cur_dwell_s=float(ctx.get("dwell_s") or 10.0),
                now_mono=nm,
                last_tune_mono=self.last_tune_mono,
                last_switch_mono=self.last_switch_mono,
                tune_cooldown_s=float(self.cfg["tune_cooldown_s"]),
                switch_cooldown_s=float(self.cfg["switch_cooldown_s"]),
                min_confidence=float(self.cfg["min_confidence"]),
                manual_override_until_mono=manual_until,
                last_highlight_idx=self.last_highlight_idx,
                last_highlight_mono=self.last_highlight_mono,
                cur_ai_isp=str(ctx.get("ai_isp") or "auto"),
                last_ai_isp_mono=self.last_ai_isp_mono,
                ai_isp_cooldown_s=float(self.cfg.get("ai_isp_cooldown_s", 300.0)),
            )
            if plan["guard_notes"]:
                self.blocked_by_guard += 1

            tool_result = None
            executed_action = False
            if plan["tool_name"] and plan["action"] in ("tune", "set_profile", "highlight"):
                try:
                    tool_result = tool_exec_fn(plan["tool_name"], plan["tool_args"], "supervisor")
                    executed_action = bool(isinstance(tool_result, Mapping) and tool_result.get("ok", True))
                    if executed_action:
                        self.applied_actions += 1
                        if plan["action"] == "tune":
                            if any(k in plan["tool_args"] for k in ("sample_interval_s", "vlm_interval_s", "dwell_s")):
                                self.last_tune_mono = nm
                            if "ai_isp" in plan["tool_args"]:
                                self.last_ai_isp_mono = nm
                        elif plan["action"] == "set_profile":
                            self.last_switch_mono = nm
                        elif plan["action"] == "highlight":
                            self.last_highlight_mono = nm
                            self.last_highlight_idx = int(plan["tool_args"].get("ad_index", 0))
                except Exception as exc:
                    tool_result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}

            entry = {
                "ok": True,
                "t_wall": time.strftime("%H:%M:%S"),
                "ts_ms": int(time.time() * 1000),
                "latency_ms": round(float(lat_ms), 1),
                "action": plan["action"],
                "raw_action": parsed["action"],
                "raw_args": {k: parsed.get(k) for k in ("profile", "sample_interval_s", "vlm_interval_s", "dwell_s", "ai_isp", "ad_index") if parsed.get(k) is not None},
                "applied_args": plan["tool_args"],
                "reason_zh": parsed["reason_zh"],
                "guard_notes": plan["guard_notes"],
                "tool_name": plan["tool_name"],
                "tool_result": tool_result if not isinstance(tool_result, Mapping) else {k: tool_result.get(k) for k in ("ok", "profile", "sample_interval_s", "vlm_interval_s", "dwell_before_vlm_s", "ai_isp", "ai_isp_active", "ai_isp_pending", "restart_ms", "deferred_to_next_start", "next_start_ai_isp_on", "highlight_ad_index", "error") if k in tool_result},
                "executed_action": executed_action,
                "confidence": parsed["confidence"],
            }
            self.decisions.append(entry)
            self.decisions = self.decisions[-40:]
            self.last_decision = entry
            return entry
        finally:
            self.busy = False
