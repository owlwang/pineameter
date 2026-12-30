#!/usr/bin/env python3
"""Offline controlled use_vlm ablation replay from recorded geometry + VLM event JSONL.

Replays the exact same FusionEngine twice on identical inputs:
  run A (use_vlm=False): only GeometrySample events ingested (local NPU geometry prior only)
  run B (use_vlm=True):  GeometrySample + VlmRecord events both ingested (MiniCPM-V in loop)
Then compares fused per-second labels and formal window metrics (compute_ad_report).

Pure Python, deterministic given same input events and config; no maix imports.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from board.src.fusion import FusionConfig, FusionEngine, GeometrySample, VlmRecord, compute_ad_report  # noqa: E402
from scripts.window_report import format_metrics_markdown  # noqa: E402


def load_event_jsonl(path: str | Path) -> list[dict[str, Any]]:
    events = []
    with open(path, "r", encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if ln:
                events.append(json.loads(ln))
    return events


def replay_once(events: Iterable[Mapping[str, Any]], use_vlm: bool, cfg: FusionConfig | None = None) -> dict[str, Any]:
    ev = list(events)
    if not ev:
        return {"rows": [], "metrics": None, "min_ts": None, "max_ts": None}

    cfg = cfg or FusionConfig()
    eng = FusionEngine(cfg)

    geom_by_sec: dict[int, list[GeometrySample]] = {}
    vlm_by_sec: dict[int, list[VlmRecord]] = {}
    content_by_sec: dict[int, dict] = {}
    all_ts: set[int] = set()

    for e in ev:
        t = e.get("type")
        if t == "geom":
            ts = int(e["ts_sec"])
            all_ts.add(ts)
            geom_by_sec.setdefault(ts, []).append(
                GeometrySample(
                    viewer_key=str(e["viewer_key"]),
                    present=bool(e.get("present", True)),
                    posture=str(e.get("posture", "unclear")),
                    head_toward_tv=e.get("head_toward_tv") if isinstance(e.get("head_toward_tv"), bool) else None,
                    emotion_label=e.get("emotion_label"),
                    emotion_conf=float(e.get("emotion_conf", 0.0)),
                )
            )
            if isinstance(e.get("content"), dict):
                content_by_sec[ts] = dict(e["content"])
        elif t == "vlm" and use_vlm:
            target_ms = float(e["target_ms"])
            ts = int(target_ms // 1000)
            all_ts.add(ts)
            vlm_by_sec.setdefault(ts, []).append(
                VlmRecord(
                    viewer_key=str(e["viewer_key"]),
                    target_mono_ms=target_ms,
                    gaze_target=str(e.get("gaze_target", "unclear")),
                    posture=str(e.get("posture", "unclear")),
                    activity=str(e.get("activity", "watching_tv")),
                    expression=str(e.get("expression", "unclear")),
                    confidence=float(e.get("confidence", 0.5)),
                    present=bool(e.get("present", True)),
                )
            )

    if not all_ts:
        return {"rows": [], "metrics": None, "min_ts": None, "max_ts": None}
    min_ts, max_ts = min(all_ts), max(all_ts)
    default_content = {"channel_id": None, "content_type": "local_sound_active", "creative_id": None, "audio_state": "LOCAL_SOUND"}

    for ts in range(min_ts, max_ts + 1):
        if ts in geom_by_sec:
            eng.ingest_geometry(ts, geom_by_sec[ts])
        if use_vlm and ts in vlm_by_sec:
            eng.ingest_vlm(vlm_by_sec[ts])
        eng.close_second(ts, content_by_sec.get(ts, default_content))

    rows = eng.collect_rows()
    metrics = compute_ad_report(
        {"start_ts_ms": min_ts * 1000, "end_ts_ms": (max_ts + 1) * 1000, "creative_id": None, "title": f"use_vlm={'on' if use_vlm else 'off'}"},
        rows,
        cfg=cfg,
    )
    return {"rows": rows, "metrics": metrics, "min_ts": min_ts, "max_ts": max_ts, "seconds": max_ts - min_ts + 1}


def compare_vlm_ablation(events: Iterable[Mapping[str, Any]], cfg: FusionConfig | None = None) -> dict[str, Any]:
    ev = list(events)
    off = replay_once(ev, use_vlm=False, cfg=cfg)
    on = replay_once(ev, use_vlm=True, cfg=cfg)

    off_map = {(int(r["ts_sec"]), str(r["viewer_key"])): r for r in off["rows"]}
    on_map = {(int(r["ts_sec"]), str(r["viewer_key"])): r for r in on["rows"]}
    keys = sorted(set(off_map.keys()) | set(on_map.keys()))

    gaze_diff = facing_diff = posture_diff = 0
    for k in keys:
        a = off_map.get(k, {})
        b = on_map.get(k, {})
        if a.get("gaze_target") != b.get("gaze_target"):
            gaze_diff += 1
        if bool(a.get("facing_tv")) != bool(b.get("facing_tv")):
            facing_diff += 1
        if a.get("posture") != b.get("posture"):
            posture_diff += 1

    m_off = off["metrics"] or {}
    m_on = on["metrics"] or {}
    summary = {
        "event_count_total": len(ev),
        "seconds_span": off.get("seconds", 0),
        "viewer_bin_pairs": len(keys),
        "rows_off": len(off["rows"]),
        "rows_on": len(on["rows"]),
        "gaze_changed_bins": gaze_diff,
        "facing_tv_changed_bins": facing_diff,
        "posture_changed_bins": posture_diff,
        "off": {
            "attention_rate_est": m_off.get("attention_rate_est"),
            "attentive_ge2s_share_strict": m_off.get("attentive_ge2s_share_strict"),
            "co_viewing_rate": m_off.get("co_viewing_rate"),
            "phone_seconds_total": m_off.get("phone_seconds_total"),
            "quality": m_off.get("quality", {}),
        },
        "on": {
            "attention_rate_est": m_on.get("attention_rate_est"),
            "attentive_ge2s_share_strict": m_on.get("attentive_ge2s_share_strict"),
            "co_viewing_rate": m_on.get("co_viewing_rate"),
            "phone_seconds_total": m_on.get("phone_seconds_total"),
            "quality": m_on.get("quality", {}),
        },
    }
    summary["deltas_on_minus_off"] = {
        k: round(float(m_on.get(k, 0.0) or 0.0) - float(m_off.get(k, 0.0) or 0.0), 4)
        for k in ("attention_rate_est", "attentive_ge2s_share_strict", "co_viewing_rate", "phone_seconds_total")
    }
    return {"summary": summary, "metrics_off": m_off, "metrics_on": m_on}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="离线回放 use_vlm 开/关受控消融对比")
    ap.add_argument("--events", required=True, help="运行时录制的事件 JSONL 文件")
    ap.add_argument("--out-json", default=None)
    ap.add_argument("--out-md", default=None)
    args = ap.parse_args(argv)

    events = load_event_jsonl(args.events)
    res = compare_vlm_ablation(events)
    s = res["summary"]
    md_lines = [
        "### 受控回放消融（同一批录制输入：`use_vlm=False` 仅本地几何先验 vs `use_vlm=True` 接入 MiniCPM-V）",
        "",
        f"- 录制事件数：{s['event_count_total']}，覆盖秒数：{s['seconds_span']}s，对比的观众-秒样本对：{s['viewer_bin_pairs']}",
        f"- 融合标签发生改变的样本数：**视线/朝向改变 {s['gaze_changed_bins']} 个，面向屏幕(facing_tv)改变 {s['facing_tv_changed_bins']} 个，姿态改变 {s['posture_changed_bins']} 个**",
        "",
        "| 指标 | use_vlm=False（纯几何先验） | use_vlm=True（接入 MiniCPM-V） | 差值（开 - 关） |",
        "|---|---|---|---|",
        f"| `attention_rate_est` | {s['off']['attention_rate_est']} | {s['on']['attention_rate_est']} | {s['deltas_on_minus_off']['attention_rate_est']} |",
        f"| `attentive_ge2s_share_strict` | {s['off']['attentive_ge2s_share_strict']} | {s['on']['attentive_ge2s_share_strict']} | {s['deltas_on_minus_off']['attentive_ge2s_share_strict']} |",
        f"| `phone_seconds_total`（手机秒数） | {s['off']['phone_seconds_total']} | {s['on']['phone_seconds_total']} | {s['deltas_on_minus_off']['phone_seconds_total']} |",
        f"| VLM 支撑覆盖率 | {s['off']['quality'].get('vlm_coverage_pct')} | {s['on']['quality'].get('vlm_coverage_pct')} | - |",
        "",
    ]
    res["markdown"] = "\n".join(md_lines)
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(res["markdown"], encoding="utf-8")
    if not args.out_json and not args.out_md:
        print(res["markdown"])
    else:
        print(f"消融回放完成：样本对={s['viewer_bin_pairs']} gaze_diff={s['gaze_changed_bins']} facing_diff={s['facing_tv_changed_bins']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
