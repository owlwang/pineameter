#!/usr/bin/env python3
"""Deterministic pseudo-TV schedule generator (exact ground-truth timestamps).

Pure schedule logic is unit-tested on Mac without ffmpeg. Video rendering via ffmpeg is
an optional CLI step (--render-video) using subprocess list args (never shell=True).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import shutil
import subprocess
from typing import Any


def build_schedule(
    channels: list[dict[str, Any]],
    total_duration_ms: int = 120000,
    block_target_ms: int = 30000,
    seed: int = 42,
) -> dict[str, Any]:
    """Build a contiguous timeline of complete asset plays interleaved across channels.

    Rules for clean, zero-label-noise ground truth:
    - Each item has `kind` ("program" or "ad"), `duration_ms`, `title`, and for ads `creative_id`
      and `in_library` (True for registered ads, False for held-out negative ads).
    - Items within a channel block are played in full from source_offset_ms=0 until the block's
      soft target duration is reached; then we switch to the next channel (simulated cut).
    - Only the final segment of the whole timeline may be trimmed to hit total_duration_ms
      exactly; such a segment is marked `partial=True` and `source_offset_ms=0` (still exact
      ground truth for the first N ms of that asset).
    """
    if not channels or total_duration_ms <= 0 or block_target_ms <= 0:
        raise ValueError("channels non-empty and positive durations required")
    for ch in channels:
        if not ch.get("channel_id") or not ch.get("items"):
            raise ValueError("each channel needs channel_id and non-empty items")

    rng = random.Random(seed)
    cursor_ms = 0
    timeline: list[dict[str, Any]] = []
    ch_idx = 0
    item_cursors = {i: 0 for i in range(len(channels))}

    while cursor_ms < total_duration_ms:
        ch = channels[ch_idx]
        block_start = cursor_ms
        first_item_in_block = True

        while cursor_ms < total_duration_ms:
            items = ch["items"]
            start_idx = item_cursors[ch_idx] % len(items)
            item = items[start_idx]

            dur = int(item["duration_ms"])
            if dur <= 0:
                raise ValueError(f"item duration_ms must be > 0: {item}")

            block_elapsed = cursor_ms - block_start
            if not first_item_in_block and block_elapsed >= block_target_ms:
                break

            play_dur = dur
            partial = False
            if cursor_ms + dur > total_duration_ms:
                play_dur = total_duration_ms - cursor_ms
                partial = True

            seg = {
                "start_offset_ms": int(cursor_ms),
                "end_offset_ms": int(cursor_ms + play_dur),
                "duration_ms": int(play_dur),
                "full_asset_duration_ms": dur,
                "channel_id": str(ch["channel_id"]),
                "channel_name": str(ch.get("name") or ch["channel_id"]),
                "content_type": str(item.get("kind", "program")),
                "creative_id": item.get("creative_id") if item.get("kind") == "ad" else None,
                "title": str(item.get("title") or item.get("creative_id") or "program"),
                "asset_path": item.get("path"),
                "in_library": bool(item.get("in_library", True)),
                "source_offset_ms": 0,
                "partial": partial,
            }
            timeline.append(seg)
            cursor_ms += play_dur
            item_cursors[ch_idx] = (start_idx + 1) % len(items)
            first_item_in_block = False

            if partial:
                break

        ch_idx = (ch_idx + 1) % len(channels)
        _ = rng.random()  # seed kept deterministic for future jitter hooks

    switches: list[dict[str, Any]] = []
    for i in range(1, len(timeline)):
        if timeline[i]["channel_id"] != timeline[i - 1]["channel_id"]:
            switches.append(
                {
                    "offset_ms": timeline[i]["start_offset_ms"],
                    "from_channel": timeline[i - 1]["channel_id"],
                    "to_channel": timeline[i]["channel_id"],
                }
            )

    return {
        "version": 1,
        "total_duration_ms": int(total_duration_ms),
        "block_target_ms": int(block_target_ms),
        "seed": int(seed),
        "channels": [{"channel_id": str(c["channel_id"]), "name": str(c.get("name") or c["channel_id"])} for c in channels],
        "timeline": timeline,
        "channel_switches": switches,
    }


def default_manifest() -> dict[str, Any]:
    return {
        "seed": 42,
        "total_duration_ms": 120000,
        "block_target_ms": 30000,
        "channels": [
            {
                "channel_id": "chA",
                "name": "测试频道A",
                "items": [
                    {"kind": "program", "title": "测试节目A-风景", "duration_ms": 18000, "in_library": True},
                    {"kind": "ad", "creative_id": "ad_brandA_15s_v1", "title": "品牌A广告15s", "brand": "品牌A", "duration_ms": 15000, "in_library": True},
                    {"kind": "program", "title": "测试节目A-纪录片", "duration_ms": 16000, "in_library": True},
                ],
            },
            {
                "channel_id": "chB",
                "name": "测试频道B",
                "items": [
                    {"kind": "program", "title": "测试节目B-体育", "duration_ms": 20000, "in_library": True},
                    {"kind": "ad", "creative_id": "ad_brandB_30s_v1", "title": "品牌B广告30s", "brand": "品牌B", "duration_ms": 30000, "in_library": True},
                    {"kind": "ad", "creative_id": "ad_holdout_15s", "title": "未入库对照广告15s", "duration_ms": 15000, "in_library": False},
                ],
            },
        ],
    }


def render_concat_list(schedule: dict, manifest_dir: Path, out_list_path: str | Path) -> Path:
    """Build ffmpeg concat demuxer list from segment asset paths (trimmed by start/duration)."""
    lines: list[str] = []
    for seg in schedule["timeline"]:
        if seg.get("content_type") == "silent":
            raise ValueError("silent segments require explicit silent media assets for concat rendering")
        asset = seg.get("asset_path")
        if not asset:
            raise ValueError(f"segment lacks asset_path: {seg['title']}")
        p = Path(asset)
        if not p.is_absolute():
            p = (manifest_dir / p).resolve()
        if not p.exists():
            raise FileNotFoundError(f"asset not found: {p}")
        escaped = str(p).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        start_s = seg["source_offset_ms"] / 1000.0
        dur_s = seg["duration_ms"] / 1000.0
        lines.append(f"inpoint {start_s:.3f}")
        lines.append(f"outpoint {start_s + dur_s:.3f}")
    out = Path(out_list_path)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成伪电视排期与精确真值 JSON（可选 ffmpeg 预渲染）")
    parser.add_argument("--manifest", help="排期素材 JSON（缺省生成内置示例）")
    parser.add_argument("--out-json", required=True, help="输出 schedule + ground truth JSON 路径")
    parser.add_argument("--render-video", action="store_true", help="调用本机 ffmpeg 预渲染 MP4（需素材 path 存在）")
    parser.add_argument("--out-video", help="渲染输出 MP4 路径（--render-video 时必填）")
    args = parser.parse_args(argv)

    if args.manifest:
        manifest_path = Path(args.manifest)
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_dir = manifest_path.parent
    else:
        m = default_manifest()
        manifest_dir = Path.cwd()

    sched = build_schedule(
        channels=m["channels"],
        total_duration_ms=int(m.get("total_duration_ms", 120000)),
        block_target_ms=int(m.get("block_target_ms", 30000)),
        seed=int(m.get("seed", 42)),
    )
    out_json = Path(args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(sched, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入排期真值 JSON: {out_json}（共 {len(sched['timeline'])} 段，换台 {len(sched['channel_switches'])} 次）")

    if args.render_video:
        if not args.out_video:
            raise SystemExit("--render-video 需要同时指定 --out-video")
        if shutil.which("ffmpeg") is None:
            raise SystemExit("本机未安装 ffmpeg，无法渲染视频；排期 JSON 已生成")
        concat_path = render_concat_list(sched, manifest_dir, out_json.with_suffix(".concat.txt"))
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_path), "-c:v", "libx264", "-c:a", "aac", str(args.out_video)],
            check=True,
        )
        print(f"已渲染伪电视 MP4: {args.out_video}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
