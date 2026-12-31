#!/usr/bin/env python3
"""Mac browser host (上位机) for the PineaCAM TV-ratings app.

Usage (in Mac terminal, project root):
    python3 scripts/host_control.py serve --port 8890

Then open in browser:
    http://127.0.0.1:8890

Features:
- Always-open browser dashboard bound ONLY to 127.0.0.1 (local machine only).
- Starts board app via official maixpy-skill cli.py run (using our ~/.ssh key auth, no sshpass needed).
- Stops board app gracefully via POST /api/control {"action":"quit"} so DB and camera close cleanly,
  and ALWAYS runs `cli.py mode exit` to bring the board back to its home screen.
- Proxies live /api/state, /api/dashboard, /api/preview.jpg and /api/control to the board app.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import ipaddress
import secrets
from concurrent.futures import ThreadPoolExecutor
from collections import deque
import socket
import json
import os
from pathlib import Path
import re
import select
import signal
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
DEVKIT = Path(os.environ.get("PINEACAM_DEVKIT_ROOT", str(ROOT / "vendor" / "pineacam-devkit")))
CLI = ["python3", "-B", "skills/maixpy/scripts/maixpy_skill/cli.py"]
BUNDLE_MAIN = ROOT / "dist" / "board_app" / "main.py"
BOARD_GET_ALLOWLIST = ("/api/state", "/api/dashboard", "/api/preview.jpg", "/api/frame.jpg", "/api/replay")
DEDICATED_SSH_KEY = Path.home() / ".ssh" / "pineacam_ed25519"

CONFIG_PATH = Path(__file__).resolve().parents[1] / "private-notes" / "host_config.json"

try:
    from scripts.panel_registry import PanelRegistry
except ImportError:  # running directly as `python scripts/host_control.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from panel_registry import PanelRegistry


def probe_device_app(ip: str, timeout_s: float = 2.5, token: str | None = None) -> tuple[bool, str]:
    """Read-only probe of a registered device's :8790 App endpoints (no board side effects)."""
    # Open health endpoint first: works even when API auth is enabled.
    health_url = f"http://{ip}:8790/api/health"
    try:
        req = urllib.request.Request(health_url, headers={"Connection": "close"}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            hobj = json.loads(r.read(65536).decode("utf-8", errors="ignore"))
        if not (isinstance(hobj, dict) and (hobj.get("service") == "tv_ratings" or hobj.get("ok") is True)):
            return False, "该 IP 的 8790 端口不是收视洞察 App"
        auth_required = bool(hobj.get("auth_required"))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, "App 未运行或未响应（板子处于首页未启动，或该 IP 暂时不可达）"
    except Exception:
        return False, "App 未运行或未响应（板子处于首页未启动，或该 IP 暂时不可达）"

    headers = {"Connection": "close"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        req = urllib.request.Request(f"http://{ip}:8790/api/state", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            data = json.loads(r.read(65536).decode("utf-8", errors="ignore"))
        sid = str(data.get("session_id") or "-")
        iv = data.get("sample_interval_s")
        return True, f"App 在线 · session {sid} · 采样间隔 {iv}s"
    except urllib.error.HTTPError as e:
        if e.code == 401 and auth_required:
            return True, "App 在线（已启用访问令牌，需配置令牌查看状态）"
    except Exception:
        pass
    return True, "App 在线（需要访问令牌查看状态）" if auth_required else "App 在线"


def is_valid_target_ip(text: str) -> bool:
    """Strict unicast IP literal validation via stdlib ipaddress (rejects flags, ports, shell chars)."""
    if not isinstance(text, str):
        return False
    s = text.strip()
    if not s or len(s) > 45:
        return False
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return False
    return not (addr.is_multicast or addr.is_unspecified)


def normalize_ip(text: str) -> str:
    s = str(text or "").strip()
    if not is_valid_target_ip(s):
        raise ValueError("IP 格式不正确（请输入合法的 IPv4/IPv6 地址，不要带端口或多余字符）")
    return str(ipaddress.ip_address(s))


def parse_arp_ips(arp_text: str) -> list[str]:
    """Parse IPv4 addresses from `arp -a` output, skipping broadcast/incomplete entries."""
    ips = []
    for m in re.finditer(r"\(([0-9]{1,3}(?:\.[0-9]{1,3}){3})\)|\b([0-9]{1,3}(?:\.[0-9]{1,3}){3})\b", arp_text or ""):
        cand = m.group(1) or m.group(2)
        if cand and is_valid_target_ip(cand):
            addr = ipaddress.ip_address(cand)
            if addr.is_private or addr.is_loopback or str(addr).startswith(("192.168.", "10.", "172.16.", "169.254.")):
                if cand.endswith(".255") or cand == "0.0.0.0" or cand.startswith("224."):
                    continue
                if cand not in ips:
                    ips.append(cand)
    return ips


def local_ipv4_subnets() -> list[str]:
    """Return /24 candidate networks from active local IPv4 interfaces (for quick discovery sweep)."""
    nets = []
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        out = ""
    for m in re.finditer(r"inet\s+([0-9]{1,3}(?:\.[0-9]{1,3}){3})\s+netmask\s+(?:0x)?([0-9a-fA-F]+)", out):
        ip_s, mask_s = m.group(1), m.group(2)
        try:
            ip_obj = ipaddress.ip_address(ip_s)
            if ip_obj.is_loopback:
                continue
            ip_int = int(ip_obj)
            mask_clean = mask_s[2:] if mask_s.lower().startswith("0x") else mask_s
            mask_int = int(mask_clean, 16) if re.fullmatch(r"[0-9a-fA-F]+", mask_clean) and ("a" in mask_clean.lower() or len(mask_clean) == 8) else int(mask_clean, 10)
            prefix = bin(mask_int).count("1") if mask_int <= 0xFFFFFFFF else 24
            if prefix < 24 or mask_int == 0:
                continue
            net_base = ip_int & mask_int
            cidr = f"{ipaddress.ip_address(net_base)}/{prefix}"
            if cidr not in nets:
                nets.append(cidr)
        except Exception:
            continue
    return nets


def probe_host_port(ip: str, port: int, timeout_s: float = 0.45) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout_s):
            return True
    except Exception:
        return False


def parse_dns_sd_browse(text: str, service_type: str = "_ssh._tcp.") -> list[str]:
    """Parse `dns-sd -B` output lines, returning unique service instance names."""
    names = []
    for ln in (text or "").splitlines():
        # Example: '16:29:31.680  Add        3  17 local.               _ssh._tcp.           maixcam2-943c SSH'
        m = re.search(r"\bAdd\s+\d+\s+\d+\s+\S+\s+" + re.escape(service_type) + r"\s+(.+?)\s*$", ln)
        if m:
            nm = m.group(1).strip()
            if nm and nm not in names:
                names.append(nm)
    return names


def parse_dns_sd_lookup(text: str) -> tuple[str, int] | None:
    """Parse `dns-sd -L` output line -> (hostname_without_trailing_dot, port)."""
    m = re.search(r"can be reached at\s+(\S+?):(\d+)", text or "")
    if not m:
        return None
    host = m.group(1).rstrip(".")
    port = int(m.group(2))
    return host, port


def collect_cmd_until(argv: list[str], done_pattern: str | None, timeout_s: float) -> str:
    """Run argv WITHOUT shell, collect stdout until done_pattern matched or timeout_s, then clean up proc.

    Always uses list argv (shell=False) so untrusted network mDNS names cannot inject shell commands.
    """
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    except Exception:
        return ""
    chunks: list[bytes] = []
    buf = b""
    deadline = time.monotonic() + timeout_s
    try:
        while time.monotonic() < deadline:
            rem = max(0.0, deadline - time.monotonic())
            r, _, _ = select.select([proc.stdout], [], [], min(0.2, rem))
            if r:
                data = os.read(proc.stdout.fileno(), 8192)
                if not data:
                    break
                chunks.append(data)
                buf += data
                if done_pattern and re.search(done_pattern, buf.decode("utf-8", errors="ignore")):
                    break
                if len(buf) > 2 * 1024 * 1024:
                    break
            elif proc.poll() is not None:
                break
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        try:
            proc.stdout.close()
        except Exception:
            pass
    return b"".join(chunks).decode("utf-8", errors="replace")


def is_our_app_http(ip: str, timeout: float = 0.55) -> bool:
    """Verify http://ip:8790 is OUR tv_ratings app (health endpoint first, legacy state fallback)."""
    if not is_valid_target_ip(ip):
        return False
    try:
        req = urllib.request.Request(f"http://{ip}:8790/api/health", headers={"Connection": "close"}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status == 200:
                hobj = json.loads(r.read(65536).decode("utf-8", errors="ignore"))
                if isinstance(hobj, dict) and (hobj.get("service") == "tv_ratings" or hobj.get("app") == "tv_ratings"):
                    return True
    except Exception:
        pass
    # Legacy fallback for older app builds without /api/health (only works when no auth is enabled).
    try:
        req = urllib.request.Request(f"http://{ip}:8790/api/state", headers={"Connection": "close"}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return False
            obj = json.loads(r.read(1024 * 1024).decode("utf-8", errors="ignore"))
        return isinstance(obj, dict) and ("vlm" in obj and "system" in obj and "running" in obj)
    except Exception:
        return False



def is_loopback_host(host: str) -> bool:
    """True only for explicit loopback hosts (localhost / 127.0.0.0-8 / ::1)."""
    h = str(host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _extract_request_token(headers, raw_path: str) -> str:
    auth = (headers.get("Authorization") or "") if headers else ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    tok = (headers.get("X-Auth-Token") or "").strip() if headers else ""
    if tok:
        return tok
    try:
        q = raw_path.split("?", 1)[1] if "?" in raw_path else ""
        for part in q.split("&"):
            if part.startswith("token="):
                from urllib.parse import unquote
                return unquote(part[6:]).strip()
    except Exception:
        pass
    return ""

_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9_\-\.]{8,}|apiKey['\"]?\s*[:=]\s*['\"][^'\"]+)", re.IGNORECASE)


def redact_log(line: str) -> str:
    return _SECRET_RE.sub("<redacted>", str(line))[:240]


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    env["SSH_ASKPASS_REQUIRE"] = "never"
    return env


class BoardRunnerManager:
    """Owns the local `cli.py run` child process and guarantees board `mode exit` cleanup."""

    def __init__(self, popen_fn: Callable | None = None, run_fn: Callable | None = None, board_ip: str | None = None, config_path: Path | None = None, registry_path: Path | None = None, devkit_dir: Path | None = None, board_token: str | None = None):
        self.popen_fn = popen_fn or subprocess.Popen
        self.run_fn = run_fn or subprocess.run
        self.config_path = Path(config_path) if config_path is not None else CONFIG_PATH
        self.devkit_dir = Path(devkit_dir) if devkit_dir is not None else DEVKIT
        self._sync_devkit_fs = (devkit_dir is None) and (run_fn is None)
        saved = self._load_config()
        self.board_token = str(board_token or saved.get("board_token") or os.environ.get("PINEAMETER_BOARD_TOKEN") or "").strip()
        default_ip = board_ip or saved.get("last_ip") or "192.0.2.10"
        self.board_ip = normalize_ip(default_ip) if is_valid_target_ip(default_ip) else "192.0.2.10"
        recent = saved.get("recent_ips") if isinstance(saved.get("recent_ips"), list) else []
        self.recent_ips: list[str] = []
        for x in [self.board_ip] + recent:
            if isinstance(x, str) and is_valid_target_ip(x):
                nx = normalize_ip(x)
                if nx not in self.recent_ips:
                    self.recent_ips.append(nx)
        self.usb_ips: list[str] = []
        for x in saved.get("usb_ips", []) if isinstance(saved.get("usb_ips"), list) else []:
            if isinstance(x, str) and is_valid_target_ip(x) and x not in self.usb_ips:
                self.usb_ips.append(normalize_ip(x))
        # Include verified USB fixed IPs of this MaixCAM2 board family as built-in fallback candidates
        for x in ("10.228.124.1", "10.228.125.1"):
            if x not in self.usb_ips:
                self.usb_ips.append(x)
        self.known_mdns: list[str] = []
        for x in saved.get("known_mdns", []) if isinstance(saved.get("known_mdns"), list) else []:
            if isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9._-]+\.local", x) and x not in self.known_mdns:
                self.known_mdns.append(x)
        self.lock = threading.RLock()
        self._recover_lock = threading.Lock()
        self.proc = None
        self.started_at = None
        self.run_seconds = None
        self.log_lines = deque(maxlen=80)
        self.last_exit_code: int | None = None
        self.last_message = ""
        self._watch_gen = 0
        self._override_active = False
        self.registry = PanelRegistry(path=registry_path, seed_ip=self.board_ip)
        self._sync_devkit_host_ip(self.board_ip)

    def _load_config(self) -> dict:
        try:
            if self.config_path.is_file():
                obj = json.loads(self.config_path.read_text(encoding="utf-8"))
                return obj if isinstance(obj, dict) else {}
        except Exception:
            pass
        return {}

    def _sync_devkit_host_ip(self, ip: str) -> None:
        """Keep vendor cli.py (.maixpy/config.json) target IP aligned with current selected board IP."""
        if not self._sync_devkit_fs:
            return
        try:
            cfg = self.devkit_dir / ".maixpy" / "config.json"
            if not cfg.is_file():
                return
            obj = json.loads(cfg.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                return
            devs = obj.setdefault("devices", {})
            cur = obj.get("current_device") or "default"
            dev = devs.setdefault(cur, {"device_class": "maixcam2", "user": "root"})
            if isinstance(dev, dict):
                dev["host"] = ip
            tmp = cfg.with_suffix(".tmp")
            tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, cfg)
        except Exception:
            pass

    def _save_config(self) -> None:
        self._sync_devkit_host_ip(self.board_ip)
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "last_ip": self.board_ip,
                "recent_ips": self.recent_ips[:12],
                "usb_ips": self.usb_ips[:8],
                "known_mdns": self.known_mdns[:8],
                "board_token": self.board_token,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.config_path)
        except Exception:
            pass

    def known_ips(self) -> list[str]:
        out = [self.board_ip]
        for ip in self.recent_ips:
            if ip not in out:
                out.append(ip)
        return out

    def connect_ip(self, ip_text: str, auto_start: bool = False) -> dict:
        ip = normalize_ip(ip_text)
        with self.lock:
            prev_ip = self.board_ip
            # If switching to a different IP while local debug runner active, stop old runner cleanly first
            if ip != prev_ip and self.proc is not None and self.proc.poll() is None:
                pass
        if ip != prev_ip and self.proc is not None and self.proc.poll() is None:
            self.stop()  # clean stop old runner + idempotent home restore on OLD ip
        with self.lock:
            self.board_ip = ip
            self.recent_ips = [ip] + [x for x in self.recent_ips if x != ip]
            self.recent_ips = self.recent_ips[:12]
            self.last_exit_code = None
            self.last_message = ""
        self._save_config()

        # Probe SSH & board HTTP on new target
        ssh_online = False
        try:
            ssh_online = self._board_ssh("echo ok", timeout=6).returncode == 0
        except Exception:
            ssh_online = False
        if ssh_online:
            self._learn_board_addresses()
        app_up = self.board_app_up()

        started = None
        if auto_start and not app_up and ssh_online:
            started = self.start(run_seconds=None, disable_cloud=False)
        return {
            "ok": True if (ssh_online or app_up) else False,
            "ip": ip,
            "previous_ip": prev_ip,
            "ssh_online": ssh_online,
            "board_app_up": self.board_app_up() if started else app_up,
            "started": started,
            "error": None if (ssh_online or app_up) else f"新地址 {ip} 的 SSH 与 App HTTP 均不可达，请确认 IP 正确且设备开机联网",
        }

    def _learn_board_addresses(self) -> None:
        """Read usb0/usb1 IPv4 addresses (and hostname .local) from board and cache them locally (never logs secrets)."""
        try:
            p = self._board_ssh("hostname; ip -4 -o addr show | awk '{print $2, $4}'", timeout=8)
            if p.returncode != 0:
                return
            changed = False
            for ln in p.stdout.splitlines():
                parts = ln.strip().split()
                if len(parts) < 2:
                    continue
                dev, cidr = parts[0], parts[1]
                ip = cidr.split("/", 1)[0]
                if dev.startswith("usb") and is_valid_target_ip(ip):
                    nip = normalize_ip(ip)
                    if nip not in self.usb_ips:
                        self.usb_ips.append(nip)
                        changed = True
            hn = p.stdout.splitlines()[0].strip().split()[-1] if p.stdout.strip() else ""
            if re.fullmatch(r"[A-Za-z0-9_-]+", hn or ""):
                mdns = (hn + ".local").lower()
                if mdns not in self.known_mdns:
                    self.known_mdns.append(mdns)
                    changed = True
            if changed:
                self._save_config()
        except Exception:
            pass

    def discover_mdns(self, timeout_s: float = 1.2) -> list[dict]:
        """Discover MaixCAM/Pinea boards via Bonjour _ssh._tcp (works even if our app is not running)."""
        out_text = collect_cmd_until(["dns-sd", "-B", "_ssh._tcp", "local"], None, timeout_s)
        instances = parse_dns_sd_browse(out_text, "_ssh._tcp.")
        board_names = [nm for nm in instances if ("maixcam" in nm.lower() or "pinea" in nm.lower())]
        results = []
        for nm in board_names[:6]:
            lk_text = collect_cmd_until(["dns-sd", "-L", nm, "_ssh._tcp", "local"], r"can be reached at\s+\S+", 1.2)
            lk = parse_dns_sd_lookup(lk_text)
            if lk:
                host, _port = lk
            else:
                base = nm.split()[0]
                host = base if base.lower().endswith(".local") else f"{base}.local"
            # Resolve IPv4 from mDNS hostname via system resolver (fast & cached by macOS)
            ip = None
            try:
                if host.lower().endswith(".local"):
                    resolved = socket.gethostbyname(host)
                    if is_valid_target_ip(resolved):
                        ip = normalize_ip(resolved)
            except Exception:
                ip = None
            if ip and all(c["ip"] != ip for c in results):
                results.append({"ip": ip, "source": "mDNS 广播", "hostname": host, "ssh_open": True, "app_running": is_our_app_http(ip)})
        return results

    def discover_boards(self, auto_connect: bool = False, auto_start: bool = False) -> dict:
        """Smart multi-channel board discovery: known mDNS names + mDNS browse + USB direct + ARP (fallback subnet sweep).

        Only auto-connects when EXACTLY ONE confident board is found; multiple boards are returned as choices.
        """
        candidates: dict[str, dict] = {}

        # 1. Resolve remembered mDNS names directly (15ms via system resolver, catches boards even if browse drops packets)
        for mdns in self.known_mdns:
            try:
                ip = socket.gethostbyname(mdns)
                if is_valid_target_ip(ip):
                    ip = normalize_ip(ip)
                    candidates[ip] = {"ip": ip, "source": "mDNS 名称", "hostname": mdns, "ssh_open": probe_host_port(ip, 22, 0.35), "app_running": is_our_app_http(ip)}
            except Exception:
                pass

        # 2. Live mDNS browse for new boards
        try:
            for c in self.discover_mdns(timeout_s=1.1):
                ip = c["ip"]
                if ip not in candidates:
                    candidates[ip] = c
                else:
                    # Merge: prefer mDNS hostname info on existing IP
                    candidates[ip]["hostname"] = c.get("hostname") or candidates[ip].get("hostname")
                    candidates[ip]["ssh_open"] = True
                    candidates[ip]["app_running"] = candidates[ip]["app_running"] or c.get("app_running", False)
                    if "mDNS" not in candidates[ip]["source"]:
                        candidates[ip]["source"] = "mDNS 广播"
        except Exception:
            pass

        # 3. USB direct candidate IPs (learned + factory USB defaults)
        for uip in self.usb_ips:
            if is_valid_target_ip(uip) and uip not in candidates:
                ssh_o = probe_host_port(uip, 22, 0.3)
                app_o = is_our_app_http(uip) if (ssh_o or probe_host_port(uip, 8790, 0.2)) else False
                if ssh_o or app_o:
                    candidates[uip] = {"ip": uip, "source": "USB 直连", "hostname": None, "ssh_open": ssh_o, "app_running": app_o}

        # 4. ARP neighbors with SSH open (fast numeric arp table)
        try:
            arp_out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=4).stdout
        except Exception:
            arp_out = ""
        arp_ips = [ip for ip in parse_arp_ips(arp_out) if ip not in candidates]
        def probe_arp(ip: str) -> dict | None:
            if ip.endswith(".255"):
                return None
            ssh_o = probe_host_port(ip, 22, 0.3)
            app_o = False
            if not ssh_o:
                app_o = is_our_app_http(ip)  # cheap check only if 22 closed? skip extra if slow; only probe 8790 on ssh hosts or app hit
            return {"ip": ip, "source": "局域网邻居", "hostname": None, "ssh_open": ssh_o, "app_running": app_o} if (ssh_o or app_o) else None
        with ThreadPoolExecutor(max_workers=32) as ex:
            for r in ex.map(probe_arp, arp_ips[:64]):
                if r and r["ip"] not in candidates:
                    candidates[r["ip"]] = r

        # 5. Fallback subnet sweep only if nothing found via mDNS/USB/ARP-with-ssh
        confident_now = [c for c in candidates.values() if c.get("source", "").startswith("mDNS") or c.get("source") == "USB 直连" or c.get("app_running")]
        if not confident_now and not candidates:
            try:
                sw = self.scan_lan()
                for c in sw.get("candidates", []):
                    c2 = dict(c)
                    c2["source"] = "网段扫描"
                    candidates[c2["ip"]] = c2
            except Exception:
                pass

        # Re-verify app_running accurately on candidates with ssh_open (cheap HTTP check in parallel)
        cand_list = list(candidates.values())
        def verify_app(c: dict) -> dict:
            if c.get("app_running"):
                c["app_running"] = is_our_app_http(c["ip"])
            return c
        with ThreadPoolExecutor(max_workers=16) as ex:
            cand_list = list(ex.map(verify_app, cand_list))

        src_rank = {"mDNS 广播": 0, "mDNS 名称": 1, "USB 直连": 2, "网段扫描": 4}
        cand_list.sort(key=lambda c: (
            0 if c.get("app_running") else 1,
            src_rank.get(c.get("source", ""), 3),
            0 if c["ip"] == self.board_ip else 1,
        ))

        resp = {
            "ok": True,
            "target_ip": self.board_ip,
            "candidates": cand_list,
            "found_count": len(cand_list),
            "auto_connected": False,
        }

        if auto_connect:
            confident = [
                c for c in cand_list
                if c.get("app_running") or c.get("source") in ("mDNS 广播", "mDNS 名称", "USB 直连")
            ]
            if len(confident) == 1:
                chosen = confident[0]
                res = self.connect_ip(chosen["ip"], auto_start=auto_start)
                resp["auto_connected"] = bool(res.get("ok"))
                resp["connected_ip"] = chosen["ip"]
                resp["method"] = chosen.get("source")
                resp["connect_result"] = res
                if chosen.get("hostname") and chosen["hostname"] not in self.known_mdns and chosen["hostname"].endswith(".local"):
                    self.known_mdns.append(chosen["hostname"])
                    self._save_config()
            elif len(confident) == 0:
                resp["message"] = "暂未自动找到下位机（mDNS / USB / ARP 均未发现确定的下位机），可检查板子电源与 Wi-Fi 后再点一次，或手动输入 IP。"
            else:
                resp["message"] = f"发现了 {len(confident)} 台下位机，请在下方点选目标 IP 连接（不会替你随机选错机器）。"
        return resp

    def scan_lan(self) -> dict:
        # Build candidate IP list: recent + ARP entries + bounded local /24 sweep (cap total probes <= 512)
        candidates: list[str] = []
        for x in self.known_ips():
            if is_valid_target_ip(x) and x not in candidates:
                candidates.append(x)
        try:
            # `arp -an` numeric mode: avoids per-host DNS reverse lookup delays
            arp_out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=4).stdout
        except Exception:
            arp_out = ""
        for ip in parse_arp_ips(arp_out):
            if ip not in candidates and not ip.startswith("169.254."):
                candidates.append(ip)

        for net_str in local_ipv4_subnets():
            try:
                net = ipaddress.ip_network(net_str, strict=False)
                for host_ip in net.hosts():
                    s = str(host_ip)
                    if s not in candidates:
                        candidates.append(s)
                    if len(candidates) >= 512:
                        break
            except Exception:
                continue
            if len(candidates) >= 512:
                break

        def check_one(ip: str) -> dict:
            # Probe App HTTP port 8790 and SSH port 22 concurrently per host
            with ThreadPoolExecutor(max_workers=2) as ex:
                f8790 = ex.submit(probe_host_port, ip, 8790, 0.45)
                f22 = ex.submit(probe_host_port, ip, 22, 0.4)
                p8790 = f8790.result()
                p22 = f22.result()
            return {"ip": ip, "ssh_open": bool(p22), "app_running": bool(p8790)}

        found: list[dict] = []
        with ThreadPoolExecutor(max_workers=64) as pool:
            for r in pool.map(check_one, candidates):
                if r["app_running"] or r["ssh_open"]:
                    found.append(r)
        # Sort: app_running first, then known IP first, then numeric order
        def sort_key(r):
            ip = ipaddress.ip_address(r["ip"])
            return (0 if r["app_running"] else 1, 0 if r["ip"] == self.board_ip else 1, int(ip))
        found.sort(key=sort_key)
        return {"ok": True, "target_ip": self.board_ip, "scanned_count": len(candidates), "candidates": found}

    def _board_ssh(self, remote_cmd: str, timeout: float = 15.0):
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5"]
        if DEDICATED_SSH_KEY.is_file():
            argv += ["-i", str(DEDICATED_SSH_KEY), "-o", "IdentitiesOnly=yes"]
        argv += [f"root@{self.board_ip}", remote_cmd]
        return self.run_fn(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=clean_env())

    def _cli(self, args: list[str], timeout: float = 60.0):
        return self.run_fn(
            CLI + args, cwd=str(DEVKIT), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, env=clean_env(),
        )

    def _http_json(self, method: str, path: str, body: dict | None = None, timeout: float = 3.0) -> tuple[int, bytes]:
        url = f"http://{self.board_ip}:8790{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if self.board_token:
            headers["Authorization"] = "Bearer " + self.board_token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return int(getattr(r, "status", 200)), r.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            return int(e.code), e.read(65536)
        except Exception:
            return 0, b""

    def board_app_up(self) -> bool:
        code, raw = self._http_json("GET", "/api/health", timeout=1.5)
        if code == 200:
            try:
                obj = json.loads(raw.decode("utf-8", errors="ignore"))
                if isinstance(obj, dict) and (obj.get("service") == "tv_ratings" or obj.get("ok") is True):
                    return True
            except Exception:
                pass
        code, _ = self._http_json("GET", "/api/state", timeout=1.5)
        return code == 200

    def _write_override(self, ov: dict | None) -> None:
        if ov is None:
            self._board_ssh(
                "rm -f /run/tv_ratings/dev_override.json 2>/dev/null; echo OK", timeout=10
            )
            self._override_active = False
        else:
            b64 = base64.b64encode(json.dumps(ov).encode("utf-8")).decode("ascii")
            cmd = (
                "mkdir -p /run/tv_ratings && chmod 700 /run/tv_ratings && "
                f"echo '{b64}' | base64 -d > /run/tv_ratings/dev_override.json && "
                "chmod 600 /run/tv_ratings/dev_override.json && echo OK"
            )
            self._board_ssh(cmd, timeout=10)
            self._override_active = True

    def _official_home_restore_script(self) -> str:
        """Build idempotent single-daemon restore command using official launcher.py commands."""
        sys.path.insert(0, str(DEVKIT / "skills" / "maixpy" / "scripts"))
        try:
            from maixpy_skill import launcher as ol
        except ImportError as exc:
            raise RuntimeError(f"official launcher helper unavailable: {exc}") from None
        # Order: kill all daemons first (no watchdog popping code -1) -> stop leftover launcher UI
        # -> stop any leftover maixapp apps -> sleep -> start exactly ONE launcher_daemon.
        return (
            ol.kill_launcher_daemon_command() + "; "
            "sleep 0.6; "
            + ol.stop_launcher_app_command() + "; "
            + ol.ensure_maixapp_apps_stopped_command() + "; "
            "sleep 0.3; "
            + ol.start_launcher_daemon_command()
        )

    def _recover_home(self, reason: str = "") -> None:
        """Idempotently leave board with exactly ONE launcher_daemon and desktop homepage.

        IMPORTANT: execute via a script file on board (`sh /tmp/...sh`), NEVER inline `pkill` +
        `nohup launcher_daemon` inside one shell command line — pkill -f would match and kill the
        remote shell itself because its own cmdline contains the plain daemon path later in string.
        """
        with self._recover_lock:
            try:
                script = self._official_home_restore_script()
                b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
                path = "/tmp/pineacam_restore_launcher.sh"
                sh_cmd = (
                    f"echo '{b64}' | base64 -d > {path} && chmod 700 {path} && "
                    f"sh {path}; rc=$?; rm -f {path}; exit $rc"
                )
                self._board_ssh(sh_cmd, timeout=45)
            except Exception as exc:
                self.last_message = f"恢复首页异常: {type(exc).__name__}"
            try:
                self._write_override(None)
            except Exception:
                pass

    def _reader_loop(self, proc, gen: int) -> None:
        try:
            for line in proc.stdout:
                txt = redact_log(line.rstrip())
                if not txt:
                    continue
                self.log_lines.append(f"{time.strftime('%H:%M:%S')} {txt}")
        except Exception:
            pass

    def _watch_loop(self, proc, gen: int) -> None:
        rc = proc.wait()
        with self.lock:
            if gen != self._watch_gen:
                return
            self.last_exit_code = int(rc) if rc is not None else None
            self.last_message = f"App 进程已退出（返回码 {self.last_exit_code}），已执行 mode exit 恢复首页"
        self._recover_home(reason="watcher")

    def start(self, run_seconds: float | None = None, disable_cloud: bool = False) -> dict:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return {"ok": True, "already_running": True, "pid": self.proc.pid, "message": "App 已在运行中"}
            if self.board_app_up():
                return {"ok": True, "already_running": True, "external": True, "message": "检测到板端已有 App 在运行，已直接连接"}

        ssh_p = self._board_ssh("echo SSH_OK", timeout=10)
        if ssh_p.returncode != 0:
            return {"ok": False, "error": "板子 SSH 不可达：请确认板子已开机、与 Mac 在同一 Wi-Fi"}
        if self._board_ssh("test -e /maixapp/modelbest/run/busy && echo BUSY || echo FREE").stdout.find("BUSY") != -1:
            # Note: leftover own dead busy is not removed blindly; tell user to recover desktop first.
            return {"ok": False, "error": "板子存在 run/busy 占用标记。若刚异常退出过，可先点「仅恢复板子桌面」，仍提示占用请检查是否有应用开着。"}
        if not BUNDLE_MAIN.is_file():
            return {"ok": False, "error": f"找不到打包产物 {BUNDLE_MAIN}，请先运行 scripts/build_bundle.py"}

        board_token = secrets.token_urlsafe(32)
        self.board_token = board_token
        ov: dict[str, Any] = {
            "disable_cloud": bool(disable_cloud),
            "web_port": 8790,
            "web_host": "0.0.0.0",
            "web_token": board_token,
        }
        timeout_s = 1800
        if run_seconds is not None:
            rs = max(1.0, min(1800.0, float(run_seconds)))
            ov["run_seconds"] = rs
            ov["db_path"] = "/tmp/tv_ratings_host_test/ratings.db"
            timeout_s = int(rs + 60)

        try:
            self._write_override(ov)
            self._save_config()
        except Exception as exc:
            return {"ok": False, "error": f"写入测试配置失败: {type(exc).__name__}"}

        with self.lock:
            self._watch_gen += 1
            gen = self._watch_gen
            try:
                proc = self.popen_fn(
                    CLI + ["run", str(BUNDLE_MAIN), "--timeout", str(timeout_s)],
                    cwd=str(DEVKIT), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                    env=clean_env(),
                )
            except Exception as exc:
                self._write_override(None)
                return {"ok": False, "error": f"启动本地 cli.py 失败: {type(exc).__name__}"}
            self.proc = proc
            self.started_at = time.time()
            self.run_seconds = run_seconds
            self.last_message = "正在运行"
            self.log_lines.clear()
            self.log_lines.append(f"{time.strftime('%H:%M:%S')} 启动 tv_ratings（持续测量）" if run_seconds is None else f"{time.strftime('%H:%M:%S')} 启动 tv_ratings（定时 {run_seconds}s）")

            threading.Thread(target=self._reader_loop, args=(proc, gen), daemon=True).start()
            threading.Thread(target=self._watch_loop, args=(proc, gen), daemon=True).start()

        return {"ok": True, "pid": proc.pid, "run_seconds": run_seconds}

    def stop(self) -> dict:
        with self.lock:
            proc = self.proc
        # 1. Ask running board app to save & quit gracefully
        self._http_json("POST", "/api/control", {"action": "quit"}, timeout=2.5)
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        # 2. Always ensure devkit mode exit and override cleanup
        with self.lock:
            self._watch_gen += 1
        self._recover_home(reason="manual_stop")
        return {"ok": True, "stopped": True}

    def recover_home(self) -> dict:
        self._recover_home(reason="manual_exit")
        return {"ok": True}

    def status(self) -> dict:
        with self.lock:
            proc = self.proc
            running = proc is not None and proc.poll() is None
            pid = proc.pid if (proc is not None and running) else None
        ssh_ok = False
        try:
            ssh_ok = self._board_ssh("echo ok", timeout=6).returncode == 0
        except Exception:
            ssh_ok = False
        return {
            "board_ip": self.board_ip,
            "known_ips": self.known_ips(),
            "ssh_online": ssh_ok,
            "board_app_up": self.board_app_up(),
            "runner_running": running,
            "runner_pid": pid,
            "run_seconds": self.run_seconds,
            "last_exit_code": self.last_exit_code,
            "last_message": self.last_message,
            "log_tail": list(self.log_lines)[-25:],
        }


