from __future__ import annotations

from board.src.power_monitor import PowerMonitor, read_battery_sysfs


def bat(cap, v, present=True):
    return {"present": present, "capacity": cap, "voltage_v": v, "current_a": 0.0, "driver_status": "Discharging"}


def test_read_battery_sysfs_missing_dir(tmp_path):
    b = read_battery_sysfs(tmp_path / "nonexistent")
    assert b["capacity"] is None
    assert b["voltage_v"] is None


def test_low_battery_never_triggers_when_on_mains():
    events = []
    pm = PowerMonitor(warn_soc=20.0, shutdown_soc=8.0, hold_s=10.0, on_event=lambda e: events.append(e))
    for t in range(0, 300, 5):
        pm.evaluate(bat(3, 4.19), "On", mono_t=float(t))
    assert pm.snapshot()["protect_triggered"] is False
    assert pm.snapshot()["power_source"] == "mains"
    assert not any(e["type"] == "low_battery_protect" for e in events)


def test_power_loss_transition_and_recovery_events():
    events = []
    pm = PowerMonitor(on_event=lambda e: events.append(e))
    pm.evaluate(bat(90, 4.18), "On", mono_t=0.0)
    assert pm.snapshot()["power_source"] == "mains"
    pm.evaluate(bat(90, 4.12), "Off", mono_t=5.0)
    s = pm.snapshot()
    assert s["power_source"] == "battery"
    assert s["power_loss_count"] == 1
    assert any(e["type"] == "external_power_lost" for e in events)

    # Repeat off samples must NOT increment power_loss_count again
    for t in (10.0, 15.0):
        pm.evaluate(bat(89, 4.11), "Off", mono_t=t)
    assert pm.snapshot()["power_loss_count"] == 1

    pm.evaluate(bat(89, 4.17), "On", mono_t=20.0)
    assert pm.snapshot()["power_source"] == "mains"
    assert any(e["type"] == "external_power_restored" for e in events)


def test_low_battery_protect_requires_hold_duration_and_latches_once():
    events = []
    pm = PowerMonitor(warn_soc=20.0, shutdown_soc=8.0, hold_s=15.0, poweroff_after_exit=True, on_event=lambda e: events.append(e))
    # Start on mains then lose power at low SOC (battery confirmed via sharp voltage drop)
    pm.evaluate(bat(6, 3.72), "On", mono_t=0.0)
    pm.evaluate(bat(6, 3.71), "Off", mono_t=1.0)
    assert pm.snapshot()["protect_triggered"] is False
    # Sharp -0.06V drop confirms battery at t=5; protection timer starts then and needs hold_s=15s
    pm.evaluate(bat(6, 3.65), "Off", mono_t=5.0)
    assert pm.snapshot()["power_source"] == "battery"
    assert pm.snapshot()["power_confident"] is True
    assert pm.snapshot()["protect_triggered"] is False
    pm.evaluate(bat(6, 3.64), "Off", mono_t=15.0)
    assert pm.snapshot()["protect_triggered"] is False
    pm.evaluate(bat(6, 3.64), "Off", mono_t=20.5)
    assert pm.snapshot()["protect_triggered"] is True
    prot = [e for e in events if e["type"] == "low_battery_protect"]
    assert len(prot) == 1
    assert prot[0]["poweroff_after_exit"] is True

    # Further battery samples do not fire protect again
    pm.evaluate(bat(4, 3.65), "Off", mono_t=40.0)
    assert len([e for e in events if e["type"] == "low_battery_protect"]) == 1


def test_low_battery_hold_resets_if_power_restored():
    events = []
    pm = PowerMonitor(warn_soc=20.0, shutdown_soc=8.0, hold_s=20.0, on_event=lambda e: events.append(e))
    pm.evaluate(bat(5, 4.18), "On", mono_t=0.0)
    pm.evaluate(bat(5, 3.7), "Off", mono_t=1.0)  # -0.48V drop -> confident battery immediately, timer starts t=1
    pm.evaluate(bat(5, 3.69), "Off", mono_t=10.0)
    # Power restored via voltage rebound (even while link_state still Suspend) -> timer must reset
    pm.evaluate(bat(5, 4.15), "Suspend", mono_t=15.0)
    pm.evaluate(bat(5, 4.16), "Suspend", mono_t=60.0)
    assert pm.snapshot()["power_source"] == "mains"
    assert pm.snapshot()["protect_triggered"] is False
    assert not any(e["type"] == "low_battery_protect" for e in events)


def test_battery_warning_on_low_soc_mains_does_not_protect():
    pm = PowerMonitor(warn_soc=20.0, shutdown_soc=8.0)
    pm.evaluate(bat(15, 3.9), "On", mono_t=0.0)
    assert pm.snapshot()["battery_warning"] is True
    assert pm.snapshot()["protect_triggered"] is False


