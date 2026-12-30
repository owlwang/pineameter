#!/usr/bin/env python3
"""Channel library bootstrap plan helper.

Offline default: `plan` builds and validates a concrete creation/upload plan from a local
manifest (and probes WAV durations locally). No network is used unless `--apply` is given
together with CHANNEL_CONSOLE_TOKEN in environment and interactive confirmation.

Live Console API project creation calls are scheduled for credential-backed A 段/B1 verification.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import wave
from typing import Any


class ManifestError(ValueError):
    pass


def wav_duration_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        if wf.getframerate() <= 0:
            raise ManifestError(f"WAV 采样率非法: {path}")
        return round(wf.getnframes() / float(wf.getframerate()), 3)


def build_plan(manifest: dict[str, Any], manifest_dir: str | Path) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ManifestError("manifest 根节点必须是对象")
    base = Path(manifest_dir)
    fb = manifest.get("file_bucket") or {}
    lb = manifest.get("live_bucket") or {}
    if not fb.get("name") or not lb.get("name"):
        raise ManifestError("manifest 必须包含 file_bucket.name 和 live_bucket.name")

    raw_files = fb.get("files") or []
    if not raw_files:
        raise ManifestError("file_bucket.files 不能为空（至少上传几条测试广告）")

    files_plan = []
    seen_cids: set[str] = set()
    for f in raw_files:
        cid = str(f.get("creative_id") or "").strip()
        if not cid:
            raise ManifestError("每个素材必须提供非空 creative_id")
        if cid in seen_cids:
            raise ManifestError(f"creative_id 重复: {cid}")
        seen_cids.add(cid)
        rel = f.get("path")
        if not rel:
            raise ManifestError(f"素材缺少本地 path: {cid}")
        p = Path(rel)
        if not p.is_absolute():
            p = (base / p).resolve()
        if not p.exists():
            raise ManifestError(f"素材文件不存在: {p}")

        kind = str(f.get("kind") or "ad")
        if kind not in ("ad", "program"):
            raise ManifestError(f"kind 只能是 ad 或 program: {cid}")

        duration_s = f.get("duration_s")
        if p.suffix.lower() == ".wav":
            duration_s = wav_duration_seconds(p)
        if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool) or duration_s <= 0:
            raise ManifestError(f"非 WAV 文件必须在 manifest 中给出正数 duration_s: {cid}")

        meta = {
            "kind": kind,
            "creative_id": cid,
            "brand": f.get("brand") or "",
            "duration_s": round(float(duration_s), 3),
        }
        files_plan.append(
            {
                "path": str(p),
                "title": str(f.get("title") or cid),
                "creative_id": cid,
                "duration_s": meta["duration_s"],
                "user_defined": json.dumps(meta, ensure_ascii=False),
            }
        )

    raw_channels = lb.get("channels") or []
    if not raw_channels:
        raise ManifestError("live_bucket.channels 不能为空（至少录入 1 个频道流）")
    channels_plan = []
    for ch in raw_channels:
        title = str(ch.get("title") or "").strip()
        url = str(ch.get("url") or "").strip()
        if not title or not (url.startswith("http://") or url.startswith("https://") or url.startswith("udp://") or url.startswith("rtmp://")):
            raise ManifestError(f"频道配置需含 title 与合法流 url: {ch}")
        channels_plan.append({"title": title, "url": url, "timeshift": 1 if ch.get("timeshift") else 0})

    return {
        "mode": "plan_only_no_network",
        "file_bucket": {"name": str(fb["name"]), "type": "File"},
        "avr_project": {"name": str(fb.get("project_name") or (fb["name"] + "_avr")), "type": "AVR"},
        "live_bucket": {"name": str(lb["name"]), "type": "LiveTimeshift" if any(c["timeshift"] for c in channels_plan) else "Live"},
        "lcd_project": {"name": str(lb.get("project_name") or (lb["name"] + "_lcd")), "type": "LCD"},
        "files_to_upload": files_plan,
        "channels_to_ingest_on_pc": channels_plan,
        "notes": [
            "Live 频道流指纹由运行本工具的 PC/Mac 上官方 Live Channel Fingerprinting Tool 拉流上传，不在松果板上跑。",
            "录入参考流播放进度不能慢于被测电视上的播放进度。",
            "apply 网络创建接口在填入 CHANNEL_CONSOLE_TOKEN 后的联调阶段执行与验证。",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="第三方识台 自定义广告库与频道流库配置计划/引导工具")
    parser.add_argument("--manifest", required=True, help="本地 manifest JSON 路径")
    parser.add_argument("--out-plan", help="把 plan JSON 写到文件")
    parser.add_argument("--apply", action="store_true", help="调用 第三方识台 Console API 实际创建（需 token 与交互确认）")
    args = parser.parse_args(argv)

    mpath = Path(args.manifest)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    plan = build_plan(manifest, manifest_dir=mpath.parent)

    if args.out_plan:
        out = Path(args.out_plan)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(plan, ensure_ascii=False, indent=2))

    if args.apply:
        token = os.environ.get("CHANNEL_CONSOLE_TOKEN", "").strip()
        if not token:
            raise SystemExit("未在环境变量 CHANNEL_CONSOLE_TOKEN 中提供 Console API token，未发起任何网络请求。")
        if not sys.stdin.isatty() or input("即将在 第三方识台 账号创建桶与上传素材，输入 yes 确认: ").strip() != "yes":
            raise SystemExit("已取消（未发起网络请求）")
        raise SystemExit("Console API 在线建库动作尚未在真账号联调（A 段拿到 token 后按官方 Console API 文档接入并实测）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
