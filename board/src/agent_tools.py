from __future__ import annotations

"""Agent tool specifications, bounded validation, compact JSON output and tool-call loop.

Pure Python (no maix). Side effects go through injected ToolContext callbacks.
"""

from dataclasses import dataclass, field
import json
import math
from typing import Any, Callable, Mapping


class ToolArgumentError(ValueError):
    pass


PROFILES = {"normal", "ad_focus", "eco"}

_HARNESS_TOOLS = {
    "get_live_status",
    "get_recent_ads",
    "get_ad_detail",
    "compare_ads",
    "build_viewing_report",
}

_AGENT_EXTRA_TOOLS = {
    "get_content_timeline",
    "control_sampling",
    "tune_sampling",
    "highlight_timeline",
    "export_report",
}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_live_status",
            "description": "查询当前或暂停前最后的频道、正在播出的节目/广告、在场人数与各人的姿态、视线和表情状态",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_ads",
            "description": "查询最近 N 条广告的在场率、面向屏幕时长占比、姿态和表情反应摘要",
            "parameters": {
                "type": "object",
                "properties": {"last_n": {"type": "integer", "minimum": 1, "maximum": 6, "default": 3}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ad_detail",
            "description": "按序号或品牌查询某一条广告的详细指标、看手机时段与表情反应时间点",
            "parameters": {
                "type": "object",
                "properties": {
                    "ad_index": {"type": "integer", "minimum": 0, "maximum": 200},
                    "brand": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_ads",
            "description": "对比两条广告的关键注意力指标差值，或比较同一广告多次播放的疲劳变化",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["last_two", "same_creative_wearout"], "default": "last_two"},
                    "creative_id": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_viewing_report",
            "description": "汇总最近 N 分钟的收视与广告报告，写入导出目录并返回简短摘要",
            "parameters": {
                "type": "object",
                "properties": {"minutes": {"type": "integer", "minimum": 1, "maximum": 60, "default": 15}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_content_timeline",
            "description": "查询过去 N 分钟播放过的频道、节目、广告与静音时间分段",
            "parameters": {
                "type": "object",
                "properties": {"minutes": {"type": "integer", "minimum": 1, "maximum": 60, "default": 10}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_sampling",
            "description": "切换测量采样档位：normal 常规，ad_focus 重点观察广告（加密观察），eco 省电省配额",
            "parameters": {
                "type": "object",
                "properties": {"profile": {"type": "string", "enum": ["normal", "ad_focus", "eco"]}},
                "required": ["profile"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tune_sampling",
            "description": "精细调整测量参数：本地几何间隔 2~15s、云端 MiniCPM-V 复核间隔 3~30s、首次驻留确认 0~30s、暗光 AI 画质增强 ai_isp（off 关闭 / auto 启动时按曝光自动判弱光 / on 开启 NPU 降噪）。至少给一个字段；VLM 间隔不小于本地间隔；ai_isp 启动时一次定档，运行中修改仅保存到下次启动生效，不在运行中重开相机或切换 NPU 切片。",
            "parameters": {
                "type": "object",
                "properties": {
                    "sample_interval_s": {"type": "number", "minimum": 2.0, "maximum": 15.0},
                    "vlm_interval_s": {"type": "number", "minimum": 3.0, "maximum": 30.0},
                    "dwell_s": {"type": "number", "minimum": 0.0, "maximum": 30.0},
                    "ai_isp": {"type": "string", "enum": ["off", "auto", "on"]},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "highlight_timeline",
            "description": "在屏幕与 Web 看板上高亮指定广告序号或内容标签对应的时间段",
            "parameters": {
                "type": "object",
                "properties": {"ad_index": {"type": "integer", "minimum": 0, "maximum": 200}},
                "required": ["ad_index"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_report",
            "description": "导出指定范围的 CSV/JSON 调研数据文件",
            "parameters": {
                "type": "object",
                "properties": {"scope": {"type": "string", "enum": ["segments", "viewer_seconds", "ad_reports"], "default": "ad_reports"}},
                "required": [],
            },
        },
    },
]


def tool_by_name(name: str) -> dict[str, Any] | None:
    for spec in TOOL_SPECS:
        if spec["function"]["name"] == name:
            return spec
    return None


def _as_int(value: Any, field_name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolArgumentError(f"{field_name} 必须是整数")
    return int(value)


def validate_and_clamp(name: str, arguments: Any, caller: str = "measurement_agent") -> dict[str, Any]:
    spec = tool_by_name(name)
    if spec is None:
        raise ToolArgumentError(f"未知工具: {name}")
    if caller == "harness_voice":
        if name not in _HARNESS_TOOLS:
            raise ToolArgumentError(f"语音复盘模式不允许调用工具: {name}")
    elif caller == "measurement_agent":
        if name not in (_HARNESS_TOOLS | _AGENT_EXTRA_TOOLS):
            raise ToolArgumentError(f"当前模式不允许调用工具: {name}")
    else:
        raise ToolArgumentError(f"未知调用方: {caller}")

    if arguments is None:
        args: dict[str, Any] = {}
    elif isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            raise ToolArgumentError(f"工具 {name} 的 arguments 不是合法 JSON") from None
        if not isinstance(parsed, dict):
            raise ToolArgumentError(f"工具 {name} 参数必须是 JSON 对象")
        args = parsed
    elif isinstance(arguments, Mapping):
        args = dict(arguments)
    else:
        raise ToolArgumentError(f"工具 {name} 参数必须是对象")

    out: dict[str, Any] = {}
    if name == "get_recent_ads":
        hi = 6 if caller == "harness_voice" else 20
        n = _as_int(args.get("last_n"), "last_n", 3)
        out["last_n"] = max(1, min(hi, n))
    elif name == "get_ad_detail":
        if "ad_index" in args and args["ad_index"] is not None:
            idx = _as_int(args.get("ad_index"), "ad_index", 0)
            out["ad_index"] = max(0, min(200, idx))
        if "brand" in args and args["brand"] is not None:
            if not isinstance(args["brand"], str):
                raise ToolArgumentError("brand 必须是字符串")
            out["brand"] = args["brand"][:40]
        if not out:
            out["ad_index"] = 0
    elif name == "compare_ads":
        mode = str(args.get("mode") or "last_two")
        if mode not in ("last_two", "same_creative_wearout"):
            raise ToolArgumentError("compare_ads.mode 只能是 last_two 或 same_creative_wearout")
        out["mode"] = mode
        if args.get("creative_id") is not None:
            out["creative_id"] = str(args["creative_id"])[:64]
    elif name == "build_viewing_report":
        out["minutes"] = max(1, min(60, _as_int(args.get("minutes"), "minutes", 15)))
    elif name == "get_content_timeline":
        out["minutes"] = max(1, min(60, _as_int(args.get("minutes"), "minutes", 10)))
    elif name == "control_sampling":
        profile = args.get("profile")
        if profile not in PROFILES:
            raise ToolArgumentError(f"采样档位必须是 {sorted(PROFILES)} 之一")
        out["profile"] = profile
    elif name == "tune_sampling":
        for key, lo, hi in (("sample_interval_s", 2.0, 15.0), ("vlm_interval_s", 3.0, 30.0), ("dwell_s", 0.0, 30.0)):
            if key in args and args[key] is not None:
                v = args[key]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                    raise ToolArgumentError(f"{key} 必须是有限数值")
                out[key] = round(max(lo, min(hi, float(v))), 2)
        if "ai_isp" in args and args["ai_isp"] is not None:
            from .vision_front import normalize_ai_isp_mode

            m = normalize_ai_isp_mode(args["ai_isp"])
            if m is None:
                raise ToolArgumentError("ai_isp 只能是 off / auto / on 之一")
            out["ai_isp"] = m
        if not out:
            raise ToolArgumentError("tune_sampling 至少需要 sample_interval_s / vlm_interval_s / dwell_s / ai_isp 之一")
        if "sample_interval_s" in out and "vlm_interval_s" in out and out["vlm_interval_s"] < out["sample_interval_s"]:
            out["vlm_interval_s"] = out["sample_interval_s"]
    elif name == "highlight_timeline":
        idx = _as_int(args.get("ad_index"), "ad_index", None)  # type: ignore[arg-type]
        if idx is None or idx < 0 or idx > 200:
            raise ToolArgumentError("highlight_timeline.ad_index 必须在 0..200")
        out["ad_index"] = idx
    elif name == "export_report":
        scope = str(args.get("scope") or "ad_reports")
        if scope not in ("segments", "viewer_seconds", "ad_reports"):
            raise ToolArgumentError("export scope 非法")
        out["scope"] = scope
    return out


@dataclass
class ToolContext:
    """Injected callbacks so pure dispatch never imports storage/server directly in tests."""

    live_status_fn: Callable[[], Any]
    recent_ads_fn: Callable[[int], Any]
    ad_detail_fn: Callable[[dict[str, Any]], Any]
    compare_ads_fn: Callable[[str, str | None], Any]
    build_report_fn: Callable[[int], Any]
    timeline_fn: Callable[[int], Any] | None = None
    set_sampling_fn: Callable[[str], Any] | None = None
    tune_sampling_fn: Callable[[dict[str, Any]], Any] | None = None
    highlight_fn: Callable[[int], Any] | None = None
    export_fn: Callable[[str], Any] | None = None


def execute_tool(name: str, arguments: Any, ctx: ToolContext, caller: str = "measurement_agent") -> Any:
    args = validate_and_clamp(name, arguments, caller=caller)
    if name == "get_live_status":
        return ctx.live_status_fn()
    if name == "get_recent_ads":
        return ctx.recent_ads_fn(args["last_n"])
    if name == "get_ad_detail":
        return ctx.ad_detail_fn(args)
    if name == "compare_ads":
        return ctx.compare_ads_fn(args["mode"], args.get("creative_id"))
    if name == "build_viewing_report":
        return ctx.build_report_fn(args["minutes"])
    if name == "get_content_timeline":
        if ctx.timeline_fn is None:
            raise ToolArgumentError("当前运行实例未提供 get_content_timeline 支持")
        return ctx.timeline_fn(args["minutes"])
    if name == "control_sampling":
        if ctx.set_sampling_fn is None:
            raise ToolArgumentError("前台测量未运行，无法实时调整采样档位")
        return ctx.set_sampling_fn(args["profile"])
    if name == "tune_sampling":
        if ctx.tune_sampling_fn is None:
            raise ToolArgumentError("前台测量未运行，无法调整采样参数")
        return ctx.tune_sampling_fn(args)
    if name == "highlight_timeline":
        if ctx.highlight_fn is None:
            raise ToolArgumentError("前台测量未运行，无法高亮实时屏幕")
        return ctx.highlight_fn(args["ad_index"])
    if name == "export_report":
        if ctx.export_fn is None:
            raise ToolArgumentError("当前运行实例未提供导出能力")
        return ctx.export_fn(args["scope"])
    raise ToolArgumentError(f"未实现的工具: {name}")


def compact_json_for_harness(data: Any, max_chars: int = 3500) -> str:
    """Return valid JSON string with len <= max_chars by shrinking content, never slicing syntax."""
    max_chars = max(64, int(max_chars))

    def enc(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

    direct = enc(data)
    if len(direct) <= max_chars:
        return direct

    # Work on mutable copy for dict/list structures
    work = json.loads(json.dumps(data, ensure_ascii=False))

    def shrink_lists(obj: Any, keep_n: int) -> Any:
        if isinstance(obj, list):
            return [shrink_lists(x, keep_n) for x in obj[:keep_n]]
        if isinstance(obj, dict):
            return {k: shrink_lists(v, keep_n) for k, v in obj.items()}
        if isinstance(obj, str) and len(obj) > 120:
            return obj[:117] + "..."
        return obj

    for keep_n in (10, 5, 3, 2, 1):
        cand = shrink_lists(work, keep_n)
        s = enc(cand)
        if len(s) <= max_chars:
            return s

    # Drop verbose optional keys progressively
    drop_keys_order = ("reaction_moments", "ambiguous_candidates", "raw", "model_annotation", "viewers", "segments")
    minimal = shrink_lists(work, 1)
    for key in drop_keys_order:
        if isinstance(minimal, dict):
            minimal = {k: v for k, v in minimal.items() if k != key}
            if isinstance(minimal.get("ads"), list):
                minimal["ads"] = [
                    {kk: vv for kk, vv in item.items() if kk not in ("reaction_moments", "viewers")} if isinstance(item, dict) else item
                    for item in minimal["ads"]
                ]
        s = enc({"summary": minimal}) if isinstance(minimal, dict) else enc(minimal)
        if len(s) <= max_chars:
            return s

    # Last-resort valid JSON envelope (17 chars, max_chars >= 64 guaranteed)
    return '{"truncated":true}'


@dataclass
class AgentRunResult:
    text: str
    rounds: int
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    reached_round_limit: bool = False


def _parse_fallback_tool_call(content: str) -> tuple[str, Any] | None:
    if not content or "{" not in content:
        return None
    start = content.find("{")
    end = content.rfind("}")
    if end <= start:
        return None
    try:
        obj = json.loads(content[start : end + 1])
    except json.JSONDecodeError:
        return None
    if isinstance(obj, dict) and isinstance(obj.get("tool_call"), dict):
        tc = obj["tool_call"]
        if isinstance(tc.get("name"), str):
            return tc["name"], tc.get("arguments") or {}
    return None


def run_tool_agent(
    chat_fn: Callable[[list[dict[str, Any]]], dict[str, Any]],
    messages: list[dict[str, Any]],
    ctx: ToolContext,
    system_prompt: str = "",
    caller: str = "measurement_agent",
    max_rounds: int = 4,
) -> AgentRunResult:
    """Run an OpenAI-style tool loop with fallback JSON protocol, capped at max_rounds."""
    max_rounds = max(1, int(max_rounds))
    msgs = list(messages)
    if system_prompt and (not msgs or msgs[0].get("role") != "system"):
        msgs.insert(0, {"role": "system", "content": system_prompt})

    trace: list[dict[str, Any]] = []
    tools_schema = [s for s in TOOL_SPECS] if caller == "measurement_agent" else [
        s for s in TOOL_SPECS if s["function"]["name"] in _HARNESS_TOOLS
    ]

    last_text = ""
    for rnd in range(1, max_rounds + 1):
        resp = chat_fn(msgs)
        if not isinstance(resp, dict):
            return AgentRunResult(text="模型返回格式异常", rounds=rnd, tool_trace=trace, reached_round_limit=False)
        content = resp.get("content") if isinstance(resp.get("content"), str) else ""
        tool_calls = resp.get("tool_calls")

        exec_batch: list[tuple[str, str, Any]] = []  # (tool_call_id, name, raw_args)
        if isinstance(tool_calls, list) and tool_calls:
            for i, tc in enumerate(tool_calls):
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict):
                    exec_batch.append((str(tc.get("id") or f"call_{rnd}_{i}"), str(fn.get("name") or ""), fn.get("arguments", "{}")))
        else:
            fb = _parse_fallback_tool_call(content)
            if fb is not None:
                exec_batch.append((f"fallback_{rnd}", fb[0], fb[1]))

        if not exec_batch:
            return AgentRunResult(text=content.strip(), rounds=rnd, tool_trace=trace)

        last_text = content.strip()
        # Append assistant turn (keep native tool_calls shape if native)
        asst_msg: dict[str, Any] = {"role": "assistant", "content": content}
        if isinstance(tool_calls, list) and tool_calls:
            asst_msg["tool_calls"] = tool_calls
        msgs.append(asst_msg)

        for call_id, tname, raw_args in exec_batch:
            try:
                result_obj = execute_tool(tname, raw_args, ctx=ctx, caller=caller)
                result_text = compact_json_for_harness({"ok": True, "result": result_obj}, max_chars=6000)
            except Exception as exc:
                result_text = compact_json_for_harness({"ok": False, "error": str(exc)[:200]}, max_chars=1000)
            trace.append({"round": rnd, "name": tname, "arguments": raw_args})
            if isinstance(tool_calls, list) and tool_calls:
                msgs.append({"role": "tool", "tool_call_id": call_id, "content": result_text})
            else:
                # Fallback text protocol: give model tool result as user message with explicit marker
                msgs.append(
                    {
                        "role": "user",
                        "content": f"[工具 {tname} 返回结果，请据此继续，不要重复无效调用] {result_text}",
                    }
                )

    return AgentRunResult(
        text=(last_text or "已达到最大工具调用轮数，请缩小问题范围或换个问法。"),
        rounds=max_rounds,
        tool_trace=trace,
        reached_round_limit=True,
    )


def local_fallback_answer(ctx: "ToolContext", question: str = "") -> dict[str, Any]:
    """Deterministic local Python answer when MAP key is absent (never invents numbers)."""
    live = execute_tool("get_live_status", {}, ctx)
    viewers = live.get("viewers", [])
    present = sum(1 for v in viewers if v.get("present"))
    facing = sum(1 for v in viewers if v.get("facing_tv"))
    text = (
        f"当前为本地监测（未配 MAP 个人 Key）。在场 {present} 人，面向电视 {facing} 人，"
        f"声音 {live.get('sound_label', '-')}，档位 {live.get('sampling_profile', 'normal')}。"
        "配置个人 Key 后可由 MiniCPM-V / MiniCPM5 提供语义判断与问答。"
    )
    return {"text": text, "rounds": 1, "tool_names": ["get_live_status(local)"], "local": True}


def run_http_tool_agent(
    question: str,
    ctx: "ToolContext",
    base_url: str,
    model: str,
    api_key: Any,
    max_rounds: int = 4,
    timeout_s: float = 25.0,
    system_prompt: str = "",
    transport: Any = None,
) -> dict[str, Any]:
    """OpenAI-compatible HTTP adapter feeding the tested run_tool_agent loop for MiniCPM5."""
    from .http_util import post_json

    sys_text = system_prompt or (
        "你是家庭电视收视调研助手。需要数据时调用提供的工具，不要编造数字；"
        "当用户要求调采样、高亮或导出时，直接调用对应工具执行，然后用简短中文总结结果。"
        "若工具提示未接音频指纹云，如实说明当前统计本地人数、视线和声场，不编造频道或广告品牌。"
    )
    key = api_key() if callable(api_key) else str(api_key or "")
    headers = {"Authorization": "Bearer " + key} if key else {}
    url = base_url.rstrip("/") + "/chat/completions"

    def chat_fn(msgs: list[dict[str, Any]]) -> dict[str, Any]:
        payload = {
            "model": model,
            "messages": msgs,
            "tools": TOOL_SPECS,
            "tool_choice": "auto",
            "stream": False,
            "max_tokens": 450,
        }
        resp = post_json(url, payload, headers=headers, timeout=timeout_s, transport=transport)
        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise RuntimeError("MiniCPM5 返回缺少 choices")
        msg = choices[0].get("message")
        if not isinstance(msg, Mapping):
            raise RuntimeError("MiniCPM5 返回 message 异常")
        return {"content": msg.get("content") or "", "tool_calls": msg.get("tool_calls")}

    res = run_tool_agent(
        chat_fn,
        [{"role": "user", "content": str(question)}],
        ctx=ctx,
        system_prompt=sys_text,
        caller="measurement_agent",
        max_rounds=max_rounds,
    )
    return {
        "text": res.text,
        "rounds": res.rounds,
        "tool_names": [str(t.get("name")) for t in res.tool_trace],
        "local": False,
    }
