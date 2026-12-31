"""BLE 5.4 GATT maintenance backend and daemon for field Wi-Fi provisioning and diagnostics.

Commercial field-service design goals:
- Works even when the measurement app is NOT running (or is stuck / unconfigured): runs as an
  independent lightweight daemon over Bluetooth LE, never touches camera, display, NPU or speaker.
- Maintenance person uses Web Bluetooth on a phone or laptop, no board IP or shared Wi-Fi needed.
- Wi-Fi provisioning delegates to official MaixPy `maix.network.wifi.Wifi.connect()`, which already
  handles `/boot/wifi.ssid` / `/boot/wifi.pass` / `wpa_supplicant` / `wifi.service` updates and
  automatically rolls back to the previous Wi-Fi configuration on connect/IP timeout.
- Long-running jobs (Wi-Fi scan, Wi-Fi connect) run in background worker threads so GATT WriteValue
  returns immediately (no ATT 30s timeout); results stream back over EVT notifications in <= 480-byte
  JSON chunk envelopes. Wi-Fi passwords are NEVER echoed back, logged or embedded in error messages.
"""

from __future__ import annotations

import json
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .ble_gatt import BluezGattServer
from .power_monitor import DEFAULT_SYSFS_BATTERY, read_battery_sysfs

SERVICE_UUID = "6d500001-5a3c-4f8e-9b21-7c2e8a41f001"
INFO_UUID = "6d50fff1-5a3c-4f8e-9b21-7c2e8a41f001"
CMD_UUID = "6d50fff2-5a3c-4f8e-9b21-7c2e8a41f001"
EVT_UUID = "6d50fff4-5a3c-4f8e-9b21-7c2e8a41f001"

MAX_CMD_BYTES = 450  # stay well within BLE ATT max attribute length (512B)
MAX_NOTIFY_BYTES = 480  # encoded envelope size cap per notification

ALLOWED_COMMANDS = (
    "ping",
    "get_status",
    "scan_wifi",
    "set_wifi",
    "get_diagnostics",
    "get_logs",
    "reboot_device",
)

_SECRET_RES = (
    re.compile(r"psk\s*=\s*\"[^\"]*\"", re.IGNORECASE),
    re.compile(r"(?:password|passwd)\s*[:=]\s*\S+", re.IGNORECASE),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
)


def redact_sensitive(text: str, extra_secrets: tuple[str, ...] | list[str] = ()) -> str:
    out = str(text)
    for pat in _SECRET_RES:
        if pat.pattern.startswith("psk"):
            out = pat.sub('psk="***"', out)
        elif pat.pattern.startswith("(?:password"):
            out = pat.sub("password=***", out)
        else:
            out = pat.sub("***", out)
    for s in extra_secrets:
        if s and len(s) >= 4:
            out = out.replace(str(s), "***")
    return out


def _escaped_u8_len(ch: str) -> int:
    esc = json.dumps(ch, ensure_ascii=False)[1:-1]
    return len(esc.encode("utf-8"))