class HostHandler(BaseHTTPRequestHandler):
    manager: BoardRunnerManager = None  # injected by serve()
    auth_token: str = ""  # optional token for host API (required when binding non-loopback)

    def log_message(self, *args):
        return

    def _auth_ok(self) -> bool:
        if not self.auth_token:
            return True  # non-loopback bind without token is refused by serve()
        tok = _extract_request_token(self.headers, self.path)
        return bool(tok) and hmac.compare_digest(tok, self.auth_token)

    def _deny(self) -> None:
        self._json({"error": "unauthorized", "auth_required": True}, code=401)
        # Extend _json response headers is unnecessary for host UI; 401 JSON is enough.

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj: Any, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _proxy_board(self, method: str, upstream_path: str, body_obj: dict | None = None) -> None:
        m = self.manager
        code, raw = m._http_json(method, upstream_path, body=body_obj, timeout=8.0)
        if code == 0:
            self._json({"ok": False, "error": "板端 App 当前未连接（请先点启动 App）"}, code=503)
            return
        ctype = "image/jpeg" if upstream_path.split("?", 1)[0].endswith(".jpg") else "application/json; charset=utf-8"
        self._send(code, raw, ctype)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            html = (ROOT / "board" / "src" / "web_assets" / "index.html").read_bytes()
            self._send(200, html, "text/html; charset=utf-8")
        elif path in ("/ble-maintenance", "/ble-maintenance.html"):
            html = (ROOT / "scripts" / "ble_maintenance.html").read_bytes()
            self._send(200, html, "text/html; charset=utf-8")
        elif path.startswith("/api/") and not self._auth_ok():
            self._deny()
        elif path == "/api/host/status":
            self._json(self.manager.status())
        elif path == "/api/registry":
            self._json(self.manager.registry.snapshot(current_ip=self.manager.board_ip))
        elif path in BOARD_GET_ALLOWLIST:
            self._proxy_board("GET", self.path)
        else:
            self._json({"error": "not found"}, code=404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/") and not self._auth_ok():
            self._deny()
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        body: dict[str, Any] = {}
        if length > 0 and length <= 32768:
            try:
                parsed = json.loads(self.rfile.read(length).decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                self._json({"ok": False, "error": "bad json"}, code=400)
                return

        if path == "/api/host/start":
            rs = body.get("run_seconds")
            self._json(self.manager.start(run_seconds=rs, disable_cloud=bool(body.get("disable_cloud", False))))
        elif path == "/api/host/connect":
            ip_val = str(body.get("ip") or "")
            try:
                auto_s = bool(body.get("auto_start", False))
                self._json(self.manager.connect_ip(ip_val, auto_start=auto_s))
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, code=400)
        elif path == "/api/host/auto-find":
            self._json(self.manager.discover_boards(auto_connect=bool(body.get("auto_connect", True)), auto_start=bool(body.get("auto_start", False))))
        elif path == "/api/host/scan":
            self._json(self.manager.scan_lan())
        elif path == "/api/host/stop":
            self._json(self.manager.stop())
        elif path == "/api/host/mode-exit":
            self._json(self.manager.recover_home())
        elif path == "/api/control":
            self._proxy_board("POST", "/api/control", body)
        elif path.startswith("/api/registry/"):
            self._handle_registry_post(path, body)
        else:
            self._json({"error": "not found"}, code=404)

    def _handle_registry_post(self, path: str, body: dict[str, Any]) -> None:
        reg = self.manager.registry
        try:
            if path == "/api/registry/household":
                hh = reg.upsert_household(body)
                self._json({"ok": True, "saved_id": hh["id"], "registry": reg.snapshot(self.manager.board_ip)})
            elif path == "/api/registry/household/delete":
                reg.delete_household(str(body.get("id") or ""))
                self._json({"ok": True, "registry": reg.snapshot(self.manager.board_ip)})
            elif path == "/api/registry/device":
                d = reg.upsert_device(body)
                self._json({"ok": True, "saved_id": d["id"], "registry": reg.snapshot(self.manager.board_ip)})
            elif path == "/api/registry/device/delete":
                reg.delete_device(str(body.get("id") or ""))
                self._json({"ok": True, "registry": reg.snapshot(self.manager.board_ip)})
            elif path == "/api/registry/select":
                sel = reg.select(household_id=body.get("household_id"), device_id=body.get("device_id"))
                sw = None
                tip = sel.get("target_ip")
                if tip and tip != self.manager.board_ip and not body.get("switch_ip_only"):
                    try:
                        sw = self.manager.connect_ip(tip, auto_start=False)
                    except Exception as exc:
                        sw = {"ok": False, "error": type(exc).__name__ + ": " + str(exc)[:120]}
                elif tip and tip == self.manager.board_ip:
                    # Even if IP unchanged, reflect target in manager cleanly
                    sw = {"ok": True, "ip": tip, "unchanged": True}
                self._json({"ok": True, "selection": sel, "target_switch": sw, "registry": reg.snapshot(self.manager.board_ip)})
            elif path == "/api/registry/probe":
                did = str(body.get("id") or "")
                ip = reg.get_device_ip(did)
                ok, msg = probe_device_app(ip, token=getattr(self.manager, 'board_token', None))
                reg.record_probe(did, ok, msg)
                self._json({"ok": True, "probe": {"ip": ip, "app_running": ok, "detail": msg}, "registry": reg.snapshot(self.manager.board_ip)})
            else:
                self._json({"error": "not found"}, code=404)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, code=400)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(host: str = "127.0.0.1", port: int = 8890, auth_token: str | None = None) -> int:
    token = (auth_token if auth_token is not None else os.environ.get("PINEAMETER_HOST_TOKEN") or "").strip()
    if not is_loopback_host(host):
        if not token:
            print("拒绝启动：上位机绑定到非本机地址时必须通过 --auth-token 或 PINEAMETER_HOST_TOKEN 配置访问令牌", file=sys.stderr, flush=True)
            return 2
        if len(token) < 16:
            print("拒绝启动：非本机绑定时访问令牌长度至少 16 个字符", file=sys.stderr, flush=True)
            return 2
    mgr = BoardRunnerManager()

    handler_cls = type("BoundHostHandler", (HostHandler,), {"manager": mgr, "auth_token": token})
    httpd = _Server((host, port), handler_cls)
    actual_port = httpd.server_address[1]
    access = "已启用访问令牌" if token else "仅限本机访问，无鉴权"
    print(f"浏览器上位机已启动: http://{host}:{actual_port}  （{access}）", flush=True)
    print(f"板子目标: {mgr.board_ip}:8790 · 按 Ctrl+C 可停止上位机（会先尝试停止板端 App）", flush=True)

    def on_sig(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)
    try:
        httpd.serve_forever(poll_interval=0.3)
    except SystemExit:
        pass
    finally:
        try:
            if mgr.proc is not None and mgr.proc.poll() is None:
                mgr.stop()
        except Exception:
            pass
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="松果收视调研浏览器上位机（Mac 本地托管）")
    p.add_argument("action", choices=["serve", "status", "start", "stop"], nargs="?", default="serve")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default loopback only; non-loopback requires --auth-token)")
    p.add_argument("--port", type=int, default=8890)
    p.add_argument("--auth-token", default=None, help="API access token (or env PINEAMETER_HOST_TOKEN); required for non-loopback bind")
    p.add_argument("--run-seconds", type=float, default=None)
    args = p.parse_args(argv)

    if args.action == "serve":
        return serve(args.host, args.port, auth_token=args.auth_token)
    mgr = BoardRunnerManager()
    if args.action == "status":
        print(json.dumps(mgr.status(), ensure_ascii=False, indent=2))
        return 0
    if args.action == "start":
        print(json.dumps(mgr.start(run_seconds=args.run_seconds), ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(mgr.stop(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
