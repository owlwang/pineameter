#!/usr/bin/env python3
"""Compute formal attention metrics over a time window from viewer_seconds rows (no ACR required).

Reuses board.src.fusion.compute_ad_report so formulas stay identical to METRICS.md definitions.
Pure Python, stdlib only; safe on Mac and on board.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from board.src.fusion import compute_ad_report, FusionConfig  # noqa: E402


def rows_from_records(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in records:
        d = dict(r)
        for b in ("present", "facing_tv", "facing_tv_loose", "provisional"):
            if b in d and d[b] is not None:
                d[b] = bool(d[b])
        out.append(d)
    return out


def load_rows_from_db(db_path: str | Path, start_ts_sec: int | None = None, end_ts_sec: int | None = None) -> list[dict[str, Any]]:
    p = Path(db_path)
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM viewer_seconds"
        conds, params = [], []
        if start_ts_sec is not None:
            conds.append("ts_sec >= ?")
            params.append(int(start_ts_sec))
        if end_ts_sec is not None:
            conds.append("ts_sec < ?")
            params.append(int(end_ts_sec))
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY ts_sec, viewer_key"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        return rows_from_records(rows)
    finally:
        conn.close()


def compute_window_metrics(
    rows: Iterable[Mapping[str, Any]],
    start_ms: int,
    end_ms: int,
    cfg: FusionConfig | None = None,
    baseline_rows: Iterable[Mapping[str, Any]] | None = None,
    label: str = "时间窗注意力指标",
    extra_rows: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    row_list = rows_from_records(rows)
    segment = {
        "start_ts_ms": int(start_ms),
        "end_ts_ms": int(end_ms),
        "creative_id": None,
        "title": label,
        "brand": None,
        "channel_id": None,
        "content_type": "local_attention_window",
    }
    rep = compute_ad_report(segment, row_list, baseline_rows=baseline_rows, cfg=cfg)
    rep["window_label"] = label
    rep["row_count"] = len(row_list)
    rep["viewer_count_distinct"] = len(rep.get("viewers", {}))
    rep["metrics_note"] = "未接音频指纹云；指标基于本地人数/视线/表情融合秒桶计算，非广告分段归因。"
    from board.src.industry_metrics import compute_industry_metrics
    rep["industry_metrics"] = compute_industry_metrics(list(row_list), list(extra_rows) if extra_rows is not None else None)
    return rep


def format_metrics_markdown(rep: Mapping[str, Any]) -> str:
    lines = [
        f"### {rep.get('window_label', rep.get('title') or '时间窗指标')}",
        "",
        f"- 时间范围：{rep['start_ts_ms']} → {rep['end_ts_ms']}（时长 {rep['duration_s']} 秒），记录行数 {rep.get('row_count', '-')}，出现过的观众编号数 {rep.get('viewer_count_distinct', len(rep.get('viewers', {})))}",
        f"- 口径说明：{rep.get('metrics_note', '')}",
        "",
        "| 指标 | 实测值 |",
        "|---|---|",
        f"| 平均在场人数 `avg_present_count` | {rep['avg_present_count']} |",
        f"| 峰值在场人数 `peak_present_count` | {rep['peak_present_count']} |",
        f"| 平均注意力时长占比（严格） `attention_rate_est` | {rep['attention_rate_est']} |",
        f"| ≥2s 注意触达占比（严格/宽松） | {rep['attentive_ge2s_share_strict']} / {rep['attentive_ge2s_share_loose']} |",
        f"| 共同观看率 `co_viewing_rate` | {rep['co_viewing_rate']} |",
        f"| 累计手机分心秒数 `phone_seconds_total` | {rep['phone_seconds_total']} |",
        f"| 持续 ≥3s 拿起手机次数 `phone_pickup_count` | {rep['phone_pickup_count']} |",
        f"| VLM 支撑覆盖率 `vlm_coverage_pct` | {rep['quality']['vlm_coverage_pct']} |",
        f"| 几何兜底占比 `geometry_fallback_pct` | {rep['quality']['geometry_fallback_pct']} |",
        "",
    ]
    viewers = rep.get("viewers") or {}
    if viewers:
        lines += [
            "| 观众 | 在场比例 presence_pct | 严格注意占比 attention_rate_est | 手机秒数 | 拿起手机次数 | 离席 / 回座 | 表情高光（前3） |",
            "|---|---|---|---|---|---|---|",
        ]
        for vk, m in sorted(viewers.items()):
            reacts = "、".join(f"{x['label']}@{x['start_s']}s" for x in (m.get("reaction_moments") or [])[:3]) or "-"
            lines.append(
                f"| {vk} | {m['presence_pct']} | {m['attention_rate_est']} | {m['phone_s']} | {m['phone_pickup_count']} | {m['leave_count']} / {m['return_count']} | {reacts} |"
            )
        lines.append("")
    im = rep.get("industry_metrics") or {}
    if im:
        lines += [
            "| 行业同源补充指标 | 实测值 |",
            "|---|---|",
            f"| MRC 连续≥2s 注意秒占比 | {im.get('mrc_attention_2s_seconds_share')} |",
            f"| ≥2s 在场秒占比 / ≥2s 注意片段数 | {im.get('presence_ge2s_seconds_share')} / {im.get('attention_bouts_ge2s_count')} |",
            f"| 平均观看人数 VPVH | {im.get('vpvh_avg')} |",
            f"| 平均/中位观看距离(m) / 过近样本数 | {im.get('mean_distance_m')} / {im.get('median_distance_m')} / {im.get('too_close_viewer_seconds')} |",
            f"| 节目-广告注意差 | {im.get('program_minus_ad_attention_delta')} |",
            "",
        ]
        for ml, mm in (im.get("member_attention") or {}).items():
            lines.append(f"- 成员 {ml}：在场 {mm.get('present_seconds')}s，注意占比 {mm.get('attention_rate_est')}，平均距离 {mm.get('mean_distance_m')}m")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="计算时间窗注意力指标并输出 JSON/Markdown 报告")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", help="SQLite ratings.db 路径（只读打开）")
    src.add_argument("--rows-json", help="viewer_seconds 记录 JSON 数组文件路径")
    ap.add_argument("--start-ms", type=int, default=None)
    ap.add_argument("--end-ms", type=int, default=None)
    ap.add_argument("--last-minutes", type=float, default=None)
    ap.add_argument("--label", default="窗口注意力指标")
    ap.add_argument("--out-json", default=None)
    ap.add_argument("--out-md", default=None)
    args = ap.parse_args(argv)

    extra_db_rows = None
    if args.db:
        rows = load_rows_from_db(args.db)
        try:
            conn = sqlite3.connect(f"file:{Path(args.db)}?mode=ro", uri=True, timeout=10.0)
            conn.row_factory = sqlite3.Row
            extra_db_rows = [dict(r) for r in conn.execute("SELECT ts_sec, viewer_key, member_label, distance_m, sound_activity FROM viewer_second_extra").fetchall()]
            conn.close()
        except Exception:
            extra_db_rows = None
    else:
        rows = rows_from_records(json.loads(Path(args.rows_json).read_text(encoding="utf-8")))

    if rows:
        ts_vals = [int(r["ts_sec"]) for r in rows]
        lo_ms = min(ts_vals) * 1000 if args.start_ms is None else args.start_ms
        hi_ms = (max(ts_vals) + 1) * 1000 if args.end_ms is None else args.end_ms
        if args.last_minutes is not None:
            hi_ms = args.end_ms if args.end_ms is not None else (max(ts_vals) + 1) * 1000
            lo_ms = max(lo_ms, hi_ms - int(args.last_minutes * 60 * 1000))
            rows = [r for r in rows if int(r["ts_sec"]) * 1000 >= lo_ms - 1000]
    else:
        lo_ms = args.start_ms or 0
        hi_ms = args.end_ms or (lo_ms + 60000)

    rep = compute_window_metrics(rows, lo_ms, hi_ms, label=args.label, extra_rows=extra_db_rows)
    md = format_metrics_markdown(rep)
    if args.out_json:
        out = Path(args.out_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    if args.out_md:
        out = Path(args.out_md)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
    if not args.out_json and not args.out_md:
        print(md)
    else:
        print(f"窗口指标完成: rows={rep['row_count']} viewers={rep['viewer_count_distinct']} attention_rate_est={rep['attention_rate_est']} vlm_cov={rep['quality']['vlm_coverage_pct']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
