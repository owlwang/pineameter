#!/usr/bin/env python3
"""Offline evaluation metrics for ad segments and per-second labels, plus Markdown output."""

from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path
from typing import Any, Iterable


def interval_iou(a_start: int, a_end: int, b_start: int, b_end: int) -> float:
    inter = max(0, min(a_end, b_end) - max(a_start, b_start))
    union = max(a_end, b_end) - min(a_start, b_start)
    return float(inter) / float(union) if union > 0 else 0.0


def percentile(values: list[float], p: float) -> float:
    """Linear-interpolated percentile (p in [0,1], numpy default method='linear')."""
    if not values:
        return 0.0
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * p
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    frac = pos - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def score_ad_events(
    gt_ads: Iterable[dict[str, Any]],
    pred_ads: Iterable[dict[str, Any]],
    min_iou: float = 0.3,
    start_tolerance_ms: int = 3000,
) -> dict[str, Any]:
    """Greedy matching on same creative_id where (IoU >= min_iou or |start diff| <= tolerance).

    Picks candidate with smallest absolute start difference (tie-break: highest IoU).
    """
    gt = sorted(list(gt_ads), key=lambda d: (int(d["start_ts_ms"]), str(d.get("creative_id"))))
    pred = sorted(list(pred_ads), key=lambda d: (int(d["start_ts_ms"]), str(d.get("creative_id"))))
    matched_gt: set[int] = set()
    pairs: list[tuple[int, int]] = []

    for pi, p in enumerate(pred):
        cid = p.get("creative_id")
        best_gi = None
        best_key = None
        for gi, g in enumerate(gt):
            if gi in matched_gt or g.get("creative_id") != cid:
                continue
            iou = interval_iou(int(p["start_ts_ms"]), int(p["end_ts_ms"]), int(g["start_ts_ms"]), int(g["end_ts_ms"]))
            start_diff = abs(int(p["start_ts_ms"]) - int(g["start_ts_ms"]))
            if iou >= min_iou or start_diff <= start_tolerance_ms:
                key = (start_diff, -iou, gi)
                if best_key is None or key < best_key:
                    best_key = key
                    best_gi = gi
        if best_gi is not None:
            matched_gt.add(best_gi)
            pairs.append((best_gi, pi))

    tp = len(pairs)
    fp = len(pred) - tp
    fn = len(gt) - tp
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    start_err_s = []
    end_err_s = []
    for gi, pi in pairs:
        start_err_s.append(abs(int(pred[pi]["start_ts_ms"]) - int(gt[gi]["start_ts_ms"])) / 1000.0)
        end_err_s.append(abs(int(pred[pi]["end_ts_ms"]) - int(gt[gi]["end_ts_ms"])) / 1000.0)

    return {
        "gt_count": len(gt),
        "pred_count": len(pred),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "start_err_p50_s": round(percentile(start_err_s, 0.5), 3),
        "start_err_p90_s": round(percentile(start_err_s, 0.9), 3),
        "end_err_p50_s": round(percentile(end_err_s, 0.5), 3),
        "end_err_p90_s": round(percentile(end_err_s, 0.9), 3),
    }


def confusion_metrics(y_true: Iterable[str], y_pred: Iterable[str], labels: list[str]) -> dict[str, Any]:
    yt = list(y_true)
    yp = list(y_pred)
    if len(yt) != len(yp):
        raise ValueError("y_true and y_pred must have equal length")
    label_set = list(labels)
    per_label: dict[str, dict[str, float]] = {}
    f1s = []
    for lab in label_set:
        tp = sum(1 for a, b in zip(yt, yp) if a == lab and b == lab)
        fp = sum(1 for a, b in zip(yt, yp) if a != lab and b == lab)
        fn = sum(1 for a, b in zip(yt, yp) if a == lab and b != lab)
        p = tp / (tp + fp) if (tp + fp) else 0.0
        r = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * p * r / (p + r) if (p + r) else 0.0
        per_label[lab] = {"precision": round(p, 4), "recall": round(r, 4), "f1": round(f1, 4), "support": sum(1 for a in yt if a == lab)}
        f1s.append(f1)
    correct = sum(1 for a, b in zip(yt, yp) if a == b)
    return {
        "accuracy": round(correct / len(yt), 4) if yt else 0.0,
        "macro_f1": round(sum(f1s) / len(f1s), 4) if f1s else 0.0,
        "per_label": per_label,
    }


def format_markdown_report(title: str, sections: dict[str, Any]) -> str:
    lines = [f"# {title}", "", "> 本报告由 `scripts/evaluate.py` 自动生成，所有数字来自输入的预测与真值 JSON。", ""]
    for name, data in sections.items():
        lines.append(f"## {name}")
        lines.append("")
        if isinstance(data, dict) and data and all(not isinstance(v, (dict, list)) for v in data.values()):
            lines.append("| 指标 | 值 |")
            lines.append("|---|---|")
            for k, v in data.items():
                lines.append(f"| {k} | {v} |")
            lines.append("")
        else:
            lines.append("```json")
            lines.append(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
            lines.append("```")
            lines.append("")
    text = "\n".join(lines)
    if "NaN" in text or "Infinity" in text:
        raise ValueError("report contains NaN/Infinity")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对照真值计算广告段与视觉标签指标并输出 Markdown")
    parser.add_argument("--input", required=True, help="评测输入 JSON（含 gt_ads/pred_ads，可选 y_true/y_pred/labels）")
    parser.add_argument("--out", required=True, help="输出 Markdown 报告路径")
    parser.add_argument("--title", default="松果收视调研评测结果")
    args = parser.parse_args(argv)

    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    sections: dict[str, Any] = {}
    if "gt_ads" in data or "pred_ads" in data:
        sections["广告段识别"] = score_ad_events(data.get("gt_ads", []), data.get("pred_ads", []))
    if "y_true" in data and "y_pred" in data and "labels" in data:
        sections["视觉逐秒分类"] = confusion_metrics(data["y_true"], data["y_pred"], data["labels"])
    if not sections:
        raise SystemExit("输入 JSON 不含可评测字段（gt_ads/pred_ads 或 y_true/y_pred/labels）")

    md = format_markdown_report(args.title, sections)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    print(f"已写入评测报告: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
