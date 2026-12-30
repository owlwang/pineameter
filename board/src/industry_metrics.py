from __future__ import annotations

"""Industry-aligned audience & ad-attention metrics (pure Python, deterministic).

Formulas are explicit and unit-tested; they complement (never overwrite) fusion.compute_ad_report.
"""

import math
from statistics import median
from typing import Any, Mapping


def _longest_runs_ge2_flags(flags_by_ts: dict[int, bool]) -> set[int]:
    """Return set of ts values belonging to continuous True runs spanning >=2 consecutive seconds."""
    good: set[int] = set()
    sorted_ts = sorted(flags_by_ts.keys())
    run: list[int] = []
    for ts in sorted_ts:
        if flags_by_ts[ts]:
            if run and ts == run[-1] + 1:
                run.append(ts)
            else:
                run = [ts]
        else:
            if len(run) >= 2 and run[-1] == run[-2] + 1:
                good.update(run)
            run = []
    if len(run) >= 2 and run[-1] == run[-2] + 1:
        good.update(run)
    return good


def _is_ad_row(r: Mapping[str, Any]) -> bool:
    if r.get("creative_id"):
        return True
    ct = str(r.get("content_type") or "").lower()
    return ct in ("ad", "ad_confirmed", "local_ad", "commercial")


def _is_program_row(r: Mapping[str, Any]) -> bool:
    if _is_ad_row(r):
        return False
    ct = str(r.get("content_type") or "").lower()
    return ct in ("program", "channel_locked_program", "local_sound_active", "local_program", "show")


