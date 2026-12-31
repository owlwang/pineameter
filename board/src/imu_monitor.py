"""Optional board IMU tilt monitoring and gravity-tilt compensation for monocular distance.

Default policy: DISABLED (enabled=False). When disabled, no thread is spawned and no IMU/I2C device
is opened. Can be toggled at runtime from the Web control API (`set_imu`).

Orientation source on MaixCAM2 (松果派): built-in ST LSM6DSOW six-axis IMU via
`maix.ext_dev.imu.IMU("default")` -> `read_all(calib_gryo=True, radian=True).acc` (m/s^2).
Static pitch/roll angles are derived from the gravity vector only (no gyroscope integration drift).
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

GRAVITY_MIN_NORM = 3.0  # m/s^2: reject zero/uninitialized samples during sensor open warmup


def gravity_angles_deg(ax: float, ay: float, az: float) -> tuple[float | None, float | None]:
    """Return (pitch_deg, roll_deg) from specific force vector (ax, ay, az).

    Returns (None, None) if norm is too small (sensor not initialized / free fall).
    """
    n = math.sqrt(ax * ax + ay * ay + az * az)
    if not math.isfinite(n) or n < GRAVITY_MIN_NORM:
        return None, None
    pitch = math.degrees(math.atan2(-ax, math.hypot(ay, az)))
    roll = math.degrees(math.atan2(ay, az))
    return pitch, roll


def wrap_deg180(d: float) -> float:
    return (float(d) + 180.0) % 360.0 - 180.0


def tilt_angle_between_deg(cur: tuple[float, float, float], base: tuple[float, float, float]) -> float:
    """Exact angular separation (0..180 deg) between two gravity vectors (axis-convention free)."""
    cn = math.sqrt(sum(x * x for x in cur))
    bn = math.sqrt(sum(x * x for x in base))
    if cn < 1e-9 or bn < 1e-9:
        return 0.0
    dot = (cur[0] * base[0] + cur[1] * base[1] + cur[2] * base[2]) / (cn * bn)
    dot = max(-1.0, min(1.0, dot))
    return math.degrees(math.acos(dot))


def tilt_compensate_depth(
    depth_m: float,
    pixel_y: float,
    frame_w: int,
    frame_h: int,
    delta_pitch_deg: float,
    hfov_deg: float = 87.0,
) -> float:
    """Compensate axial depth (m) for camera pitch change from calibrated baseline.

    Ray geometry in pinhole camera frame (X right, Y down, Z optical axis forward), square pixels:
      fy_px = (frame_w / 2) / tan(hfov / 2)
      tan_v = (pixel_y - frame_h / 2) / fy_px
    Un-rotating measured (Y, Z) ray back to baseline orientation gives:
      z_base = z_now * (cos(dp) + tan_v * sin(dp))
    To stay safe and physically sensible this is applied only for modest tilts (|dp| <= 30 deg) and
    the multiplicative factor is clamped to [0.6, 1.6]. When dp == 0 it returns depth_m unchanged.
    """
    d = float(depth_m)
    dp = float(delta_pitch_deg)
    if not math.isfinite(d) or d <= 0 or not math.isfinite(dp):
        return depth_m
    if abs(dp) < 1e-6:
        return d
    dp_clamped = max(-30.0, min(30.0, dp))
    w = float(max(1, int(frame_w)))
    h = float(max(1, int(frame_h)))
    hfov = max(20.0, min(150.0, float(hfov_deg)))
    fy_px = (w / 2.0) / math.tan(math.radians(hfov) / 2.0)
    tan_v = (float(pixel_y) - h / 2.0) / fy_px
    rad = math.radians(dp_clamped)
    factor = math.cos(rad) + tan_v * math.sin(rad)
    factor = max(0.6, min(1.6, factor))
    return d * factor


def _default_sensor_factory():
    from maix.ext_dev import imu  # type: ignore

    s = imu.IMU("default")
    try:
        s.load_calib_gyro()
    except Exception:
        pass
    return s


def _read_acc_from_sensor(sensor: Any) -> tuple[float, float, float] | None:
    """Read accelerometer (ax, ay, az) via read_all().acc or read() prefix."""
    if hasattr(sensor, "read_all"):
        try:
            d = sensor.read_all(calib_gryo=True, radian=True)
            acc = d.acc
            if all(hasattr(acc, a) for a in ("x", "y", "z")):
                return float(acc.x), float(acc.y), float(acc.z)
            vals = [float(x) for x in acc]
            if len(vals) >= 3:
                return vals[0], vals[1], vals[2]
        except TypeError:
            # Fallback if mock/older binding uses calib_gyro spelling
            d = sensor.read_all()
            acc = d.acc
            return float(acc.x), float(acc.y), float(acc.z)
    if hasattr(sensor, "read"):
        vals = sensor.read()
        if vals and len(vals) >= 3:
            return float(vals[0]), float(vals[1]), float(vals[2])
    return None


class ImuMonitor:
    """Background IMU monitor with runtime on/off, baseline capture and shift detection."""

    def __init__(
        self,
        enabled: bool = False,
        tilt_warn_deg: float = 8.0,
        hold_s: float = 3.0,
        sample_interval_s: float = 0.2,
        hfov_deg: float = 87.0,
        baseline_samples: int = 15,
        sensor_factory: Callable[[], Any] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        now_mono: Callable[[], float] = time.monotonic,
        auto_thread: bool = True,
    ):
        self._auto_thread = bool(auto_thread)
        self.tilt_warn_deg = max(1.0, float(tilt_warn_deg))
        self.hold_s = max(0.2, float(hold_s))
        self.sample_interval_s = max(0.05, float(sample_interval_s))
        self.hfov_deg = float(hfov_deg)
        self.baseline_samples = max(3, int(baseline_samples))
        self._sensor_factory = sensor_factory or _default_sensor_factory
        self._on_event = on_event
        self._now = now_mono

        self._lock = threading.Lock()
        self._enabled = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sensor: Any = None
        self._reset_baseline_req = threading.Event()

        self._state = {
            "enabled": False,
            "available": False,
            "baseline_ready": False,
            "error": "",
            "pitch_deg": None,
            "roll_deg": None,
            "baseline_pitch_deg": None,
            "baseline_roll_deg": None,
            "delta_pitch_deg": None,
            "delta_roll_deg": None,
            "tilt_from_base_deg": None,
            "tilted": False,
            "shift_count": 0,
            "samples": 0,
            "updated_ms": 0,
        }
        self._base_vec: tuple[float, float, float] | None = None
        self._base_samples: list[tuple[float, float, float]] = []
        self._tilt_since_mono: float | None = None
        self._clear_since_mono: float | None = None
        self._tilted_latched = False
        self._tilt_shift_count = 0

        if enabled:
            self.set_enabled(True)

    def set_enabled(self, enabled: bool) -> None:
        en = bool(enabled)
        with self._lock:
            already = self._enabled
            self._enabled = en
            self._state["enabled"] = en
            if not en:
                self._state["tilted"] = False
                self._tilted_latched = False
        if en and not already:
            if self._auto_thread:
                self._start_thread()
        elif not en and already:
            self._stop_thread()
        elif en and already and self._auto_thread and not (self._thread and self._thread.is_alive()):
            self._start_thread()

    def recalibrate_baseline(self) -> None:
        self._reset_baseline_req.set()

    def _start_thread(self) -> None:
        self._stop_event.clear()
        t = threading.Thread(target=self._loop, name="imu-tilt-monitor", daemon=True)
        self._thread = t
        t.start()

    def _stop_thread(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3.0)
        self._thread = None
        self._sensor = None

    def close(self) -> None:
        self.set_enabled(False)

    def reset_state_after_disable(self) -> None:
        with self._lock:
            self._state["baseline_ready"] = False
            self._state["tilt_from_base_deg"] = None
            self._state["delta_pitch_deg"] = None
            self._state["delta_roll_deg"] = None
        self._base_vec = None
        self._base_samples = []
        self._tilt_since_mono = None
        self._clear_since_mono = None
        self._tilted_latched = False

    def process_sample(self, vec: tuple[float, float, float] | None, mono_t: float | None = None) -> None:
        """Feed one gravity vector sample (public for deterministic offline testing)."""
        if vec is None:
            return
        ax, ay, az = float(vec[0]), float(vec[1]), float(vec[2])
        pitch, roll = gravity_angles_deg(ax, ay, az)
        if pitch is None or roll is None:
            return
        t = self._now() if mono_t is None else float(mono_t)
        events: list[dict[str, Any]] = []

        with self._lock:
            if not self._state["enabled"]:
                return

            if self._reset_baseline_req.is_set() or not self._state["baseline_ready"]:
                if self._reset_baseline_req.is_set():
                    self._base_samples = []
                self._reset_baseline_req.clear()
                self._base_samples.append((ax, ay, az))
                if len(self._base_samples) < self.baseline_samples:
                    return
                bs = self._base_samples[-self.baseline_samples :]
                mx = sum(v[0] for v in bs) / len(bs)
                my = sum(v[1] for v in bs) / len(bs)
                mz = sum(v[2] for v in bs) / len(bs)
                self._base_vec = (mx, my, mz)
                bp, br = gravity_angles_deg(mx, my, mz)
                self._state["baseline_pitch_deg"] = round(bp, 2) if bp is not None else None
                self._state["baseline_roll_deg"] = round(br, 2) if br is not None else None
                self._state["baseline_ready"] = True
                self._base_samples = []
                self._tilt_since_mono = None
                self._clear_since_mono = None
                self._tilted_latched = False
                self._state["tilted"] = False

            bv = self._base_vec
            if bv is None:
                return
            dp = wrap_deg180(pitch - float(self._state["baseline_pitch_deg"]))
            dr = wrap_deg180(roll - float(self._state["baseline_roll_deg"]))
            tilt_from_base = tilt_angle_between_deg((ax, ay, az), bv)

            # Rising edge / sustained shift detection with hysteresis
            if tilt_from_base >= self.tilt_warn_deg:
                self._clear_since_mono = None
                if self._tilt_since_mono is None:
                    self._tilt_since_mono = t
                elif (t - self._tilt_since_mono) >= self.hold_s and not self._tilted_latched:
                    self._tilted_latched = True
                    self._tilt_shift_count += 1
                    events.append({
                        "type": "imu_tilt_shift",
                        "tilted": True,
                        "tilt_deg": round(tilt_from_base, 2),
                        "delta_pitch_deg": round(dp, 2),
                        "delta_roll_deg": round(dr, 2),
                        "shift_count": self._tilt_shift_count,
                        "text": f"检测到设备机位倾斜偏移（偏离基准约 {tilt_from_base:.1f}°，俯仰 {dp:+.1f}°、横滚 {dr:+.1f}°）",
                    })
            else:
                self._tilt_since_mono = None
                if tilt_from_base <= self.tilt_warn_deg * 0.5:
                    if self._clear_since_mono is None:
                        self._clear_since_mono = t
                    elif self._tilted_latched and (t - self._clear_since_mono) >= self.hold_s:
                        self._tilted_latched = False
                        events.append({
                            "type": "imu_tilt_cleared",
                            "tilted": False,
                            "tilt_deg": round(tilt_from_base, 2),
                            "text": "设备机位倾角已恢复至基准附近",
                        })
                else:
                    self._clear_since_mono = None

            self._state.update({
                "available": True,
                "error": "",
                "pitch_deg": round(pitch, 2),
                "roll_deg": round(roll, 2),
                "delta_pitch_deg": round(dp, 2),
                "delta_roll_deg": round(dr, 2),
                "tilt_from_base_deg": round(tilt_from_base, 2),
                "tilted": bool(self._tilted_latched),
                "shift_count": int(self._tilt_shift_count),
                "samples": int(self._state["samples"]) + 1,
                "updated_ms": int(time.time() * 1000),
            })

        # Emit callbacks outside lock (never deadlock with caller locks)
        if self._on_event is not None:
            for ev in events:
                try:
                    self._on_event(ev)
                except Exception:
                    pass

    def adjust_depth(self, raw_d: float, cx: float, cy: float, fw: int, fh: int) -> float:
        """Callable hook used by LocalEnricher when tilt compensation is active."""
        with self._lock:
            if not self._state["enabled"] or not self._state["baseline_ready"]:
                return raw_d
            dp = self._state["delta_pitch_deg"]
        if dp is None:
            return raw_d
        return tilt_compensate_depth(raw_d, cy, fw, fh, dp, self.hfov_deg)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _loop(self) -> None:
        sensor = None
        try:
            sensor = self._sensor_factory()
            self._sensor = sensor
            with self._lock:
                self._state["available"] = True
                self._state["error"] = ""
        except Exception as exc:
            with self._lock:
                self._state["available"] = False
                self._state["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
                self._state["enabled"] = False
                self._enabled = False
            return

        fail_count = 0
        while not self._stop_event.is_set():
            with self._lock:
                if not self._state["enabled"]:
                    break
            try:
                vec = _read_acc_from_sensor(sensor)
                self.process_sample(vec)
                fail_count = 0
            except Exception as exc:
                fail_count += 1
                if fail_count >= 5:
                    with self._lock:
                        self._state["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
                        self._state["available"] = False
                    break
            self._stop_event.wait(self.sample_interval_s)