REAL_POWER_PULL_TRACE = [(0.0, 4.227, 'On'), (0.5, 4.227, 'On'), (1.01, 4.227, 'On'), (1.51, 4.227, 'On'), (2.02, 4.227, 'On'), (2.52, 4.229, 'On'), (3.03, 4.229, 'On'), (3.53, 4.229, 'On'), (4.03, 4.229, 'On'), (4.54, 4.229, 'On'), (5.04, 4.229, 'Suspend'), (5.54, 4.229, 'Suspend'), (6.05, 4.229, 'Suspend'), (6.55, 4.229, 'Suspend'), (7.06, 4.229, 'Suspend'), (7.56, 4.159, 'Suspend'), (8.06, 4.159, 'Suspend'), (8.57, 4.159, 'Suspend'), (9.07, 4.159, 'Suspend'), (9.57, 4.159, 'Suspend'), (10.08, 4.159, 'Suspend'), (10.58, 4.159, 'Suspend'), (11.09, 4.159, 'Suspend'), (11.59, 4.159, 'Suspend'), (12.1, 4.159, 'Suspend'), (12.6, 4.151, 'Suspend'), (13.1, 4.151, 'Suspend'), (13.61, 4.151, 'Suspend'), (14.11, 4.151, 'Suspend'), (14.61, 4.151, 'Suspend'), (15.12, 4.151, 'Suspend'), (15.62, 4.151, 'Suspend'), (16.12, 4.151, 'Suspend'), (16.63, 4.151, 'Suspend'), (17.13, 4.151, 'Suspend'), (17.64, 4.222, 'Suspend'), (18.14, 4.222, 'Suspend'), (18.64, 4.222, 'Suspend'), (19.15, 4.222, 'Suspend'), (19.65, 4.222, 'Suspend'), (20.16, 4.222, 'Suspend'), (20.66, 4.222, 'Suspend'), (21.16, 4.222, 'Suspend'), (21.67, 4.222, 'Suspend'), (22.17, 4.222, 'Suspend')]


def test_real_unplug_replug_trace_replay():
    """Replay the actual 2026-12-31 board unplug/replug recording.

    Observed: unplug at ~5.0s (link On->Suspend, voltage drops 4.229->4.159V at ~7.56s);
    replug at ~17.6s (voltage rebounds +71mV to 4.222V while link stays Suspend).
    Expect: mains -> one confirmed battery loss event -> mains restored at rebound (NOT stuck on battery).
    """
    events = []
    pm = PowerMonitor(poll_interval_s=0.5, on_event=lambda e: events.append(e))
    sources_at = []
    for t, v, link in REAL_POWER_PULL_TRACE:
        snap = pm.evaluate(bat(99, v), link, mono_t=t)
        sources_at.append((t, snap["power_source"], snap["power_confident"]))

    loss_events = [e for e in events if e["type"] == "external_power_lost"]
    restore_events = [e for e in events if e["type"] == "external_power_restored"]
    assert len(loss_events) == 1, f"expected 1 power loss, got {loss_events}"
    assert len(restore_events) == 1, f"expected 1 power restore, got {restore_events}"

    # Before 5s all mains
    assert all(s == "mains" for t, s, _ in sources_at if t < 5.0)
    # Battery period must contain 8.0..17.0s confidently on battery
    assert all(s == "battery" and c for t, s, c in sources_at if 8.0 <= t <= 17.0)
    # After rebound (t>=18.14s) must be confidently mains even though link is Suspend
    assert all(s == "mains" and c for t, s, c in sources_at if t >= 18.14)
    assert pm.snapshot()["power_source"] == "mains"
    assert pm.snapshot()["protect_triggered"] is False


def test_link_non_on_hold_timer_alone_detects_battery_without_voltage_jump():
    pm = PowerMonitor(link_non_on_hold_s=8.0)
    # Flat OCV voltage 4.10V with link Suspend (e.g. previously suspended link when unplugging from Suspend state)
    for t in (0.0, 2.0, 4.0, 6.0):
        pm.evaluate(bat(50, 4.10), "On", mono_t=t)
    pm.evaluate(bat(50, 4.10), "Suspend", mono_t=8.0)  # link just became non-On: grace window, unconfident
    assert pm.snapshot()["power_confident"] is False
    pm.evaluate(bat(50, 4.10), "Suspend", mono_t=15.0)  # < 8s hold still
    assert pm.snapshot()["power_confident"] is False
    pm.evaluate(bat(50, 4.10), "Suspend", mono_t=16.5)  # >= 8s hold
    assert pm.snapshot()["power_source"] == "battery"
    assert pm.snapshot()["power_confident"] is True


def test_second_unplug_while_link_still_suspend_detected_via_voltage_drop():
    pm = PowerMonitor()
    # 1st cycle: mains -> battery drop -> mains rebound while link stuck Suspend
    pm.evaluate(bat(80, 4.22), "On", mono_t=0.0)
    pm.evaluate(bat(80, 4.15), "Suspend", mono_t=2.0)  # unplug 1
    assert pm.snapshot()["power_source"] == "battery"
    pm.evaluate(bat(80, 4.22), "Suspend", mono_t=5.0)  # replug 1 (rebound), link still Suspend
    assert pm.snapshot()["power_source"] == "mains"
    # 2nd unplug before link ever returns to On: caught immediately by voltage drop
    pm.evaluate(bat(80, 4.15), "Suspend", mono_t=10.0)  # -0.07V drop
    assert pm.snapshot()["power_source"] == "battery"
    assert pm.snapshot()["power_confident"] is True
    assert pm.snapshot()["power_loss_count"] == 2