def chunk_result_envelopes(
    job_id: str,
    kind: str,
    obj: dict[str, Any],
    envelope_limit: int = MAX_NOTIFY_BYTES,
) -> list[bytes]:
    """Split compact JSON `obj` into notification-safe JSON envelopes.

    Each returned byte string is a complete UTF-8 JSON object with keys
    `{id, kind, seq, total, part}` and byte length <= `envelope_limit` (default 480 < ATT 512).
    Concatenating `part` in `seq` order and JSON-parsing reproduces `obj` exactly.
    """
    full = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    overhead = len(json.dumps({"id": job_id, "kind": kind, "seq": 9999, "total": 9999, "part": ""}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    budget = max(16, int(envelope_limit) - overhead)

    parts: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for ch in full:
        cl = _escaped_u8_len(ch)
        if cur and cur_len + cl > budget:
            parts.append("".join(cur))
            cur = [ch]
            cur_len = cl
        else:
            cur.append(ch)
            cur_len += cl
    if cur or not parts:
        parts.append("".join(cur))

    out: list[bytes] = []
    total = len(parts)
    for seq, part in enumerate(parts):
        env = json.dumps(
            {"id": job_id, "kind": kind, "seq": seq, "total": total, "part": part},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(env) > envelope_limit:
            raise ValueError(f"envelope exceeds limit: {len(env)} > {envelope_limit}")
        out.append(env)
    return out


def _default_wifi_factory():
    from maix.network import wifi  # type: ignore

    return wifi.Wifi("wlan0")


def _err_to_int(rc: Any) -> int:
    if rc is None:
        return -1
    try:
        return int(rc)
    except Exception:
        try:
            return int(getattr(rc, "value"))
        except Exception:
            try:
                return int(getattr(rc, "value")())
            except Exception:
                return -1 if rc else 0


def _security_label(raw: str) -> str:
    """Map wpa_supplicant flag string (e.g. '[WPA2-PSK-CCMP][WPS][ESS]') to a short label."""
    s = (raw or "").upper()
    has_wpa3 = "WPA3" in s or "SAE" in s
    has_wpa2 = "WPA2" in s or "RSN" in s
    if has_wpa3 and has_wpa2:
        return "WPA2/WPA3"
    if has_wpa3:
        return "WPA3"
    if has_wpa2 and "WPA-PSK" in s:
        return "WPA/WPA2"
    if has_wpa2:
        return "WPA2"
    if "WPA" in s:
        return "WPA"
    if "WEP" in s:
        return "WEP"
    return "开放"


def _read_text(path: Path, max_chars: int = 4096) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:max_chars]
    except Exception:
        return ""


class MaintenanceBackend:
    """Executes whitelisted maintenance commands with injectable hardware/IO boundaries for tests."""

    def __init__(
        self,
        wifi_factory: Callable[[], Any] | None = None,
        live_state_path: str | Path = "/run/tv_ratings/live_state.json",
        busy_path: str | Path = "/maixapp/modelbest/run/busy",
        last_run_log_path: str | Path = "/maixapp/tmp/last_run.log",
        wpa_conf_path: str | Path = "/etc/wpa_supplicant.conf",
        battery_sysfs_dir: str | Path = DEFAULT_SYSFS_BATTERY,
        sleep_fn: Callable[[float], None] = time.sleep,
        command_runner: Callable[..., Any] = subprocess.run,
        tcp_connect_check: Callable[[str, int, float], bool] | None = None,
        scan_wait_s: float = 2.5,
    ):
        self._wifi_factory = wifi_factory or _default_wifi_factory
        self._wifi = None
        self._wifi_lock = threading.Lock()
        self.live_state_path = Path(live_state_path)
        self.busy_path = Path(busy_path)
        self.last_run_log_path = Path(last_run_log_path)
        self.wpa_conf_path = Path(wpa_conf_path)
        self.battery_sysfs_dir = Path(battery_sysfs_dir)
        self._sleep = sleep_fn
        self._run = command_runner
        self._scan_wait_s = float(scan_wait_s)
        self._tcp_check = tcp_connect_check or self._default_tcp_check

    def _get_wifi(self):
        with self._wifi_lock:
            if self._wifi is None:
                self._wifi = self._wifi_factory()
            return self._wifi

    @staticmethod
    def _default_tcp_check(host: str, port: int, timeout_s: float) -> bool:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(float(timeout_s))
        try:
            s.connect((host, int(port)))
            return True
        except Exception:
            return False
        finally:
            try:
                s.close()
            except Exception:
                pass

    def _local_ipv4_list(self) -> list[str]:
        out: list[str] = []
        try:
            r = self._run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, timeout=3)
            if getattr(r, "returncode", 1) == 0:
                for line in str(r.stdout).splitlines():
                    parts = line.split()
                    if len(parts) >= 4 and parts[2] == "inet":
                        if parts[1].startswith(("docker", "br-", "veth", "virbr", "usb")):
                            continue
                        ip = parts[3].split("/")[0]
                        if ip not in out:
                            out.append(ip)
        except Exception:
            pass
        return out

    def _read_live_state_summary(self) -> dict[str, Any]:
        p = self.live_state_path
        age_s = None
        try:
            age_s = round(max(0.0, time.time() - p.stat().st_mtime), 1)
        except Exception:
            pass
        data: dict[str, Any] = {}
        try:
            if p.is_file():
                raw = p.read_text(encoding="utf-8", errors="replace")
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    data = obj
        except Exception:
            data = {}
        running_flag = bool(data.get("running", False)) and (age_s is not None and age_s < 15.0)
        viewers = ((data.get("live") or {}).get("viewers") or []) if isinstance(data.get("live"), dict) else []
        present_n = sum(1 for v in viewers if isinstance(v, dict) and v.get("present"))
        return {
            "running": running_flag,
            "state_file_age_s": age_s,
            "busy_lock": self.busy_path.exists(),
            "present_viewers": present_n if viewers else None,
        }

    def compact_status_text(self) -> str:
        st = self.get_status()
        net = st.get("network", {})
        pwr = st.get("power", {})
        obj = {
            "dev": st.get("device"),
            "ssid": net.get("ssid") or "",
            "ip": net.get("ip") or "",
            "bat": pwr.get("capacity"),
            "v_mv": pwr.get("voltage_mv"),
            "app": st.get("measurement", {}).get("running"),
        }
        txt = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return txt

    def get_status(self) -> dict[str, Any]:
        hostname = socket.gethostname()
        model = _read_text(Path("/proc/device-tree/model"), 64).strip("\x00\n ")
        chip = _read_text(Path("/proc/ax_proc/chip_type"), 32).strip("\n ")
        chip = chip.replace("_CHIP", "") if chip else "AX630C"

        net: dict[str, Any] = {"ssid": "", "connected": False, "ip": "", "gateway": "", "ips": self._local_ipv4_list()}
        try:
            w = self._get_wifi()
            net["ssid"] = str(w.get_ssid(from_cache=False) or "").strip()
            net["connected"] = bool(w.is_connected())
            net["ip"] = str(w.get_ip() or "").strip()
            net["gateway"] = str(w.get_gateway() or "").strip()
        except Exception as exc:
            net["error"] = f"{type(exc).__name__}"

        bat = read_battery_sysfs(self.battery_sysfs_dir)
        power = {
            "capacity": bat.get("capacity"),
            "voltage_mv": int(round((bat.get("voltage_v") or 0) * 1000)) if bat.get("voltage_v") is not None else None,
            "present": bat.get("present"),
        }
        # Expose driver_status label transparently without treating it as ground truth for mains
        power["driver_status"] = bat.get("driver_status") or ""

        thermal_c = None
        tdir = Path("/sys/class/thermal")
        try:
            for z in sorted(tdir.glob("thermal_zone*"))[:8]:
                v = (z / "temp").read_text(encoding="utf-8").strip()
                tv = float(v)
                if tv > 1000.0:
                    tv = tv / 1000.0
                if 0.0 < tv < 150.0:
                    thermal_c = round(tv, 1) if thermal_c is None else max(thermal_c, round(tv, 1))
        except Exception:
            pass

        mem_avail_mb = None
        for line in _read_text(Path("/proc/meminfo"), 2048).splitlines():
            if line.startswith("MemAvailable:"):
                try:
                    mem_avail_mb = round(int(line.split()[1]) / 1024.0, 0)
                except Exception:
                    pass

        disk_free_mb = None
        try:
            usage = shutil.disk_usage("/")
            disk_free_mb = round(usage.free / (1024 * 1024), 0)
        except Exception:
            pass

        uptime_s = None
        try:
            up = float(_read_text(Path("/proc/uptime"), 64).split()[0])
            uptime_s = round(up, 0)
        except Exception:
            pass

        return {
            "ok": True,
            "device": hostname,
            "model": model or "MaixCAM2",
            "chip": chip or "AX630C",
            "ts_ms": int(time.time() * 1000),
            "uptime_s": uptime_s,
            "network": net,
            "power": power,
            "thermal_c": thermal_c,
            "mem_available_mb": mem_avail_mb,
            "disk_free_mb": disk_free_mb,
            "measurement": self._read_live_state_summary(),
        }

    def scan_wifi(self) -> dict[str, Any]:
        try:
            w = self._get_wifi()
            w.start_scan()
        except Exception as exc:
            return {"ok": False, "error": f"启动扫描失败: {type(exc).__name__}"}
        try:
            self._sleep(self._scan_wait_s)
            aps_raw = w.get_scan_result() or []
            best: dict[str, dict[str, Any]] = {}
            for ap in aps_raw:
                try:
                    ssid = str(ap.ssid_str() if hasattr(ap, "ssid_str") else getattr(ap, "ssid", "") or "")
                    if not ssid:
                        continue
                    rssi = int(getattr(ap, "rssi", -100))
                    sec = str(getattr(ap, "security", "") or "")
                    ch = int(getattr(ap, "channel", 0) or 0)
                except Exception:
                    continue
                prev = best.get(ssid)
                if prev is None or rssi > prev["rssi"]:
                    best[ssid] = {"ssid": ssid, "rssi": rssi, "security": _security_label(sec), "channel": ch}
            items = sorted(best.values(), key=lambda x: x["rssi"], reverse=True)[:20]
            return {"ok": True, "count": len(items), "aps": items}
        except Exception as exc:
            return {"ok": False, "error": f"读取扫描结果失败: {type(exc).__name__}: {str(exc)[:80]}"}
        finally:
            try:
                w.stop_scan()
            except Exception:
                pass

    def set_wifi(self, req: dict[str, Any]) -> dict[str, Any]:
        ssid = req.get("ssid")
        password = req.get("password", "")
        if not isinstance(ssid, str):
            return {"ok": False, "error": "ssid 必须是字符串"}
        if not isinstance(password, str):
            return {"ok": False, "error": "password 必须是字符串"}

        ssid_b = ssid.encode("utf-8")
        pass_b = password.encode("utf-8")
        if not (1 <= len(ssid_b) <= 32) or any(c in ssid for c in ("\x00", "\r", "\n")):
            return {"ok": False, "error": "SSID 须为 1~32 字节且不含换行或 NUL"}
        if not (len(pass_b) == 0 or 8 <= len(pass_b) <= 63) or any(c in password for c in ("\x00", "\r", "\n")):
            return {"ok": False, "error": "Wi-Fi 密码须为 0 字节（开放网络）或 8~63 字节（WPA/WPA2），且不含换行或 NUL"}

        try:
            timeout_s = int(req.get("timeout_s", 25))
        except Exception:
            timeout_s = 25
        timeout_s = max(5, min(45, timeout_s))

        try:
            w = self._get_wifi()
            rc = w.connect(ssid, password, wait=True, timeout=timeout_s)
        except Exception as exc:
            msg = redact_sensitive(f"{type(exc).__name__}: {exc}", [password])
            return {"ok": False, "ssid": ssid, "error": f"配网异常（未泄露密码）: {msg[:120]}"}

        rc_val = _err_to_int(rc)
        if rc_val == 0:
            ip = ""
            connected = False
            try:
                ip = str(w.get_ip() or "")
                connected = bool(w.is_connected())
            except Exception:
                pass
            ok = bool(connected and ip)
            if ok:
                return {
                    "ok": True,
                    "ssid": ssid,
                    "ip": ip,
                    "message": f"已连接到「{ssid[:24]}」并获取 IP：{ip}",
                }
            return {
                "ok": False,
                "ssid": ssid,
                "error": "官方接口返回成功但暂未获取到 IP，请检查该网络 DHCP 或稍后重试",
            }
        # Official Wifi.connect already rolls back prior STA config on failure
        return {
            "ok": False,
            "ssid": ssid,
            "rolled_back_to_previous": True,
            "error": f"连接新 Wi-Fi 失败（错误码 {rc_val}），官方接口已执行原 Wi-Fi 回滚保护",
        }

    def _wifi_password_from_conf(self) -> str:
        txt = _read_text(self.wpa_conf_path, 4096)
        m = re.search(r'psk="([^"]+)"', txt)
        return m.group(1) if m else ""

    def get_logs(self) -> dict[str, Any]:
        wifi_psk = self._wifi_password_from_conf()
        parts: list[str] = []

        lp = self.live_state_path
        if lp.is_file():
            try:
                st = json.loads(lp.read_text(encoding="utf-8", errors="replace"))
                if isinstance(st, dict):
                    acts = st.get("activity_log") or []
                    lines = []
                    for a in acts[-15:]:
                        if isinstance(a, dict):
                            lines.append(f"[{a.get('t', '')}] {a.get('text', '')}")
                    if lines:
                        parts.append("=== 测量 App 最近事件 ===\n" + "\n".join(lines))
            except Exception:
                pass

        tail = ""
        try:
            p = self.last_run_log_path
            if p.is_file():
                raw = p.read_bytes()[-5000:]
                tail = raw.decode("utf-8", errors="replace")
        except Exception:
            pass
        if tail:
            parts.append("=== last_run.log 尾部 ===\n" + tail[-3500:])

        journal_tail = ""
        try:
            jr = self._run(
                ["journalctl", "-u", "pineameter-ble-maint.service", "-n", "40", "--no-pager", "--output=short-precise"],
                capture_output=True, text=True, timeout=5,
            )
            if getattr(jr, "returncode", 1) == 0 and str(jr.stdout or "").strip():
                journal_tail = str(jr.stdout).strip()[-2500:]
        except Exception:
            journal_tail = ""
        if journal_tail:
            parts.append("=== BLE 运维服务近期日志 ===\n" + journal_tail)

        body = "\n\n".join(parts) if parts else "（暂无本地运行日志）"
        body = redact_sensitive(body, [wifi_psk])
        return {"ok": True, "text": body[:5500], "redacted": True}

    def get_diagnostics(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []

        def add(name: str, level: str, detail: str):
            # level in ok / warn / fail / info
            checks.append({"name": name, "level": level, "ok": level in ("ok", "info"), "detail": str(detail)[:140]})

        # 1. Wi-Fi link
        w = None
        gw = ""
        try:
            w = self._get_wifi()
            connected = bool(w.is_connected())
            ip = str(w.get_ip() or "").strip()
            gw = str(w.get_gateway() or "").strip()
            ssid = str(w.get_ssid(from_cache=False) or "").strip()
            add("Wi-Fi 连接", "ok" if (connected and ip) else "fail", f"SSID={ssid or '-'} IP={ip or '-'} 网关={gw or '-'}")
        except Exception as exc:
            add("Wi-Fi 连接", "fail", f"查询异常: {type(exc).__name__}")

        # 2. Gateway reachability
        if gw:
            gw = gw.strip()
            try:
                r = self._run(["ping", "-c", "1", "-W", "2", gw], capture_output=True, text=True, timeout=5)
                ok_ping = getattr(r, "returncode", 1) == 0
                add("网关连通", "ok" if ok_ping else "fail", f"ping {gw} {'通过' if ok_ping else '超时/失败'}")
            except Exception as exc:
                add("网关连通", "warn", f"ping 检查不可用: {type(exc).__name__}")
        else:
            add("网关连通", "warn", "未获取到默认网关")

        # 3. Model cloud endpoint TCP 443 (no API key, connect-only)
        try:
            ok_cloud = bool(self._tcp_check("api.modelbest.cn", 443, 4.0))
            add("模型服务网络", "ok" if ok_cloud else "fail", "api.modelbest.cn:443 TCP " + ("可达" if ok_cloud else "不可达（请检查 Wi-Fi 与外网连接）"))
        except Exception:
            add("模型服务网络", "warn", "网络检查异常")

        # 4. System clock sanity
        tm = time.localtime()
        clock_ok = 2026 <= tm.tm_year <= 2035
        add("系统时间", "ok" if clock_ok else "fail", time.strftime("%Y-%m-%d %H:%M:%S", tm) + ("（本地时钟年份正常）" if clock_ok else "（本地时钟年份异常，证书校验可能失败）"))

        # 5. Disk free
        try:
            free_mb = shutil.disk_usage("/").free / (1024 * 1024)
            lvl = "ok" if free_mb >= 1500 else ("warn" if free_mb >= 500 else "fail")
            add("存储空间", lvl, f"根分区剩余 {free_mb:.0f} MB")
        except Exception:
            add("存储空间", "warn", "无法读取磁盘剩余空间")

        # 6. RAM
        mem_mb = None
        for line in _read_text(Path("/proc/meminfo"), 2048).splitlines():
            if line.startswith("MemAvailable:"):
                try:
                    mem_mb = int(line.split()[1]) / 1024.0
                except Exception:
                    pass
        if mem_mb is not None:
            add("可用内存", "ok" if mem_mb >= 120 else ("warn" if mem_mb >= 80 else "fail"), f"MemAvailable 约 {mem_mb:.0f} MB")

        # 7. Battery
        bat = read_battery_sysfs(self.battery_sysfs_dir)
        if bat.get("present"):
            cap = bat.get("capacity")
            v = bat.get("voltage_v")
            lvl = "warn" if (cap is not None and cap <= 20) else "ok"
            add("电池电量", lvl, f"{cap if cap is not None else '?'}% / {v if v is not None else '?'}V（驱动标签 {bat.get('driver_status') or '-'}）")
        else:
            add("电池电量", "info", "未检测到电池电量计或纯市电供电")

        # 8. Microphone card presence (read-only; never opens capture/playback)
        cards = _read_text(Path("/proc/asound/cards"), 1024)
        add("麦克风声卡", "ok" if ("Audio" in cards or "card" in cards.lower()) else "warn", "声卡节点存在" if cards.strip() else "未检测到 ALSA 声卡")

        # 9. Measurement app heartbeat (informational; not an error on desktop home)
        meas = self._read_live_state_summary()
        if meas["running"]:
            add("测量 App 运行状态", "ok", f"正在运行，状态快照 {meas['state_file_age_s']} 秒前更新")
        else:
            add("测量 App 运行状态", "info", f"测量 App 当前未在运行（桌面首页或未启动，busy 锁={'存在' if meas['busy_lock'] else '无'}）")

        ok_all = not any(c["level"] == "fail" for c in checks)
        return {"ok": ok_all, "summary_ok": sum(1 for c in checks if c["level"] == "ok"), "total": len(checks), "checks": checks}

    def execute(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = str(req.get("cmd") or "")
        if cmd == "ping":
            return {"ok": True, "pong": True, "ts_ms": int(time.time() * 1000)}
        if cmd == "get_status":
            return self.get_status()
        if cmd == "scan_wifi":
            return self.scan_wifi()
        if cmd == "set_wifi":
            return self.set_wifi(req)
        if cmd == "get_diagnostics":
            return self.get_diagnostics()
        if cmd == "get_logs":
            return self.get_logs()
        if cmd == "reboot_device":
            return {"ok": False, "error": "reboot_device 必须由服务调度器处理"}  # handled in service to schedule safely
        return {"ok": False, "error": f"不支持的命令: {cmd[:32]}"}


class BleMaintenanceService:
    """Bridges BluezGattServer characteristics with MaintenanceBackend."""

    def __init__(
        self,
        backend: MaintenanceBackend | None = None,
        local_name: str | None = None,
        schedule_fn: Callable[[float, Callable[[], None]], Any] | None = None,
        reboot_runner: Callable[[], Any] | None = None,
        status_refresh_s: float = 15.0,
    ):
        self.backend = backend or MaintenanceBackend()
        self.local_name = local_name or self._default_name()
        self._schedule = schedule_fn or self._default_schedule
        self._reboot_runner = reboot_runner or (lambda: subprocess.Popen(["systemctl", "reboot"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
        self._srv: BluezGattServer | None = None
        self._status_refresh_s = float(status_refresh_s)
        self._stop_event = threading.Event()
        self._wifi_job_lock = threading.Lock()
        self._active_jobs = 0
        self._jobs_lock = threading.Lock()
        self._last_evt_value = b'{"ready":true}'

    @staticmethod
    def _default_schedule(delay_s: float, fn: Callable[[], None]) -> None:
        t = threading.Timer(float(delay_s), fn)
        t.daemon = True
        t.start()

    @staticmethod
    def _default_name() -> str:
        host = socket.gethostname()
        short = host[-4:] if len(host) >= 4 else host
        return f"PM-Maint-{short}"[:24]

    def _emit_envelopes(self, job_id: str, kind: str, obj: dict) -> None:
        srv = self._srv
        if srv is None:
            return
        chunks = chunk_result_envelopes(job_id, kind, obj)
        for i, c in enumerate(chunks):
            srv.notify("evt", c)
            if len(chunks) > 12 and i < len(chunks) - 1:
                time.sleep(0.004)
        self._last_evt_value = chunks[-1]

    def _on_write(self, data: bytes, _opts: dict) -> None:
        job_id = ""
        try:
            if len(data) > MAX_CMD_BYTES:
                self._emit_envelopes("", "result", {"id": "", "ok": False, "error": f"命令包过大（{len(data)} > {MAX_CMD_BYTES} 字节），请精简指令参数"})
                return
            req = json.loads(data.decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("not an object")
        except Exception:
            self._emit_envelopes("", "result", {"id": "", "ok": False, "error": "无法解析命令 JSON"})
            return

        job_id = str(req.get("id") or "")[:40]
        cmd = str(req.get("cmd") or "")
        base_resp = {"id": job_id, "cmd": cmd}

        if cmd not in ALLOWED_COMMANDS:
            self._emit_envelopes(job_id, "result", {**base_resp, "ok": False, "error": f"不支持的命令: {cmd[:32]}"})
            return

        with self._jobs_lock:
            if self._active_jobs >= 4:
                self._emit_envelopes(job_id, "result", {**base_resp, "ok": False, "error": "运维任务队列繁忙，请稍后重试"})
                return
            self._active_jobs += 1

        self._emit_envelopes(job_id, "ack", {"ok": True, "accepted": True, "cmd": cmd})

        def _worker():
            try:
                if cmd == "set_wifi":
                    if not self._wifi_job_lock.acquire(blocking=False):
                        res = {"ok": False, "error": "已有 Wi-Fi 配网任务正在执行，请等待完成后再试"}
                    else:
                        try:
                            res = self.backend.set_wifi(req)
                        finally:
                            self._wifi_job_lock.release()
                elif cmd == "reboot_device":
                    if req.get("confirm") is not True:
                        res = {"ok": False, "error": "reboot_device 需要显式 confirm=true 确认，未执行重启"}
                    else:
                        res = {"ok": True, "message": "设备将在 2 秒后重启", "reboot_scheduled": True}
                        self._schedule(2.0, self._run_reboot_safe)
                else:
                    res = self.backend.execute(req)
                out = {**base_resp, **res, "id": job_id, "cmd": cmd}
                self._emit_envelopes(job_id, "result", out)
                self._refresh_info_cache()
                if cmd != "get_status":
                    extra_secret = str(req.get("password") or "") if cmd == "set_wifi" else ""
                    extra_arg = [extra_secret] if extra_secret else []
                    detail_raw = str(res.get("ip") or res.get("error") or res.get("message") or "")[:100]
                    detail_safe = redact_sensitive(detail_raw, extra_arg)
                    ssid_note = ""
                    if cmd == "set_wifi":
                        pass_bytes = len(str(req.get("password") or "").encode("utf-8"))
                        ssid_note = f" ssid={redact_sensitive(str(req.get('ssid') or '')[:32], extra_arg)} pass_len={pass_bytes}"
                    print(f"[ble-maint] job={job_id} cmd={cmd}{ssid_note} ok={bool(res.get('ok'))} info={detail_safe}", flush=True)
            except Exception as exc:
                safe_msg = redact_sensitive(f"{type(exc).__name__}: {str(exc)[:100]}")
                self._emit_envelopes(job_id, "result", {**base_resp, "ok": False, "error": safe_msg})
            finally:
                with self._jobs_lock:
                    self._active_jobs = max(0, self._active_jobs - 1)

        threading.Thread(target=_worker, name=f"ble-maint-job-{cmd}", daemon=True).start()

    def _run_reboot_safe(self) -> None:
        try:
            self._reboot_runner()
        except Exception:
            pass

    def _refresh_info_cache(self) -> None:
        srv = self._srv
        if srv is None:
            return
        try:
            txt = self.backend.compact_status_text().encode("utf-8")
            if len(txt) > 500:
                txt = b'{"ok":true}'
            srv.set_cached_value("info", txt)
        except Exception:
            pass

    def _read_info(self, _opts: dict) -> bytes:
        srv = self._srv
        if srv is not None and "info" in srv._values:
            return srv._values["info"]
        try:
            return self.backend.compact_status_text().encode("utf-8")[:500]
        except Exception:
            return b'{"ok":true}'

    def start(self) -> None:
        init_info = b'{"ready":true}'
        try:
            init_info = self.backend.compact_status_text().encode("utf-8")[:500]
        except Exception:
            pass
        self._srv = BluezGattServer(
            service_uuid=SERVICE_UUID,
            local_name=self.local_name,
            chars=[
                {"key": "info", "uuid": INFO_UUID, "flags": ["read", "notify"], "value": init_info, "read_cb": self._read_info},
                {"key": "cmd", "uuid": CMD_UUID, "flags": ["write", "write-without-response"], "write_cb": self._on_write},
                {"key": "evt", "uuid": EVT_UUID, "flags": ["read", "notify"], "value": self._last_evt_value},
            ],
        )
        self._srv.start()
        t = threading.Thread(target=self._periodic_status_loop, name="ble-status-refresh", daemon=True)
        t.start()

    def _periodic_status_loop(self) -> None:
        while not self._stop_event.wait(self._status_refresh_s):
            if self._stop_event.is_set():
                break
            try:
                self._refresh_info_cache()
                if self._srv is not None:
                    val = self._srv._values.get("info", b'{"ok":true}')
                    self._srv.notify("info", val)
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        if self._srv is not None:
            try:
                self._srv.stop()
            except Exception:
                pass
            self._srv = None


def main_cli(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="PineaMeter BLE 运维守护服务（配网/体检/状态）")
    p.add_argument("--name", default="", help="BLE 广播名称（默认 PM-Maint-<主机尾缀>）")
    p.add_argument("--print-info", action="store_true", help="打印服务 UUID 后退出")
    args = p.parse_args(argv)

    if args.print_info:
        print(json.dumps({"service_uuid": SERVICE_UUID, "info_uuid": INFO_UUID, "cmd_uuid": CMD_UUID, "evt_uuid": EVT_UUID}))
        return 0

    stop_event = threading.Event()

    def _sig(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    svc = BleMaintenanceService(local_name=(args.name or None))
    try:
        svc.start()
        print(f"[ble-maint] started name={svc.local_name} uuid={SERVICE_UUID}", flush=True)
    except Exception as exc:
        print(f"[ble-maint] start failed: {type(exc).__name__}: {exc}", flush=True)
        try:
            svc.stop()
        except Exception:
            pass
        return 1

    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    finally:
        svc.stop()
        print("[ble-maint] stopped cleanly", flush=True)
    return 0
