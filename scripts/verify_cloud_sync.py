#!/usr/bin/env python3
"""Real-board sync integration checker (run on Mac, polls center server).

Waits until the target device has:
  - a recent heartbeat (last_seen_ms fresh)
  - at least --min-batches uploaded batches
  - at least --min-rows indexed rows
Then prints device/batch/row summary and exits 0. Exits 1 on timeout.

Examples:
  python3 scripts/verify_cloud_sync.py --base-url http://192.168.30.20:8787 \
      --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" --device-uid pinea-sn-001 --timeout 120

  # if you know device_id:
  python3 scripts/verify_cloud_sync.py --base-url http://127.0.0.1:8787 \
      --admin-token test-admin-token-0123456789 --device-id dev_xxxxxxxxxxxx --timeout 30
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest


def fetch_overview(
    base_url: str,
    admin_token: str,
    timeout: float = 10.0,
    *,
    device_id: str | None = None,
    device_uid: str | None = None,
) -> dict[str, Any]:
    from urllib.parse import urlencode

    qs: dict[str, str] = {}
    if device_id:
        qs["device_id"] = device_id
    elif device_uid:
        qs["device_uid"] = device_uid
    url = base_url.rstrip("/") + "/api/admin/overview"
    if qs:
        url += "?" + urlencode(qs)
    req = urlrequest.Request(
        url,
        headers={"X-Admin-Token": admin_token, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as r:
            obj = json.loads(r.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "ignore")
        raise RuntimeError(f"overview HTTP {exc.code}: {detail[:160]}") from None
    if not isinstance(obj, dict) or not obj.get("ok"):
        raise RuntimeError(f"overview error: {obj}")
    return obj


def pick_device(overview: dict[str, Any], device_id: str | None, device_uid: str | None) -> dict[str, Any] | None:
    devices = overview.get("devices") if isinstance(overview.get("devices"), list) else []
    if device_id:
        for d in devices:
            if d.get("device_id") == device_id:
                return d
        return None
    if device_uid:
        for d in devices:
            if d.get("device_uid") == device_uid:
                return d
        return None
    if not devices:
        return None
    return sorted(devices, key=lambda d: int(d.get("last_seen_ms") or 0), reverse=True)[0]


def check_once(overview: dict[str, Any], args: argparse.Namespace, now_ms: int) -> tuple[bool, dict[str, Any] | None, str]:
    dev = pick_device(overview, args.device_id, args.device_uid)
    if dev is None:
        return False, None, "waiting for device to appear / register"
    last = int(dev.get("last_seen_ms") or 0)
    age_ms = now_ms - last if last else None
    fresh = bool(last) and (args.max_heartbeat_age_s <= 0 or age_ms <= args.max_heartbeat_age_s * 1000)
    batches = int(dev.get("batch_count") or 0)
    rows = int(dev.get("row_count") or 0)
    ok = bool(fresh and batches >= args.min_batches and rows >= args.min_rows)
    detail = (
        f"device={dev.get('device_id')} uid={dev.get('device_uid')} "
        f"last_seen_age_s={None if age_ms is None else round(age_ms / 1000.0, 1)} "
        f"batches={batches} rows={rows}"
    )
    if not fresh:
        detail += " [waiting fresh heartbeat]"
    if batches < args.min_batches:
        detail += f" [need batches>={args.min_batches}]"
    if rows < args.min_rows:
        detail += f" [need rows>={args.min_rows}]"
    return ok, dev, detail


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Verify PINEA board -> center server sync (MVP)")
    p.add_argument("--base-url", required=True)
    p.add_argument("--admin-token", default=None, help="or env PINEAMETER_CENTER_ADMIN_TOKEN")
    p.add_argument("--device-id", default=None)
    p.add_argument("--device-uid", default=None)
    p.add_argument("--timeout", type=float, default=120.0, help="total wait seconds (0 = single check)")
    p.add_argument("--interval", type=float, default=3.0)
    p.add_argument("--min-batches", type=int, default=1)
    p.add_argument("--min-rows", type=int, default=1)
    p.add_argument("--max-heartbeat-age-s", type=float, default=180.0, help="0 disables freshness check")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    token = (args.admin_token or os.environ.get("PINEAMETER_CENTER_ADMIN_TOKEN") or "").strip()
    if not token:
        print("[FAIL] admin token required (--admin-token or PINEAMETER_CENTER_ADMIN_TOKEN)", file=sys.stderr)
        return 1
    deadline = time.time() + max(0.0, args.timeout)
    last_detail = "starting"
    last_dev = None
    while True:
        try:
            ov = fetch_overview(
                args.base_url,
                token,
                device_id=args.device_id,
                device_uid=args.device_uid,
            )
        except Exception as exc:
            last_detail = f"center unreachable: {exc}"
            print(f"[WAIT] {last_detail}", flush=True)
            if time.time() >= deadline:
                break
            time.sleep(max(0.2, args.interval))
            continue
        ok, dev, detail = check_once(ov, args, int(time.time() * 1000))
        last_detail = detail
        last_dev = dev
        if args.json:
            print(json.dumps({"ok": ok, "detail": detail, "device": dev, "row_counts": ov.get("row_counts")}, ensure_ascii=False))
        else:
            print(("[PASS] " if ok else "[WAIT] ") + detail, flush=True)
        if ok:
            if not args.json:
                hh = next((h for h in ov.get("households", []) if h.get("id") == dev.get("household_id")), {}) if dev else {}
                print(f"       家庭: {hh.get('name', '-')} ({hh.get('id', '-')})", flush=True)
                print(f"       服务端行统计: {json.dumps(ov.get('row_counts', {}), ensure_ascii=False)}", flush=True)
                latest = [b for b in ov.get("batches", []) if b.get("device_id") == dev.get("device_id")][:3]
                for b in latest:
                    print(f"       最近批次 {b.get('batch_id')} rows={b.get('rows')} received_ms={b.get('received_at_ms')}", flush=True)
            return 0
        if time.time() >= deadline:
            break
        time.sleep(max(0.2, args.interval))

    print("[FAIL] timeout waiting for board sync: " + last_detail, file=sys.stderr)
    if last_dev:
        print("[FAIL] last device snapshot: " + json.dumps(last_dev, ensure_ascii=False)[:500], file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
