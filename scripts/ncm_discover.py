#!/usr/bin/env python3
"""Discover PineaMeter board over USB NCM/RNDIS link-local point-to-point connection (read-only).

Why this exists:
- MaixCAM2 / PineaCAM boards create USB virtual NICs (NCM + RNDIS) by default when connected by a data USB cable.
- Official MaixPy rule: computer USB NIC gets e.g. 10.131.167.100 and the board IP is the same /24 ending in .1 (10.131.167.1).
- Board web server binds 127.0.0.1 by default for security; over USB point-to-point link we can always reach SSH (port 22),
  then forward local port -> board 127.0.0.1:8790 without exposing the web service to any LAN.

Safety / scope guarantees:
- Pure stdlib, read-only on host: runs networksetup/ipconfig/ifconfig/arp queries only; never edits network settings.
- Never scans LAN subnets; only probes IPs derived from USB/NCM/RNDIS interfaces (or explicit --ip arguments).
- SSH probe only connects and reads the SSH banner, then closes (no login, no auth attempt, no command sent).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import ipaddress
import json
import platform
import re
import socket
import subprocess
import sys
import urllib.request
from typing import Any, Callable

RunCmd = Callable[[list[str], float], tuple[int, str]]

USB_PORT_HINTS = ("usb", "ncm", "rndis", "ethernet adapter", "usb ethernet", "usb 10/100", "lan adapter")


def default_run_cmd(argv: list[str], timeout_s: float = 3.0) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        return r.returncode, r.stdout or ""
    except Exception as e:
        return 1, str(e)


def parse_hardware_ports(text: str) -> dict[str, str]:
    """Parse `networksetup -listallhardwareports` -> {device: hardware_port_label}."""
    out: dict[str, str] = {}
    cur_label = ""
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("Hardware Port:"):
            cur_label = s.split(":", 1)[1].strip()
        elif s.startswith("Device:") and cur_label:
            dev = s.split(":", 1)[1].strip()
            if dev:
                out[dev] = cur_label
    return out


def is_usb_interface_label(label: str, dev: str = "") -> bool:
    low = (label or "").lower()
    if any(h in low for h in USB_PORT_HINTS):
        return True
    d = (dev or "").lower()
    return d.startswith("usb") or d.startswith("enx")


def peer_octet_one(mac_ip: str) -> str | None:
    """Official rule: computer .x /24 -> board .1 (e.g. 10.131.167.100 -> 10.131.167.1)."""
    try:
        addr = ipaddress.ip_address(str(mac_ip).strip())
    except ValueError:
        return None
    if addr.version != 4:
        return None
    if not (addr.is_private or str(addr).startswith("169.254.")):
        return None
    parts = str(addr).split(".")
    return ".".join(parts[:3] + ["1"])


def discover_candidate_ips(
    run: RunCmd = default_run_cmd,
    system_name: str | None = None,
    extra_ips: list[str] | None = None,
) -> list[str]:
    """Collect board candidate IPs from host USB/NCM/RNDIS interfaces only (never Wi-Fi/LAN)."""
    cands: list[str] = []
    sysname = system_name or platform.system()

    def add(ip: str | None):
        if ip and ip not in cands:
            cands.append(ip)

    for ip in extra_ips or []:
        ip_s = str(ip).strip()
        if ip_s:
            try:
                ipaddress.ip_address(ip_s)
                add(ip_s)
            except ValueError:
                continue

    if sysname == "Darwin":
        rc, hw_txt = run(["networksetup", "-listallhardwareports"], 3.0)
        dev_map = parse_hardware_ports(hw_txt) if rc == 0 else {}
        usb_devs = [d for d, label in dev_map.items() if is_usb_interface_label(label, d)]
        # Also include ifconfig-listed devices named like USB even if networksetup misses them
        rc_if, if_txt = run(["ifconfig", "-l"], 2.0)
        if rc_if == 0:
            for d in if_txt.split():
                if is_usb_interface_label("", d) and d not in usb_devs:
                    usb_devs.append(d)
        for dev in usb_devs:
            label = dev_map.get(dev, dev)
            rc_ip, ip_txt = run(["ipconfig", "getifaddr", dev], 2.0)
            if rc_ip == 0 and ip_txt.strip():
                add(peer_octet_one(ip_txt.strip()))
            # Fallback parse ifconfig <dev> for link-local inet
            rc_if2, ftxt = run(["ifconfig", dev], 2.0)
            if rc_if2 == 0:
                for m in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", ftxt):
                    add(peer_octet_one(m.group(1)))
            # ARP neighbors on this interface (link-local peers that are not our own address)
            rc_a, atxt = run(["arp", "-an", "-i", dev], 2.0)
            if rc_a == 0:
                for m in re.finditer(r"\((\d+\.\d+\.\d+\.\d+)\)", atxt):
                    a_ip = m.group(1)
                    if a_ip.startswith("169.254.") and not a_ip.endswith(".255"):
                        add(a_ip)
    else:
        # Linux: interfaces named usb0/usb1 or enx<MAC> with IPv4 -> peer .1
        rc, out = run(["ip", "-o", "-4", "addr", "show"], 3.0)
        if rc == 0:
            for ln in out.splitlines():
                parts = ln.split()
                if len(parts) < 4 or ":" not in parts[3]:
                    continue
                dev = parts[1]
                addr = parts[3].split("/")[0]
                label = dev
                if is_usb_interface_label(label, dev):
                    add(peer_octet_one(addr))
    return cands


def probe_ssh_banner(ip: str, port: int = 22, timeout_s: float = 1.2, connector: Any = None) -> dict[str, Any]:
    """Read-only TCP connect + read SSH banner, then close. Never sends username/password or commands."""
    conn_fn = connector or socket.create_connection
    try:
        with conn_fn((ip, int(port)), timeout=timeout_s) as s:
            s.settimeout(timeout_s)
            banner = s.recv(128)
        txt = banner.decode("utf-8", errors="replace").strip().splitlines()[0] if banner else ""
        ok = txt.startswith("SSH-")
        return {"ssh_ok": ok, "ssh_banner": txt[:80] if ok else ""}
    except Exception:
        return {"ssh_ok": False, "ssh_banner": ""}


def probe_board_web(ip: str, port: int = 8790, timeout_s: float = 1.2) -> dict[str, Any]:
    """GET unauthenticated /api/health and confirm service == tv_ratings (never guesses from port open)."""
    url = f"http://{ip}:{int(port)}/api/health"
    try:
        req = urllib.request.Request(url, method="GET", headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            if int(r.status) != 200:
                return {"web_ok": False, "web_auth_required": None}
            obj = json.loads(r.read(4096).decode("utf-8", errors="replace"))
        ok = isinstance(obj, dict) and obj.get("service") == "tv_ratings"
        return {"web_ok": bool(ok), "web_auth_required": bool(obj.get("auth_required")) if ok else None}
    except Exception:
        return {"web_ok": False, "web_auth_required": None}


def probe_candidate(ip: str, ssh_port: int = 22, web_port: int = 8790, timeout_s: float = 1.2, do_web: bool = True) -> dict[str, Any]:
    s = probe_ssh_banner(ip, ssh_port, timeout_s)
    w = probe_board_web(ip, web_port, timeout_s) if do_web else {"web_ok": False, "web_auth_required": None}
    return {"ip": ip, **s, **w, "found": bool(s.get("ssh_ok") or w.get("web_ok"))}


def run_discovery(
    extra_ips: list[str] | None = None,
    ssh_port: int = 22,
    web_port: int = 8790,
    timeout_s: float = 1.2,
    local_forward_port: int = 18790,
    run: RunCmd = default_run_cmd,
    system_name: str | None = None,
    probe_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    cands = discover_candidate_ips(run=run, system_name=system_name, extra_ips=extra_ips)
    pf = probe_fn or (lambda ip, **kw: probe_candidate(ip, ssh_port=ssh_port, web_port=web_port, timeout_s=timeout_s, **kw))
    results: list[dict[str, Any]] = []
    if cands:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(cands)))) as ex:
            futs = {ex.submit(pf, ip): ip for ip in cands}
            for f in futs:
                try:
                    results.append(f.result(timeout=timeout_s * 3 + 2.0))
                except Exception:
                    results.append({"ip": futs[f], "found": False, "ssh_ok": False, "web_ok": False})

    # Prefer web-verified target, else SSH-verified target
    order = {ip: i for i, ip in enumerate(cands)}
    results.sort(key=lambda r: (0 if r.get("web_ok") else (1 if r.get("ssh_ok") else 2), order.get(r.get("ip"), 99)))
    best = next((r for r in results if r.get("found")), None)
    next_steps: list[str] = []
    if best:
        ip = best["ip"]
        if best.get("web_ok"):
            next_steps.append(f"板端 Web 在 USB 链路上直接可达：浏览器打开 http://{ip}:{web_port}/（如需令牌请输入板端访问令牌）")
        if best.get("ssh_ok"):
            next_steps.append(
                f"SSH 隧道访问板端本机 Web（板端默认只绑 127.0.0.1 时推荐）：执行 ssh -N -L {local_forward_port}:127.0.0.1:{web_port} root@{ip} ，然后浏览器打开 http://127.0.0.1:{local_forward_port}/"
            )
    else:
        next_steps = [
            "换一根确认能传数据的 Type-C 数据线（纯充电线没有数据通路），确认板子已开机进入桌面。",
            "在板子「设置 → USB设置」里确认开启了 NCM（Mac 优先用 NCM；RNDIS 在 macOS 上常缺驱动）。",
            "打开 macOS「系统设置 → 网络」，找到 USB 网卡看本机 IP（官方规则：本机若是 x.x.x.100，板子就是同段 x.x.x.1）。",
            "手工指定板子 IP 再试：python3 scripts/ncm_discover.py --ip <板子IP>",
        ]

    return {
        "ok": best is not None,
        "candidates": cands,
        "results": results,
        "best": best,
        "next_steps": next_steps,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Discover board over USB NCM/RNDIS link (read-only, no LAN scan)")
    p.add_argument("--ip", action="append", default=[], help="Explicit board IP to probe (repeatable)")
    p.add_argument("--ssh-port", type=int, default=22)
    p.add_argument("--web-port", type=int, default=8790, help="Board web port (default 8790)")
    p.add_argument("--local-port", type=int, default=18790, help="Suggested local tunnel port (default 18790)")
    p.add_argument("--timeout", type=float, default=1.2, help="Per-probe timeout seconds (default 1.2)")
    p.add_argument("--json", action="store_true", help="Print JSON report only")
    args = p.parse_args(argv)

    report = run_discovery(
        extra_ips=args.ip,
        ssh_port=args.ssh_port,
        web_port=args.web_port,
        timeout_s=args.timeout,
        local_forward_port=args.local_port,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"USB 网卡候选板子 IP：{', '.join(report['candidates']) if report['candidates'] else '（未识别到 USB 网卡，可用 --ip 指定）'}")
        for r in report["results"]:
            flags = []
            if r.get("ssh_ok"):
                flags.append("SSH 可连")
            if r.get("web_ok"):
                flags.append("Web 可连")
            print(f"  - {r['ip']}: {(' / '.join(flags)) if flags else '未响应'}")
        print("\n下一步：")
        for s in report["next_steps"]:
            print(f"  {s}")
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
