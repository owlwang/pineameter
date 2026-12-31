from __future__ import annotations

import math

import pytest

from board.src.imu_monitor import (
    ImuMonitor,
    gravity_angles_deg,
    tilt_angle_between_deg,
    tilt_compensate_depth,
)


def test_gravity_angles_reject_zero_vector():
    assert gravity_angles_deg(0.0, 0.0, 0.0) == (None, None)


def test_gravity_angles_level_and_tilt():
    p, r = gravity_angles_deg(0.0, 9.81, 0.0)
    assert p == pytest.approx(0.0, abs=1e-6)
    # Gravity specific force points up (+Y), now move slight upward component on Z axis -> pitch unchanged, roll changes
    p2, r2 = gravity_angles_deg(0.0, 9.0, 3.0)
    assert p2 == pytest.approx(0.0, abs=1e-6)
    assert abs(r2 - r) > 10.0


def test_tilt_angle_between_vectors():
    assert tilt_angle_between_deg((0, 9.8, 0), (0, 9.8, 0)) == pytest.approx(0.0, abs=1e-6)
    assert tilt_angle_between_deg((0, 1, 0), (1, 0, 0)) == pytest.approx(90.0, abs=1e-5)


def test_tilt_compensate_depth_zero_and_bounds():
    assert tilt_compensate_depth(2.5, 360, 1280, 720, 0.0) == 2.5
    # Extreme delta pitch is clamped to +-30 deg and factor within [0.6, 1.6]
    big = tilt_compensate_depth(2.5, 720, 1280, 720, 85.0)
    small = tilt_compensate_depth(2.5, 0, 1280, 720, 85.0)
    assert 0.6 * 2.5 - 1e-9 <= big <= 1.6 * 2.5 + 1e-9
    assert 0.6 * 2.5 - 1e-9 <= small <= 1.6 * 2.5 + 1e-9


def test_tilt_compensate_depth_inverse_relation():
    # For small angles, opposite delta pitch roughly inverts correction around center region
    d = 2.0
    dp = 12.0
    c1 = tilt_compensate_depth(d, 360, 1280, 720, dp)
    assert c1 != d  # off-center? center pixel_y=frame_h/2 gives tan_v=0 -> factor cos(dp) -> c1 slightly smaller than d
    c_center = tilt_compensate_depth(d, 360, 1280, 720, dp)
    assert c_center == pytest.approx(d * math.cos(math.radians(dp)), rel=1e-6)


def test_imu_monitor_disabled_by_default_opens_nothing():
    opened = []

    def factory():
        opened.append(1)
        raise RuntimeError("should not open")

    m = ImuMonitor(enabled=False, sensor_factory=factory)
    assert m.snapshot()["enabled"] is False
    assert opened == []
    m.close()


class FakeSensor:
    def __init__(self, vecs):
        self.vecs = list(vecs)

    def read_all(self, calib_gryo=True, radian=True):
        v = self.vecs.pop(0) if self.vecs else (0.0, 9.81, 0.0)

        class A:
            pass

        a = A()
        a.x, a.y, a.z = v
        out = A()
        out.acc = a
        return out


def test_imu_monitor_baseline_and_shift_detection():
    events = []
    m = ImuMonitor(
        enabled=False,
        tilt_warn_deg=8.0,
        hold_s=3.0,
        baseline_samples=3,
        on_event=lambda e: events.append(e),
        auto_thread=False,
    )
    m.set_enabled(True)
    # Feed baseline 3 samples + steady state at t=10
    base = (0.0, 9.81, 0.0)
    m.process_sample(base, mono_t=0.0)
    m.process_sample(base, mono_t=1.0)
    m.process_sample(base, mono_t=2.0)
    assert m.snapshot()["baseline_ready"] is True
    assert m.snapshot()["tilted"] is False

    # Small tilt 3 deg (< threshold) -> never tilted
    rad = math.radians(3.0)
    small_vec = (math.sin(rad) * 9.81, math.cos(rad) * 9.81, 0.0)
    for t in (3.0, 5.0, 8.0, 12.0):
        m.process_sample(small_vec, mono_t=t)
    assert m.snapshot()["tilted"] is False

    # Large tilt 20 deg sustained: only alerts AFTER hold_s (3s)
    rad20 = math.radians(20.0)
    big_vec = (-math.sin(rad20) * 9.81, math.cos(rad20) * 9.81, 0.0)
    m.process_sample(big_vec, mono_t=20.0)
    assert m.snapshot()["tilted"] is False  # timer just started
    m.process_sample(big_vec, mono_t=21.0)
    assert m.snapshot()["tilted"] is False
    m.process_sample(big_vec, mono_t=23.2)
    snap = m.snapshot()
    assert snap["tilted"] is True
    assert snap["shift_count"] == 1
    assert any(e["type"] == "imu_tilt_shift" for e in events)

    # Compensation active and changes depth sensibly
    adj = m.adjust_depth(2.0, 640, 360, 1280, 720)
    assert adj != 2.0
    m.close()
    assert m.snapshot()["enabled"] is False


def test_imu_monitor_shift_count_latches_not_spam():
    m2 = ImuMonitor(enabled=False, tilt_warn_deg=8.0, hold_s=1.0, baseline_samples=3, auto_thread=False)
    m2.set_enabled(True)
    base = (0.0, 9.8, 0.0)
    for i in range(3):
        m2.process_sample(base, mono_t=float(i))
    rad = math.radians(25)
    v = (-math.sin(rad) * 9.8, math.cos(rad) * 9.8, 0.0)
    m2.process_sample(v, mono_t=10.0)
    m2.process_sample(v, mono_t=11.5)
    m2.process_sample(v, mono_t=20.0)
    assert m2.snapshot()["shift_count"] == 1
    # Disabling clears tilted latch and closes thread safely
    m2.set_enabled(False)
    assert m2.snapshot()["tilted"] is False
    m2.close()


def test_imu_monitor_double_enable_spawns_only_one_thread():
    opened = []

    class SlowFake:
        def read_all(self, **kw):
            import time as _t
            _t.sleep(0.05)
            class A: x, y, z = 0.0, 9.8, 0.0
            class D: acc = A()
            return D()

    def factory():
        opened.append(1)
        return SlowFake()

    m = ImuMonitor(enabled=False, sensor_factory=factory)
    assert opened == []
    m.set_enabled(True)
    m.set_enabled(True)
    m.set_enabled(True)
    import time as _t
    _t.sleep(0.15)
    assert len(opened) == 1  # sensor opened exactly once despite 3 enable calls
    m.close()
