#!/usr/bin/env python3
"""Long-duration stability & resource soak sampler (stdlib only; runs locally or on board).

Designed to run detached on the PineaCAM board itself (nohup python3 soak_monitor.py ...) so
Mac sleep/power-off never pauses sampling. Tolerates transient HTTP failures by recording
error samples and continuing until duration_s completes.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable
import urllib.request


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return round(s[0], 2)
    pos = (len(s) - 1) * p
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return round(s[lo], 2)
    return round(s[lo] + (s[hi] - s[lo]) * (pos - lo), 2)


def summarize_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    ok_s = [s for s in samples if s.get("ok")]
    err_s = [s for s in samples if not s.get("ok")]
    out: dict[str, Any] = {
        "samples_total": len(samples),
        "samples_ok": len(ok_s),
        "samples_error": len(err_s),
        "span_wall_s": round(samples[-1]["ts_epoch"] - samples[0]["ts_epoch"], 1) if len(samples) >= 2 else 0.0,
    }
    if not ok_s:
        return out
    first, last = ok_s[0], ok_s[-1]
    calls_d, ok_d, restarts = 0, 0, 0
    for prev, cur in zip(ok_s, ok_s[1:]):
        pc, cc = int(prev.get("vlm_calls", 0)), int(cur.get("vlm_calls", 0))
        po, co = int(prev.get("vlm_ok", 0)), int(cur.get("vlm_ok", 0))
        pu, cu = prev.get("uptime_s"), cur.get("uptime_s")
        is_restart = (cc < pc) or (pu is not None and cu is not None and float(cu) < float(pu) - 2.0)
        if is_restart:
            restarts += 1
            # Counter reset: count calls accumulated since new process started (non-negative integral)
            calls_d += max(0, cc)
            ok_d += max(0, co)
        else:
            calls_d += max(0, cc - pc)
            ok_d += max(0, co - po)
    intervals = sorted({float(s["sample_interval_s"]) for s in ok_s if s.get("sample_interval_s") is not None})
    lats = [float(s["vlm_latency_ms"]) for s in ok_s if s.get("vlm_latency_ms")]
    mems = [float(s["mem_avail_mb"]) for s in ok_s if s.get("mem_avail_mb") is not None]
    out.update({
        "first_ok_ts": first["ts_iso"],
        "last_ok_ts": last["ts_iso"],
        "max_uptime_s": max(float(s.get("uptime_s") or 0.0) for s in ok_s),
        "vlm_calls_delta": calls_d,
        "vlm_ok_delta": ok_d,
        "vlm_success_rate_delta": round(ok_d / calls_d, 4) if calls_d > 0 else None,
        "app_restarts_detected": restarts,
        "app_sample_intervals_s_observed": intervals,
        "vlm_latency_p50_ms": percentile(lats, 0.5) if lats else None,
        "vlm_latency_p95_ms": percentile(lats, 0.95) if lats else None,
        "mem_avail_start_mb": first.get("mem_avail_mb"),
        "mem_avail_end_mb": last.get("mem_avail_mb"),
        "mem_avail_min_mb": min(mems) if mems else None,
        "mem_avail_max_mb": mems and max(mems) or None,
        "mem_avail_delta_mb": round(float(last.get("mem_avail_mb", 0)) - float(first.get("mem_avail_mb", 0)), 2),
        "audio_samples_end": last.get("audio_samples"),
        "audio_errors_end": last.get("audio_errors"),
        "frames_read_end": last.get("frames_read"),
        "rows_written_end": last.get("rows_written"),
    })
    return out


def default_fetch(url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Connection": "close"}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def run_sampler(
    url: str,
    duration_s: float,
    interval_s: float,
    jsonl_path: str | Path,
    status_path: str | Path | None = None,
    fetch_fn: Callable[[str], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    fetch = fetch_fn or default_fetch
    jp = Path(jsonl_path)
    jp.parent.mkdir(parents=True, exist_ok=True)
    sp = Path(status_path) if status_path else jp.with_suffix(".status.json")

    samples: list[dict[str, Any]] = []
    t_start = time.monotonic()
    next_tick = t_start

    with open(jp, "a", encoding="utf-8") as f:
        while True:
            elapsed = time.monotonic() - t_start
            if elapsed >= duration_s and samples:
                break
            ep = now_fn()
            try:
                d = fetch(url)
                v = d.get("vlm", {})
                sysm = d.get("system", {})
                rec = {
                    "ok": True,
                    "ts_epoch": round(ep, 2),
                    "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ep)),
                    "uptime_s": d.get("uptime_s"),
                    "vlm_calls": int(v.get("calls", 0)),
                    "vlm_ok": int(v.get("ok", 0)),
                    "vlm_latency_ms": v.get("latency_ms"),
                    "mem_avail_mb": sysm.get("mem_available_mb"),
                    "load_1m": sysm.get("load_1m"),
                    "viewers_present": sum(1 for x in d.get("viewers", []) if x.get("present")),
                    "frames_read": sysm.get("frames_read"),
                    "audio_samples": d.get("audio_samples"),
                    "audio_errors": d.get("audio_errors"),
                    "rows_written": sysm.get("rows_written"),
                    "sample_interval_s": d.get("sample_interval_s", v.get("sample_interval_s", v.get("interval_s"))),
                }
            except Exception as exc:
                rec = {
                    "ok": False,
                    "ts_epoch": round(ep, 2),
                    "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ep)),
                    "error_type": type(exc).__name__,
                }
            samples.append(rec)
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

            st = {
                "running": True,
                "url": url,
                "duration_s_target": duration_s,
                "interval_s": interval_s,
                "elapsed_wall_s": round(time.monotonic() - t_start, 1),
                "summary": summarize_samples(samples),
            }
            tmp = sp.with_suffix(".tmp")
            tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, sp)

            next_tick += interval_s
            wait_s = max(0.0, next_tick - time.monotonic())
            if duration_s - (time.monotonic() - t_start) <= 0:
                break
            sleep_fn(min(wait_s, max(0.0, duration_s - (time.monotonic() - t_start))))

    final = {
        "running": False,
        "url": url,
        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "duration_s_actual": round(time.monotonic() - t_start, 1),
        "summary": summarize_samples(samples),
    }
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, sp)
    return final


def summarize_jsonl(jsonl_path: str | Path) -> dict[str, Any]:
    samples = []
    for ln in Path(jsonl_path).read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            samples.append(json.loads(ln))
    return summarize_samples(samples)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="长稳采样记录器")
    ap.add_argument("--summarize", default=None, help="只对已有 JSONL 文件重算汇总并打印 JSON（不启动采样）")
    ap.add_argument("--url", default="http://127.0.0.1:8790/api/state")
    ap.add_argument("--duration-s", type=float, default=7200.0)
    ap.add_argument("--interval-s", type=float, default=30.0)
    ap.add_argument("--jsonl", required=False)
    ap.add_argument("--status", default=None)
    args = ap.parse_args(argv)
    if args.summarize:
        print(json.dumps(summarize_jsonl(args.summarize), ensure_ascii=False, indent=2))
        return 0
    if not args.jsonl:
        ap.error("--jsonl is required unless --summarize is used")
    res = run_sampler(args.url, args.duration_s, args.interval_s, args.jsonl, args.status)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
