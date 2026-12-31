"""Battery fuel-gauge monitoring (CW2015) and external power loss / low-battery protection.

Facts verified on MaixCAM2 (松果派, AX630C):
- `/sys/class/power_supply/cw2015-battery/` exposes real `capacity` (%) and `voltage_now` (uV).
- Kernel logs `No monitored battery, some properties will be missing`, so `status` always reads
  `Discharging` and `current_now` stays `0` even while charging. Never rely on `status` for mains state.
- USB device controller link power state in `/sys/kernel/debug/8000000.dwc3/link_state` (`On` when USB
  link is powered) plus battery voltage trend gives a practical mains-loss signal.

Power protection design:
- Monitoring is passive (sysfs/debugfs file reads only; never opens charger/battery via I2C ioctl).
- Low-battery protective exit ONLY fires when power source is confidently battery (`power_source ==
  "battery"` with confident evidence) AND capacity stays <= shutdown_soc for hold_s seconds, and latches
  once per app run so it can never fire repeatedly. Default thresholds: warn 20%, shutdown 8%, hold 20s.
- The callback only sets flags/events on AppMain; camera/DB cleanup and system poweroff run in AppMain's
  main thread / `finally` path after normal baseline restore.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_SYSFS_BATTERY = "/sys/class/power_supply/cw2015-battery"
DEFAULT_LINK_STATE_PATH = "/sys/kernel/debug/8000000.dwc3/link_state"


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def read_battery_sysfs(sysfs_dir: str | Path = DEFAULT_SYSFS_BATTERY) -> dict[str, Any]:
    p = Path(sysfs_dir)
    present = _read_int(p / "present")
    cap = _read_int(p / "capacity")
    v_uv = _read_int(p / "voltage_now")
    c_ua = _read_int(p / "current_now")
    status = ""
    try:
        status = (p / "status").read_text(encoding="utf-8").strip()[:24]
    except Exception:
        status = ""
    v_v = (v_uv / 1e6) if (v_uv is not None and 2_000_000 <= v_uv <= 5_000_000) else None
    return {
        "present": bool(present == 1) if present is not None else (p.is_dir()),
        "capacity": (max(0, min(100, cap)) if cap is not None and 0 <= cap <= 100 else None),
        "voltage_v": round(v_v, 3) if v_v is not None else None,
        "current_a": round(c_ua / 1e6, 3) if c_ua is not None else None,
        "driver_status": status,
    }


def read_usb_link_state(link_state_path: str | Path = DEFAULT_LINK_STATE_PATH) -> str | None:
    try:
        txt = Path(link_state_path).read_text(encoding="utf-8").strip()
        return txt[:32] if txt else None
    except Exception:
        return None


class PowerMonitor:
    def __init__(
        self,
        enabled: bool = True,
        warn_soc: float = 20.0,
        shutdown_soc: float = 8.0,
        hold_s: float = 20.0,
        poll_interval_s: float = 2.0,
        poweroff_after_exit: bool = True,
        jump_threshold_v: float = 0.045,
        link_non_on_hold_s: float = 8.0,
        sysfs_battery: str | Path = DEFAULT_SYSFS_BATTERY,
        link_state_path: str | Path = DEFAULT_LINK_STATE_PATH,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        now_mono: Callable[[], float] = time.monotonic,
    ):
        self.enabled = bool(enabled)
        self.warn_soc = float(warn_soc)
        self.shutdown_soc = max(1.0, min(float(warn_soc) - 1.0, float(shutdown_soc)))
        self.hold_s = max(3.0, float(hold_s))
        self.poll_interval_s = max(1.0, float(poll_interval_s))
        self.poweroff_after_exit = bool(poweroff_after_exit)
        self.jump_threshold_v = float(jump_threshold_v)
        self.link_non_on_hold_s = max(2.0, float(link_non_on_hold_s))
        self.sysfs_battery = Path(sysfs_battery)
        self.link_state_path = Path(link_state_path)
        self._on_event = on_event
        self._now = now_mono

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._v_history: list[tuple[float, float]] = []
        self._power_loss_count = 0
        self._protect_triggered = False
        self._was_on_battery = False
        self._low_since_mono: float | None = None
        self._last_low_warn_active = False
        self._non_on_since: float | None = None
        self._last_poll_v: tuple[float, float] | None = None
        self._suppress_link_bat = False

        self._state: dict[str, Any] = {
            "enabled": self.enabled,
            "has_battery": False,
            "battery_percent": None,
            "voltage_v": None,
            "power_source": "unknown",  # "mains" | "battery" | "unknown"
            "power_confident": False,
            "link_state": None,
            "battery_warning": False,
            "power_loss_count": 0,
            "low_battery_events": 0,
            "protect_triggered": False,
            "updated_ms": 0,
            "policy": {
                "warn_soc": self.warn_soc,
                "shutdown_soc": self.shutdown_soc,
                "hold_s": self.hold_s,
                "poweroff_after_exit": self.poweroff_after_exit,
                "jump_threshold_v": self.jump_threshold_v,
                "link_non_on_hold_s": self.link_non_on_hold_s,
            },
        }

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="power-monitor", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3.0)
        self._thread = None

    def read_sample(self, mono_t: float | None = None) -> tuple[dict[str, Any], str | None]:
        bat = read_battery_sysfs(self.sysfs_battery)
        link = read_usb_link_state(self.link_state_path)
        return self.evaluate(bat, link, mono_t), bat.get("driver_status", "")

    def evaluate(self, bat: dict[str, Any], link_state: str | None, mono_t: float | None = None) -> dict[str, Any]:
        """Pure-state transition update; returns snapshot dict. Emits callbacks outside lock."""
        t = self._now() if mono_t is None else float(mono_t)
        present = bool(bat.get("present"))
        cap = bat.get("capacity")
        v = bat.get("voltage_v")
        events: list[dict[str, Any]] = []

        with self._lock:
            v_history: list[tuple[float, float]] = []
            drop_rate_v_min: float | None = None
            if isinstance(v, (int, float)) and v > 0:
                self._v_history.append((t, float(v)))
                cutoff = t - 90.0
                self._v_history = [(ts, vv) for ts, vv in self._v_history if ts >= cutoff]
                v_history = list(self._v_history)
                if len(v_history) >= 2 and (v_history[-1][0] - v_history[0][0]) >= 15.0:
                    span_min = (v_history[-1][0] - v_history[0][0]) / 60.0
                    drop_rate_v_min = (v_history[0][1] - v_history[-1][1]) / span_min

            # Determine power source:
            # Real-hardware trace (2026-12-31 unplug/replug test) showed:
            #   - unplug: link_state On -> Suspend at once, voltage drops ~70mV ~2.5s later;
            #   - replug: voltage rebounds +71mV immediately, but link_state stays Suspend (even minutes later).
            # So link_state != On alone cannot mean battery; combine step-jump voltage and link hold timer.
            prev_src = self._state.get("power_source", "unknown")
            link_norm = (str(link_state).strip().lower() if link_state is not None else "")
            link_valid = bool(link_norm)
            link_on = link_norm in ("on", "link_on", "1", "true")

            if link_on:
                self._non_on_since = None
            elif link_valid and self._non_on_since is None:
                self._non_on_since = t

            dv = None
            if isinstance(v, (int, float)) and v > 0 and self._last_poll_v is not None:
                dt = t - self._last_poll_v[0]
                if 0.0 < dt <= 10.0:
                    dv = float(v) - float(self._last_poll_v[1])
            if isinstance(v, (int, float)) and v > 0:
                self._last_poll_v = (t, float(v))
            else:
                self._last_poll_v = None

            # Sustained downward drift over >=8s window (>=40mV) as backup to single-step jumps
            drift_drop = False
            if len(v_history) >= 2 and isinstance(v, (int, float)):
                older = [vv for ts, vv in v_history if ts <= t - 8.0]
                if older and (older[0] - float(v)) >= 0.04 and (v_history[-1][0] - t) >= -5.0:
                    drift_drop = True

            if not present:
                source = "mains"
                confident = True
                self._suppress_link_bat = False
            elif dv is not None and dv >= self.jump_threshold_v:
                source = "mains"
                confident = True
                # Voltage rebound proved charger reattached; old non-On link state is stale until link returns On
                self._suppress_link_bat = True
            elif dv is not None and (dv <= -self.jump_threshold_v or drift_drop):
                source = "battery"
                confident = True
            elif link_on:
                source = "mains"
                confident = True
                self._suppress_link_bat = False
            elif self._suppress_link_bat:
                # Confirmed mains via rebound; link hasn't woken back to On yet. Stay mains (high plateau confirms).
                source = "mains"
                confident = True if (v is None or v >= 4.17) else (prev_src == "mains")
            elif link_valid and self._non_on_since is not None and (t - self._non_on_since) >= self.link_non_on_hold_s:
                source = "battery"
                confident = True
            else:
                # Initial grace window after link went non-On (before voltage evidence): hold prior source unconfident
                if prev_src in ("mains", "battery"):
                    source = prev_src
                    confident = False
                else:
                    source = "unknown"
                    confident = False

            now_conf_bat = bool(source == "battery" and confident)
            was_conf_bat = bool(self._was_on_battery)

            # Confirmed mains->battery edge fires power-loss event once
            if now_conf_bat and not was_conf_bat:
                self._was_on_battery = True
                self._power_loss_count += 1
                self._state["power_loss_count"] = self._power_loss_count
                events.append({
                    "type": "external_power_lost",
                    "text": f"外接电源断开（停电或插头松脱），设备已切换到电池供电（剩余 {cap if cap is not None else '?'}%）",
                    "flush_data": True,
                })
            elif not now_conf_bat and was_conf_bat and confident and source == "mains":
                self._was_on_battery = False
                events.append({
                    "type": "external_power_restored",
                    "text": "外接电源已恢复供电",
                    "flush_data": False,
                })

            warn = bool(cap is not None and cap <= self.warn_soc)
            if warn and not self._last_low_warn_active:
                self._last_low_warn_active = True
                if now_conf_bat:
                    events.append({
                        "type": "battery_low_warning",
                        "text": f"电池电量偏低（{cap}%）且正在电池供电，建议检查外部供电",
                        "flush_data": True,
                    })
            elif not warn:
                self._last_low_warn_active = False

            protect_fired = False
            can_protect = bool(now_conf_bat and cap is not None and cap <= self.shutdown_soc)
            if can_protect and not self._protect_triggered:
                if self._low_since_mono is None:
                    self._low_since_mono = t
                elif (t - self._low_since_mono) >= self.hold_s:
                    self._protect_triggered = True
                    protect_fired = True
                    events.append({
                        "type": "low_battery_protect",
                        "text": f"电池电量降至保护阈值（{cap}% ≤ {self.shutdown_soc:.0f}%）且持续电池供电，执行保护性保存与断电关机",
                        "flush_data": True,
                        "poweroff_after_exit": self.poweroff_after_exit,
                    })
            else:
                self._low_since_mono = None

            self._state.update({
                "has_battery": present,
                "battery_percent": cap,
                "voltage_v": v,
                "power_source": source,
                "power_confident": bool(confident),
                "link_state": link_state,
                "battery_warning": warn,
                "low_battery_events": int(self._state.get("low_battery_events", 0)) + (1 if protect_fired else 0),
                "protect_triggered": bool(self._protect_triggered),
                "updated_ms": int(time.time() * 1000),
            })
            snap = dict(self._state)
            snap["policy"] = dict(self._state["policy"])

        if self._on_event is not None:
            for ev in events:
                try:
                    self._on_event(ev)
                except Exception:
                    pass
        return snap

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            d = dict(self._state)
            d["policy"] = dict(self._state["policy"])
            return d

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.read_sample()
            except Exception:
                pass
            self._stop_event.wait(self.poll_interval_s)
