#!/usr/bin/env python3
"""Onboard a PineaCAM board to the PineaMeter center server (MVP).

One command does:
  1. create a household (or reuse --household-id)
  2. create a one-time pairing code
  3. enroll a device -> device_id + device_secret
  4. write cloud config JSON (0600) to --out-config
  5. optionally merge the `cloud` block into the board's /root/tv_ratings/settings.json
     over SSH (`--ssh-host root@<board-ip>`), 0600 permissions.

Examples:
  # create household + enroll + save cloud_settings.json locally (copy to board later)
  python3 scripts/cloud_onboard.py --base-url http://192.168.30.20:8787 \
      --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" \
      --household-name "1号家庭" --location "北京·客厅" \
      --device-uid pinea-sn-001 --out-config private-notes/cloud_settings.json

  # reuse existing household and install directly on the board over SSH
  python3 scripts/cloud_onboard.py --base-url http://192.168.30.20:8787 \
      --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" \
      --household-id hh_xxxxxxxx --device-uid pinea-sn-001 --ssh-host root@192.168.30.239
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest


class OnboardError(RuntimeError):
    pass


def api_call(method: str, url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: float = 15.0) -> tuple[int, dict[str, Any]]:
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    req = urlrequest.Request(url, data=data, headers=h, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            obj = json.loads(raw.decode("utf-8")) if raw else {}
            return int(getattr(r, "status", 200)), obj if isinstance(obj, dict) else {}
    except urlerror.HTTPError as exc:
        raw = exc.read()
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            obj = {"error": raw[:200].decode("utf-8", "ignore")}
        return int(exc.code), obj if isinstance(obj, dict) else {"error": str(obj)}


def write_config_file(path: Path, cloud: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"cloud": cloud}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def install_settings_over_ssh(ssh_host: str, cloud: dict[str, Any], settings_path: str, timeout: float = 20.0) -> str:
    b64 = base64.b64encode(json.dumps(cloud, ensure_ascii=False).encode("utf-8")).decode("ascii")
    remote_py = (
        "import base64, json, os\n"
        f"cloud = json.loads(base64.b64decode('{b64}').decode('utf-8'))\n"
        f"path = {settings_path!r}\n"
        "existing = {}\n"
        "if os.path.isfile(path):\n"
        "    try:\n"
        "        obj = json.load(open(path, encoding='utf-8'))\n"
        "        if isinstance(obj, dict): existing = obj\n"
        "    except Exception:\n"
        "        existing = {}\n"
        "existing['cloud'] = cloud\n"
        "os.makedirs(os.path.dirname(path), exist_ok=True)\n"
        "tmp = path + '.tmp'\n"
        "with open(tmp, 'w', encoding='utf-8') as f:\n"
        "    json.dump(existing, f, ensure_ascii=False, indent=2)\n"
        "os.chmod(tmp, 0o600)\n"
        "os.replace(tmp, path)\n"
        "print('settings updated: ' + path)\n"
    )
    remote_cmd = "python3 - <<'PYEOF'\n" + remote_py + "PYEOF\n"
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=8",
        ssh_host,
        remote_cmd,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise OnboardError("SSH timeout while writing board settings")
    if r.returncode != 0:
        raise OnboardError(f"SSH settings update failed (rc={r.returncode}): {(r.stderr or r.stdout)[-200:]}")
    return (r.stdout or "").strip()


def onboard(args: argparse.Namespace) -> dict[str, Any]:
    base = args.base_url.rstrip("/")
    admin_token = (args.admin_token or os.environ.get("PINEAMETER_CENTER_ADMIN_TOKEN") or "").strip()
    if not admin_token:
        raise OnboardError("admin token is required (--admin-token or PINEAMETER_CENTER_ADMIN_TOKEN)")
    admin_h = {"X-Admin-Token": admin_token}

    household_id = (args.household_id or "").strip()
    household_name = (args.household_name or "").strip()
    if not household_id:
        if not household_name:
            raise OnboardError("pass --household-id or --household-name")
        members = []
        if args.members_json:
            try:
                members = json.loads(args.members_json)
            except Exception:
                raise OnboardError("--members-json must be valid JSON list")
        code, resp = api_call("POST", base + "/api/admin/households", {
            "name": household_name,
            "location": args.location or "",
            "members": members,
        }, admin_h)
        if code != 201 or not resp.get("ok"):
            raise OnboardError(f"create household failed HTTP {code}: {resp}")
        household_id = resp["household"]["id"]
        print(f"[1/4] 已创建家庭 {household_id} ({household_name})")
    else:
        print(f"[1/4] 使用已有家庭 {household_id}")

    code, pc = api_call("POST", base + "/api/admin/pairing-codes", {"household_id": household_id, "ttl_s": args.code_ttl}, admin_h)
    if code != 201 or not pc.get("ok"):
        raise OnboardError(f"create pairing code failed HTTP {code}: {pc}")
    print(f"[2/4] 生成一次性配对码 {pc['code']} (expires_at_ms={pc['expires_at_ms']})")

    device_uid = (args.device_uid or "").strip() or ("pinea-" + secrets.token_hex(4))
    code, enr = api_call("POST", base + "/v1/device/enroll", {
        "pairing_code": pc["code"],
        "device_uid": device_uid,
        "app_version": args.app_version,
        "firmware": args.firmware,
    })
    if code != 201 or not enr.get("ok"):
        raise OnboardError(f"device enroll failed HTTP {code}: {enr}")
    print(f"[3/4] 设备注册成功: device_id={enr['device_id']} device_uid={device_uid}")

    cloud = {
        "enabled": True,
        "base_url": base,
        "device_id": enr["device_id"],
        "device_secret": enr["device_secret"],
        "heartbeat_interval_s": args.heartbeat_interval_s,
        "sync_interval_s": args.sync_interval_s,
        "batch_max_rows": args.batch_max_rows,
        "lag_seconds": args.lag_seconds,
    }
    if args.out_config:
        out_path = Path(args.out_config)
        write_config_file(out_path, cloud)
        print(f"[4/4] 云配置已写入 {out_path} (0600)")

    ssh_result = ""
    if args.ssh_host:
        ssh_result = install_settings_over_ssh(args.ssh_host, cloud, args.board_settings_path)
        print(f"[4/4] 已通过 SSH 合并写入板端设置: {ssh_result or args.board_settings_path} (0600)")
        if not args.out_config:
            # also save a local copy for reference/backup, 0600
            backup = Path("private-notes") / f"cloud_settings_{device_uid}.json"
            try:
                write_config_file(backup, cloud)
                print(f"      本地备份: {backup} (0600)")
            except Exception:
                pass

    if not args.out_config and not args.ssh_host:
        print("[4/4] 未指定 --out-config/--ssh-host，云配置如下（请保存到板端并设 0600）：")
        print(json.dumps({"cloud": cloud}, ensure_ascii=False, indent=2))

    return {
        "ok": True,
        "household_id": household_id,
        "device_id": enr["device_id"],
        "device_uid": device_uid,
        "base_url": base,
        "out_config": args.out_config or "",
        "ssh_host": args.ssh_host or "",
        "ssh_result": ssh_result,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Onboard a PINEA board to PineaMeter center server")
    p.add_argument("--base-url", required=True, help="center server URL reachable from the board, e.g. http://192.168.30.20:8787")
    p.add_argument("--admin-token", default=None, help="center admin token (or env PINEAMETER_CENTER_ADMIN_TOKEN)")
    p.add_argument("--household-id", default=None, help="existing household id; omit to create a new one")
    p.add_argument("--household-name", default=None, help="new household name (when --household-id omitted)")
    p.add_argument("--location", default="")
    p.add_argument("--members-json", default="", help='e.g. \'[{"member_id":"M1","label":"本人","age_band":"25-34","gender":"男"}]\'')
    p.add_argument("--code-ttl", type=int, default=86400, help="pairing code TTL seconds")
    p.add_argument("--device-uid", default="", help="stable board serial/name; default random pinea-xxxx")
    p.add_argument("--app-version", default="0.1.0")
    p.add_argument("--firmware", default="")
    p.add_argument("--out-config", default=None, help="write cloud config JSON (0600) to this local path")
    p.add_argument("--ssh-host", default=None, help="e.g. root@192.168.30.239; merge cloud block into board settings.json")
    p.add_argument("--board-settings-path", default="/root/tv_ratings/settings.json")
    p.add_argument("--heartbeat-interval-s", type=float, default=60.0)
    p.add_argument("--sync-interval-s", type=float, default=600.0)
    p.add_argument("--batch-max-rows", type=int, default=500)
    p.add_argument("--lag-seconds", type=int, default=30)
    args = p.parse_args(argv)
    if args.sync_interval_s < 5:
        args.sync_interval_s = 5
    try:
        res = onboard(args)
    except OnboardError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    print("[PASS] 设备接入完成")
    print("device_id:", res["device_id"], "| household_id:", res["household_id"], "| base_url:", res["base_url"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