def compute_industry_metrics(
    rows: list[Mapping[str, Any]],
    extra_rows: list[Mapping[str, Any]] | None = None,
    near_threshold_m: float = 1.2,
) -> dict[str, Any]:
    extra_by_key: dict[tuple[int, str], Mapping[str, Any]] = {}
    for e in extra_rows or []:
        try:
            extra_by_key[(int(e["ts_sec"]), str(e["viewer_key"]))] = e
        except Exception:
            pass

    # Group rows per viewer in time order
    by_v: dict[str, list[Mapping[str, Any]]] = {}
    present_per_ts: dict[int, set[str]] = {}
    all_ts: set[int] = set()
    for r in rows:
        try:
            ts = int(r["ts_sec"])
            vk = str(r["viewer_key"])
        except Exception:
            continue
        by_v.setdefault(vk, []).append(r)
        all_ts.add(ts)
        if bool(r.get("present")):
            present_per_ts.setdefault(ts, set()).add(vk)

    # MRC >=2s eyes-on-screen & Presence >=2s over recorded viewer-seconds
    total_viewer_bins = 0
    ge2s_attn_bins = 0
    ge2s_pres_bins = 0
    attentive_bouts_ge2s = 0

    for vk, vrows in by_v.items():
        vrows_sorted = sorted(vrows, key=lambda x: int(x["ts_sec"]))
        gaze_flags: dict[int, bool] = {}
        pres_flags: dict[int, bool] = {}
        for r in vrows_sorted:
            ts = int(r["ts_sec"])
            p = bool(r.get("present"))
            gaze_flags[ts] = bool(p and r.get("gaze_target") == "tv")
            pres_flags[ts] = p
        a_set = _longest_runs_ge2_flags(gaze_flags)
        p_set = _longest_runs_ge2_flags(pres_flags)
        ge2s_attn_bins += len(a_set)
        ge2s_pres_bins += len(p_set)
        total_viewer_bins += sum(1 for r in vrows_sorted if bool(r.get("present")))
        # Count distinct attention bouts >=2s
        for flags in (gaze_flags,):
            ts_list = sorted(t for t, f in flags.items() if f)
            run_len = 0
            prev = None
            for t in ts_list:
                if prev is not None and t == prev + 1:
                    run_len += 1
                else:
                    if run_len >= 2:
                        attentive_bouts_ge2s += 1
                    run_len = 1
                prev = t
            if run_len >= 2:
                attentive_bouts_ge2s += 1

    # VPVH: average viewers present during seconds when at least 1 viewer is present
    present_counts = [len(s) for s in present_per_ts.values() if len(s) > 0]
    vpvh_avg = round(sum(present_counts) / len(present_counts), 4) if present_counts else None

    # Program vs Ad attention delta (needs content attribution rows)
    ad_rows = [r for r in rows if _is_ad_row(r) and bool(r.get("present"))]
    prog_rows = [r for r in rows if _is_program_row(r) and bool(r.get("present"))]

    def _att_rate(rr: list[Mapping[str, Any]]) -> float | None:
        if not rr:
            return None
        on = sum(1 for r in rr if r.get("gaze_target") == "tv")
        return round(on / len(rr), 4)

    prog_rate = _att_rate(prog_rows)
    ad_rate = _att_rate(ad_rows)
    delta = round(prog_rate - ad_rate, 4) if (prog_rate is not None and ad_rate is not None) else None

    # Distance & member stats from extra rows
    dist_vals: list[float] = []
    near_rows = 0
    extra_valid = 0
    # Map viewer_key -> most frequent member_label
    label_votes: dict[str, dict[str, int]] = {}
    row_keys = {(int(r.get("ts_sec", -1)), str(r.get("viewer_key", ""))) for r in rows}
    for key, e in extra_by_key.items():
        if row_keys and key not in row_keys:
            continue
        extra_valid += 1
        d = e.get("distance_m")
        if d is not None:
            try:
                df = float(d)
                if math.isfinite(df) and df > 0:
                    dist_vals.append(df)
                    if df < float(near_threshold_m):
                        near_rows += 1
            except Exception:
                pass
        ml = e.get("member_label")
        if ml:
            vk = key[1]
            label_votes.setdefault(vk, {})
            label_votes[vk][str(ml)] = label_votes[vk].get(str(ml), 0) + 1

    viewer_to_label = {vk: max(cnt.items(), key=lambda kv: kv[1])[0] for vk, cnt in label_votes.items() if cnt}

    member_rows: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        vk = str(r.get("viewer_key"))
        lbl = viewer_to_label.get(vk)
        if lbl and bool(r.get("present")):
            member_rows.setdefault(lbl, []).append(r)

    member_table: dict[str, Any] = {}
    for lbl, mrows in sorted(member_rows.items()):
        m_dist = []
        for r in mrows:
            e = extra_by_key.get((int(r["ts_sec"]), str(r["viewer_key"])))
            if e and e.get("distance_m") is not None:
                try:
                    m_dist.append(float(e["distance_m"]))
                except Exception:
                    pass
        member_table[lbl] = {
            "present_seconds": len(mrows),
            "attention_rate_est": _att_rate(mrows),
            "mean_distance_m": round(sum(m_dist) / len(m_dist), 2) if m_dist else None,
        }

    return {
        "mrc_attention_2s_seconds_share": round(ge2s_attn_bins / total_viewer_bins, 4) if total_viewer_bins else None,
        "presence_ge2s_seconds_share": round(ge2s_pres_bins / total_viewer_bins, 4) if total_viewer_bins else None,
        "attention_bouts_ge2s_count": attentive_bouts_ge2s,
        "vpvh_avg": vpvh_avg,
        "program_attention_rate": prog_rate,
        "ad_attention_rate": ad_rate,
        "program_minus_ad_attention_delta": delta,
        "content_attribution_note": (
            None if delta is not None else
            "当前窗口缺少同时标注节目与广告（creative_id/content_type）的片段，未计算节目-广告差；接入音频识别广告归因后自动生成。"
        ),
        "mean_distance_m": round(sum(dist_vals) / len(dist_vals), 2) if dist_vals else None,
        "median_distance_m": round(median(dist_vals), 2) if dist_vals else None,
        "distance_sample_count": len(dist_vals),
        "near_threshold_m": near_threshold_m,
        "too_close_viewer_seconds": near_rows if dist_vals else (0 if extra_valid or extra_rows else None),
        "viewer_labels": viewer_to_label,
        "member_attention": member_table,
        "definitions_note": "MRC 连续≥2秒注意秒占比：处于连续≥2秒 gaze_target=='tv' 片段内的秒桶占全部在场记录秒桶比例；VPVH 为有人秒桶的平均在场人数均值；距离由本地单目深度模型估算（电视旁机位≈观看距离）。",
    }
