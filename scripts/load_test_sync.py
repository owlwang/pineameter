#!/usr/bin/env python3
"""Fleet-scale load & integrity test for PineaMeter Center.

Simulates thousands of devices enrolling, heartbeating and uploading gzip batches
over real HTTP. Measures throughput, p50/p95/p99/max latencies, status histograms and
retries, then reconciles three sources of truth:
  1) Expected unique rows/batches computed from the client-side send plan
  2) Server SQLite ground-truth COUNT(*) queries
  3) Server O(1) counter caches (device_counters / table_counters / API overview)
Also re-sends already accepted batches to verify idempotent deduplication under load.

Examples:
  # Self-hosted temporary center, 2000 devices x 2 batches x 20 rows:
  python3 scripts/load_test_sync.py --devices 2000 --batches-per-device 2 --rows-per-batch 20

  # Against an already running center server:
  python3 scripts/load_test_sync.py --base-url http://127.0.0.1:8787 \
      --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" --devices 3000 --client-concurrency 200
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import math
from pathlib import Path
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

ROOT = Path(__file__).resolve().parents[1]


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil(p * len(sorted_vals))) - 1))
    return round(sorted_vals[idx], 2)


def _latency_stats(vals: list[float]) -> dict[str, float]:
    s = sorted(vals)
    return {
        "p50": _percentile(s, 0.50),
        "p95": _percentile(s, 0.95),
        "p99": _percentile(s, 0.99),
        "max": round(s[-1], 2) if s else 0.0,
    }


def _http_json(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = 20.0,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    hdrs = {"Accept": "application/json"}
    hdrs.update(headers or {})
    req = urlrequest.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout_s) as r:
            raw = r.read()
            obj = json.loads(raw.decode("utf-8")) if raw else {}
            return int(r.status), (obj if isinstance(obj, dict) else {}), dict(r.headers)
    except urlerror.HTTPError as e:
        raw = e.read(2048)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            obj = {}
        hdrs_out = dict(e.headers) if e.headers else {}
        return int(e.code), (obj if isinstance(obj, dict) else {}), hdrs_out


def _request_with_retry(
    method: str,
    url: str,
    *,
    body: bytes | None,
    headers: dict[str, str],
    retries: int,
    timeout_s: float,
) -> tuple[int, dict[str, Any], float, int]:
    """Returns (final_http_status, json_obj, latency_ms_excluding_retry_sleep, retry_count)."""
    lat_ms = 0.0
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        try:
            st, obj, hdrs = _http_json(method, url, body=body, headers=headers, timeout_s=timeout_s)
        except Exception as e:
            st, obj, hdrs = -1, {"error": type(e).__name__}, {}
        lat_ms += (time.monotonic() - t0) * 1000.0
        if st in (429, 500, 502, 503, 504) or st == -1:
            if attempt < retries:
                ra = None
                try:
                    ra = hdrs.get("Retry-After")
                    ra_f = float(ra) if ra is not None else None
                except (TypeError, ValueError):
                    ra_f = None
                delay = ra_f if (ra_f is not None and ra_f > 0) else min(3.0, 0.15 * (2 ** attempt)) * random.uniform(0.5, 1.5)
                time.sleep(min(10.0, delay))
                continue
        return st, obj, lat_ms, attempt
    return st, obj, lat_ms, retries


def _make_batch_gz(device_id: str, dev_idx: int, b_idx: int, rows_per_batch: int, base_ts_s: int) -> tuple[str, bytes]:
    bid = f"b_load_{dev_idx:05d}_{b_idx:04d}"
    rows = []
    start_s = base_ts_s + b_idx * rows_per_batch
    for r in range(rows_per_batch):
        rows.append({
            "session_id": f"sess_load_{dev_idx:05d}",
            "ts_sec": start_s + r,
            "viewer_key": "V1",
            "present": 1,
            "posture": "sitting",
            "facing_tv": 1,
            "gaze_target": "tv",
            "expression": "neutral",
            "channel_id": "ch_demo",
        })
    payload = {
        "schema_version": 1,
        "batch_id": bid,
        "device_id": device_id,
        "generated_at_ms": start_s * 1000,
        "tables": {"viewer_seconds": rows},
    }
    raw = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return bid, raw


def run_load_test(opts: dict[str, Any] | None = None) -> dict[str, Any]:
    o = dict(opts or {})
    devices = max(1, int(o.get("devices", 2000)))
    households = max(1, min(devices, int(o.get("households", min(100, max(1, devices // 20))))))
    batches_per_device = max(1, int(o.get("batches_per_device", 2)))
    rows_per_batch = max(1, int(o.get("rows_per_batch", 20)))
    client_concurrency = max(1, int(o.get("client_concurrency", 128)))
    server_workers = max(1, int(o.get("server_workers", 128)))
    server_queue = max(0, int(o.get("server_queue", 512)))
    retries = max(0, int(o.get("retries", 4)))
    timeout_s = float(o.get("timeout_s", 20.0))
    archive_batches = bool(o.get("archive_batches", True))
    admin_token = str(o.get("admin_token") or "load-test-admin-token-0123456789")
    base_url = str(o.get("base_url") or "").strip().rstrip("/")

    srv_proc: subprocess.Popen | None = None
    tmp_dir: Path | None = None
    server_cwd = ROOT

    if not base_url:
        data_dir_str = o.get("data_dir")
        if data_dir_str:
            data_dir = Path(data_dir_str)
            data_dir.mkdir(parents=True, exist_ok=True)
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix="pineameter_load_"))
            data_dir = tmp_dir / "center"
        # Pick an unused loopback port, then start real server CLI in its own OS process (no shared GIL with clients).
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
            sk.bind(("127.0.0.1", 0))
            port = int(sk.getsockname()[1])
        cmd = [
            sys.executable, "-B", str(ROOT / "server" / "center_server.py"), "serve",
            "--host", "127.0.0.1", "--port", str(port), "--data-dir", str(data_dir),
            "--max-workers", str(server_workers), "--max-queue", str(server_queue),
            "--group-commit-size", str(int(o.get("group_commit_size", 32))),
            "--group-commit-window-ms", str(float(o.get("group_commit_window_ms", 4.0))),
        ]
        if not archive_batches:
            cmd.append("--no-batch-archive")
        import os as _os
        env = dict(_os.environ, PINEAMETER_CENTER_ADMIN_TOKEN=admin_token, PYTHONDONTWRITEBYTECODE="1")
        srv_proc = subprocess.Popen(cmd, cwd=str(server_cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        base_url = f"http://127.0.0.1:{port}"
        # Wait for /api/health
        deadline = time.monotonic() + 20.0
        up_ok = False
        while time.monotonic() < deadline:
            try:
                st, _b, _h = _http_json("GET", base_url + "/api/health", timeout_s=2.0)
                if st == 200:
                    up_ok = True
                    break
            except Exception:
                pass
            time.sleep(0.05)
        if not up_ok:
            srv_proc.kill()
            out, err = srv_proc.communicate(timeout=5)
            raise RuntimeError(f"center subprocess failed to start: {out.decode(errors='ignore')[-500:]} {err.decode(errors='ignore')[-500:]}")
        db_path = data_dir / "center.db"
    else:
        db_path = Path(o["db_path"]) if o.get("db_path") else None

    base_ts_s = int(time.time()) - 10_000
    admin_h = {"X-Admin-Token": admin_token, "Content-Type": "application/json"}
    report: dict[str, Any] = {
        "config": {
            "devices": devices,
            "households": households,
            "batches_per_device": batches_per_device,
            "rows_per_batch": rows_per_batch,
            "client_concurrency": client_concurrency,
            "server_workers": server_workers,
            "server_queue": server_queue,
            "retries": retries, "group_commit_size": int(o.get("group_commit_size", 32)), "group_commit_window_ms": float(o.get("group_commit_window_ms", 4.0)),
        }
    }

    pool = ThreadPoolExecutor(max_workers=client_concurrency)
    try:
        # Phase 0: households + bulk pairing codes
        t0 = time.monotonic()
        hh_ids: list[str] = []
        for i in range(households):
            st, hh, _ = _http_json(
                "POST", base_url + "/api/admin/households",
                body=json.dumps({"name": f"压测家庭-{i:04d}", "location": "loadtest"}, ensure_ascii=False).encode("utf-8"),
                headers=admin_h, timeout_s=timeout_s,
            )
            if st != 201:
                raise RuntimeError(f"create household failed HTTP {st}: {hh}")
            hh_ids.append(hh["household"]["id"])

        codes_by_hh: dict[str, list[str]] = {}
        for i, hid in enumerate(hh_ids):
            cnt = devices // households + (1 if i < (devices % households) else 0)
            if cnt <= 0:
                continue
            st, b, _ = _http_json(
                "POST", base_url + "/api/admin/pairing-codes/batch",
                body=json.dumps({"household_id": hid, "count": cnt, "ttl_s": 3600}).encode("utf-8"),
                headers=admin_h, timeout_s=timeout_s,
            )
            if st != 201:
                raise RuntimeError(f"bulk pairing codes failed HTTP {st}: {b}")
            codes_by_hh[hid] = list(b["codes"])
        code_plan: list[tuple[str, str]] = []
        for hid in hh_ids:
            for c in codes_by_hh.get(hid, []):
                code_plan.append((c, hid))
        setup_s = time.monotonic() - t0

        # Phase 1: concurrent enroll via real HTTP
        t1 = time.monotonic()

        def _enroll(item: tuple[int, tuple[str, str]]) -> dict[str, Any]:
            idx, (code, hid) = item
            body = json.dumps({"pairing_code": code, "device_uid": f"load-dev-{idx:06d}", "app_version": "0.2.0", "firmware": "loadtest"}).encode("utf-8")
            st, obj, lat, rt = _request_with_retry(
                "POST", base_url + "/v1/device/enroll", body=body,
                headers={"Content-Type": "application/json"}, retries=retries, timeout_s=timeout_s,
            )
            return {"st": st, "obj": obj, "lat": lat, "retries": rt}

        enr_results = list(pool.map(_enroll, list(enumerate(code_plan))))
        enroll_s = time.monotonic() - t1
        enr_fail = sum(1 for r in enr_results if r["st"] != 201 or not r["obj"].get("ok"))
        devices_info: list[tuple[str, str]] = []
        for r in enr_results:
            if r["st"] == 201 and r["obj"].get("ok"):
                devices_info.append((r["obj"]["device_id"], r["obj"]["device_secret"]))
        report["enroll"] = {
            "wall_s": round(enroll_s, 3),
            "ok": len(devices_info),
            "fail": enr_fail,
            "per_s": round(len(devices_info) / enroll_s, 1) if enroll_s > 0 else 0,
            "retries": sum(r["retries"] for r in enr_results),
        }
        if enr_fail or len(devices_info) != devices:
            raise RuntimeError(f"enroll failed for {enr_fail} devices; cannot continue clean load measurement")

        # Phase 2: simultaneous heartbeat burst
        t2 = time.monotonic()

        def _hb(dinfo: tuple[str, str]) -> dict[str, Any]:
            did, sec = dinfo
            body = json.dumps({"app_version": "0.2.0", "stats": {"pending": {"viewer_seconds": 100}}}).encode("utf-8")
            st, obj, lat, rt = _request_with_retry(
                "POST", base_url + "/v1/device/heartbeat", body=body,
                headers={"X-Device-Id": did, "Authorization": "Bearer " + sec, "Content-Type": "application/json"},
                retries=retries, timeout_s=timeout_s,
            )
            return {"st": st, "ok": bool(obj.get("ok")), "lat": lat, "retries": rt}

        hb_results = list(pool.map(_hb, devices_info))
        hb_s = time.monotonic() - t2
        hb_lats = [r["lat"] for r in hb_results]
        hb_fail = sum(1 for r in hb_results if r["st"] != 200 or not r["ok"])
        report["heartbeat"] = {
            "count": len(hb_results),
            "wall_s": round(hb_s, 3),
            "req_per_s": round(len(hb_results) / hb_s, 1) if hb_s > 0 else 0,
            "fail": hb_fail,
            "retries": sum(r["retries"] for r in hb_results),
            "latency_ms": _latency_stats(hb_lats),
            "status_hist": dict(sorted(Counter(r["st"] for r in hb_results).items())),
        }

        # Phase 3: simultaneous batch upload burst (each device uploads its batches sequentially)
        base_ts_map = {did: base_ts_s + i * 100 for i, (did, _s) in enumerate(devices_info)}
        t3 = time.monotonic()

        def _upload(dinfo_idx: tuple[int, tuple[str, str]]) -> dict[str, Any]:
            idx, (did, sec) = dinfo_idx
            hdrs = {
                "X-Device-Id": did,
                "Authorization": "Bearer " + sec,
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
            }
            statuses: Counter[int] = Counter()
            lats: list[float] = []
            rt_sum = 0
            batches_ok = 0
            bytes_sent = 0
            for b_idx in range(batches_per_device):
                bid, raw = _make_batch_gz(did, idx, b_idx, rows_per_batch, base_ts_map[did])
                st, obj, lat, rt = _request_with_retry(
                    "POST", base_url + "/v1/device/batches", body=raw, headers=hdrs,
                    retries=retries, timeout_s=timeout_s,
                )
                statuses[st] += 1
                lats.append(lat)
                rt_sum += rt
                bytes_sent += len(raw)
                if st == 200 and obj.get("ok"):
                    batches_ok += 1
            return {
                "statuses": statuses, "lats": lats, "retries": rt_sum,
                "batches_ok": batches_ok, "bytes_sent": bytes_sent,
            }

        up_results = list(pool.map(_upload, list(enumerate(devices_info))))
        up_s = time.monotonic() - t3
        all_lats: list[float] = []
        tot_status: Counter[int] = Counter()
        tot_ok = 0
        tot_rt = 0
        tot_bytes = 0
        for r in up_results:
            all_lats.extend(r["lats"])
            tot_status.update(r["statuses"])
            tot_ok += r["batches_ok"]
            tot_rt += r["retries"]
            tot_bytes += r["bytes_sent"]
        expected_batches = devices * batches_per_device
        expected_rows = expected_batches * rows_per_batch
        report["upload"] = {
            "expected_batches": expected_batches,
            "accepted_unique_batches": tot_ok,
            "wall_s": round(up_s, 3),
            "batches_per_s": round(tot_ok / up_s, 1) if up_s > 0 else 0,
            "rows_per_s": round((tot_ok * rows_per_batch) / up_s, 1) if up_s > 0 else 0,
            "compressed_MB": round(tot_bytes / (1024 * 1024), 2),
            "retries": tot_rt,
            "status_hist": dict(sorted(tot_status.items())),
            "latency_ms": _latency_stats(all_lats),
        }

        # Phase 4: idempotent replay of a sample of already accepted batches
        sample_n = min(200, max(1, len(devices_info) // 10))
        sample_idx = list(range(0, sample_n))
        replay_dup = 0

        def _replay(idx: int) -> bool:
            did, sec = devices_info[idx]
            bid, raw = _make_batch_gz(did, idx, 0, rows_per_batch, base_ts_map[did])
            st, obj, _lat, _rt = _request_with_retry(
                "POST", base_url + "/v1/device/batches", body=raw,
                headers={"X-Device-Id": did, "Authorization": "Bearer " + sec, "Content-Type": "application/json", "Content-Encoding": "gzip"},
                retries=retries, timeout_s=timeout_s,
            )
            return st == 200 and bool(obj.get("duplicate"))

        non_dup_replay = 0
        for ok_dup in pool.map(_replay, sample_idx):
            if ok_dup:
                replay_dup += 1
            else:
                non_dup_replay += 1

        # Phase 5: three-way integrity reconciliation
        summary_st, summary_obj, _ = _http_json(
            "GET", base_url + "/api/admin/summary", headers=admin_h, timeout_s=timeout_s,
        )
        api_summary = summary_obj.get("summary", {}) if summary_st == 200 else {}

        integ: dict[str, Any] = {"checked": False, "ok": False}
        if isinstance(summary_obj.get("metrics"), dict):
            report["server_batch_ms"] = summary_obj["metrics"].get("batch_ms", {})
        if db_path is not None and db_path.is_file():
            conn = sqlite3.connect(str(db_path), timeout=30.0)
            try:
                b_cnt = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
                r_cnt = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                vs_cnt = conn.execute("SELECT COUNT(*) FROM records WHERE table_name='viewer_seconds'").fetchone()[0]
                dc_b = conn.execute("SELECT COALESCE(SUM(batch_count),0) FROM device_counters").fetchone()[0]
                dc_r = conn.execute("SELECT COALESCE(SUM(row_count),0) FROM device_counters").fetchone()[0]
                tc_row = conn.execute("SELECT row_count FROM table_counters WHERE table_name='viewer_seconds'").fetchone()
                tc_vs = int(tc_row[0]) if tc_row else 0
            finally:
                conn.close()
            ok_all = (
                b_cnt == expected_batches
                and vs_cnt == expected_rows
                and dc_b == b_cnt
                and dc_r == r_cnt
                and tc_vs == vs_cnt
                and non_dup_replay == 0
                and int(api_summary.get("batches_total", -1)) == b_cnt
            )
            integ = {
                "checked": True,
                "ok": bool(ok_all),
                "expected_batches": expected_batches,
                "db_batches": b_cnt,
                "expected_viewer_rows": expected_rows,
                "db_viewer_rows": vs_cnt,
                "device_counters_batch_sum": dc_b,
                "device_counters_row_sum": dc_r,
                "table_counters_viewer": tc_vs,
                "db_total_records": r_cnt,
                "api_summary_batches_total": api_summary.get("batches_total"),
                "replay_checked": sample_n,
                "replay_duplicates_ok": replay_dup,
                "replay_unexpected_new": non_dup_replay,
            }
        report["integrity"] = integ
        report["setup_wall_s"] = round(setup_s, 3)
        report["ok"] = bool(integ.get("ok")) and hb_fail == 0 and enr_fail == 0 and tot_ok == expected_batches
        return report
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        if srv_proc is not None:
            srv_proc.terminate()
            try:
                srv_proc.wait(timeout=10)
            except Exception:
                srv_proc.kill()
                srv_proc.wait(timeout=5)
            if srv_proc.stdout:
                srv_proc.stdout.close()
            if srv_proc.stderr:
                srv_proc.stderr.close()
        if tmp_dir is not None and not o.get("keep_data"):
            shutil.rmtree(tmp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="PineaMeter Center fleet load & integrity test")
    p.add_argument("--base-url", default="", help="external center URL (default: spin up temporary in-process server)")
    p.add_argument("--admin-token", default=None, help="admin token (required for external server unless env PINEAMETER_CENTER_ADMIN_TOKEN)")
    p.add_argument("--data-dir", default=None, help="server data dir when self-hosting (default: temp dir removed on exit)")
    p.add_argument("--keep-data", action="store_true")
    p.add_argument("--devices", type=int, default=2000)
    p.add_argument("--households", type=int, default=None)
    p.add_argument("--batches-per-device", type=int, default=2)
    p.add_argument("--rows-per-batch", type=int, default=20)
    p.add_argument("--client-concurrency", type=int, default=128)
    p.add_argument("--server-workers", type=int, default=128)
    p.add_argument("--server-queue", type=int, default=512)
    p.add_argument("--retries", type=int, default=4)
    p.add_argument("--group-commit-size", type=int, default=32)
    p.add_argument("--group-commit-window-ms", type=float, default=4.0)
    p.add_argument("--no-batch-archive", action="store_true")
    p.add_argument("--json", dest="json_path", default=None, help="write JSON report to path")
    args = p.parse_args(argv)

    import os
    token = args.admin_token or os.environ.get("PINEAMETER_CENTER_ADMIN_TOKEN") or "load-test-admin-token-0123456789"
    opts: dict[str, Any] = {
        "devices": args.devices,
        "batches_per_device": args.batches_per_device,
        "rows_per_batch": args.rows_per_batch,
        "client_concurrency": args.client_concurrency,
        "server_workers": args.server_workers,
        "server_queue": args.server_queue,
        "retries": args.retries,
        "group_commit_size": args.group_commit_size,
        "group_commit_window_ms": args.group_commit_window_ms,
        "archive_batches": not args.no_batch_archive,
        "admin_token": token,
        "keep_data": args.keep_data,
    }
    if args.base_url:
        opts["base_url"] = args.base_url
        opts["db_path"] = None
    if args.households:
        opts["households"] = args.households
    if args.data_dir:
        opts["data_dir"] = args.data_dir

    rep = run_load_test(opts)
    print("\n================ Fleet Load Test Report ================")
    print(f"Devices={rep['config']['devices']}  ClientConcurrency={rep['config']['client_concurrency']}  ServerWorkers={rep['config']['server_workers']}")
    e, h, u, ig = rep["enroll"], rep["heartbeat"], rep["upload"], rep["integrity"]
    print(f"Enroll    : {e['ok']}/{rep['config']['devices']} OK in {e['wall_s']}s ({e['per_s']}/s), retries={e['retries']}")
    print(f"Heartbeat : {h['count']} sent in {h['wall_s']}s ({h['req_per_s']}/s), fail={h['fail']}, retries={h['retries']}, lat ms={h['latency_ms']}, status={h['status_hist']}")
    print(f"Upload    : {u['accepted_unique_batches']}/{u['expected_batches']} batches in {u['wall_s']}s -> {u['batches_per_s']} batch/s, {u['rows_per_s']} row/s, retries={u['retries']}, lat ms={u['latency_ms']}, status={u['status_hist']}")
    print(f"ServerBatchMs: {rep.get('server_batch_ms')}")
    print(f"Integrity : ok={ig.get('ok')} batches db={ig.get('db_batches')}/cnt={ig.get('device_counters_batch_sum')} rows db={ig.get('db_viewer_rows')}/exp={ig.get('expected_viewer_rows')}/tc={ig.get('table_counters_viewer')} replay_unexpected={ig.get('replay_unexpected_new')}")
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("JSON report written:", args.json_path)
    print("RESULT:", "PASS" if rep["ok"] else "FAIL")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
