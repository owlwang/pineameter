#!/usr/bin/env python3
"""Install / start / stop / inspect the board BLE maintenance systemd service over SSH.

Installs ONLY an independent lightweight daemon (`pineameter-ble-maint.service`) under
`/usr/local/lib/pineameter/ble_maintaind.py`. Never touches the measurement app directory,
Wi-Fi settings, camera, microphone, speaker, display, sensor `.ini` files or `/boot/configs`.
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_ble_service import build_ble_service  # noqa: E402

SERVICE_NAME = "pineameter-ble-maint.service"
BOARD_BIN_PATH = "/usr/local/lib/pineameter/ble_maintaind.py"
UNIT_PATH = f"/etc/systemd/system/{SERVICE_NAME}"

UNIT_TEXT = f"""[Unit]
Description=PineaMeter BLE Maintenance (Wi-Fi provisioning and diagnostics)
After=bluetooth.service
Wants=bluetooth.service

[Service]
Type=simple
Environment="LD_LIBRARY_PATH=/usr/local/lib:/usr/lib:/opt/lib:/opt/usr/lib:/soc/lib"
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/opt/bin:/opt/usr/bin"
ExecStart=/usr/bin/python3 {BOARD_BIN_PATH}
Restart=on-failure
RestartSec=3
Nice=5

[Install]
WantedBy=multi-user.target
"""


def default_host_from_devkit() -> str | None:
    cfg = ROOT / "vendor" / "pineacam-devkit" / ".maixpy" / "config.json"
    try:
        d = json.loads(cfg.read_text(encoding="utf-8"))
        cur = d.get("current_device", "default")
        dev = (d.get("devices") or {}).get(cur) or {}
        h = dev.get("host")
        return str(h) if h else None
    except Exception:
        return None


def _ssh_base(user: str, host: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", f"{user}@{host}"]


def _run_ssh(user: str, host: str, remote_cmd: str, timeout: int = 40) -> str:
    r = subprocess.run(_ssh_base(user, host) + [remote_cmd], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"SSH failed (rc={r.returncode}): {r.stderr.strip()[-300:]}")
    return r.stdout


def _run_remote_py(user: str, host: str, code: str, timeout: int = 40) -> str:
    b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
    return _run_ssh(user, host, f"echo {b64} | base64 -d | python3 -", timeout=timeout)


def install_service(user: str, host: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="ble_maint_build_") as td:
        local_py = Path(td) / "ble_maintaind.py"
        info = build_ble_service(local_py)
        scp_r = subprocess.run(
            ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", str(local_py), f"{user}@{host}:/tmp/.ble_maintaind.upload"],
            capture_output=True, text=True, timeout=60,
        )
        if scp_r.returncode != 0:
            raise RuntimeError(f"scp failed: {scp_r.stderr.strip()[-200:]}")

    code = f"""
import hashlib, json, os, subprocess
from pathlib import Path

bin_dst = Path({BOARD_BIN_PATH!r})
unit_dst = Path({UNIT_PATH!r})
expect_sha = {info["sha256"]!r}

raw = Path("/tmp/.ble_maintaind.upload").read_bytes()
assert hashlib.sha256(raw).hexdigest() == expect_sha, "uploaded sha mismatch"
bin_dst.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
tmp = bin_dst.with_name("ble_maintaind.py.tmp")
tmp.write_bytes(raw)
os.chmod(tmp, 0o755)
os.replace(tmp, bin_dst)
Path("/tmp/.ble_maintaind.upload").unlink(missing_ok=True)

u_tmp = unit_dst.with_name(unit_dst.name + ".tmp")
u_tmp.write_text({UNIT_TEXT!r}, encoding="utf-8")
os.chmod(u_tmp, 0o644)
os.replace(u_tmp, unit_dst)

for cmd in (["systemctl", "daemon-reload"], ["systemctl", "enable", {SERVICE_NAME!r}], ["systemctl", "restart", {SERVICE_NAME!r}]):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(cmd[1] + " failed: " + (r.stderr or r.stdout)[-200:])
print(json.dumps({{"installed": True, "sha256": expect_sha, "path": str(bin_dst)}}))
"""
    out = _run_remote_py(user, host, code, timeout=90)
    import time

    time.sleep(3)
    status_txt = _run_ssh(user, host, f"systemctl is-active {SERVICE_NAME} || true")
    active = status_txt.strip().splitlines()[-1].strip() if status_txt.strip() else ""
    logs = _run_ssh(user, host, f"journalctl -u {SERVICE_NAME} -n 12 --no-pager 2>/dev/null || true")
    result = {"ok": active == "active", "service_state": active, "install": json.loads([l for l in out.splitlines() if l.strip().startswith("{")][-1]), "journal_tail": logs[-1500:]}
    if not result["ok"]:
        raise RuntimeError(f"service not active after install: {result}")
    return result


def uninstall_service(user: str, host: str) -> dict:
    code = f"""
import subprocess
from pathlib import Path
for cmd in (["systemctl", "stop", {SERVICE_NAME!r}], ["systemctl", "disable", {SERVICE_NAME!r}]):
    subprocess.run(cmd, capture_output=True, text=True, timeout=30)
Path({UNIT_PATH!r}).unlink(missing_ok=True)
Path({BOARD_BIN_PATH!r}).unlink(missing_ok=True)
subprocess.run(["systemctl", "daemon-reload"], capture_output=True, text=True, timeout=20)
print(json.dumps({{"uninstalled": True}}))
"""
    out = _run_remote_py(user, host, code, timeout=60)
    return {"ok": True, "raw": out.strip()}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["build", "install", "uninstall", "start", "stop", "restart", "status"])
    p.add_argument("--host", default=None, help="板子 IP（默认读取开发包 .maixpy/config.json）")
    p.add_argument("--user", default="root")
    p.add_argument("--out", default=str(ROOT / "dist" / "ble_maintaind.py"))
    args = p.parse_args(argv)

    if args.action == "build":
        print(json.dumps(build_ble_service(args.out), ensure_ascii=False, indent=2))
        return 0

    host = args.host or default_host_from_devkit()
    if not host:
        print("未指定 --host 且未找到开发包 .maixpy/config.json 中的设备 IP", file=sys.stderr)
        return 2

    try:
        if args.action == "install":
            res = install_service(args.user, host)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.action == "uninstall":
            print(json.dumps(uninstall_service(args.user, host), ensure_ascii=False, indent=2))
            return 0
        if args.action in ("start", "stop", "restart"):
            _run_ssh(args.user, host, f"systemctl {args.action} {SERVICE_NAME}")
            print(f"{SERVICE_NAME} {args.action} OK on {host}")
            return 0
        # status
        txt = _run_ssh(args.user, host, f"systemctl is-active {SERVICE_NAME}; systemctl is-enabled {SERVICE_NAME}; journalctl -u {SERVICE_NAME} -n 15 --no-pager 2>/dev/null || true")
        print(txt)
        return 0
    except Exception as exc:
        print(f"操作失败: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
