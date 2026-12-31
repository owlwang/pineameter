from __future__ import annotations

import json
import time

import pytest

from board.src.ble_maintenance import (
    ALLOWED_COMMANDS,
    MAX_CMD_BYTES,
    BleMaintenanceService,
    MaintenanceBackend,
    chunk_result_envelopes,
    redact_sensitive,
)


class FakeAP:
    def __init__(self, ssid, rssi, sec="WPA2", ch=1):
        self._ssid = ssid
        self.rssi = rssi
        self.security = sec
        self.channel = ch

    def ssid_str(self):
        return self._ssid


class FakeWifi:
    def __init__(self, connect_rc=0):
        self.connect_rc = connect_rc
        self.connect_calls = []
        self.connected = True
        self.ip = "192.168.1.50"
        self.ssid = "HomeWifi"
        self.aps = [FakeAP("B", -70), FakeAP("A", -40), FakeAP("A", -75), FakeAP("", -30)]

    def start_scan(self):
        return 0

    def stop_scan(self):
        return None

    def get_scan_result(self):
        return self.aps

    def connect(self, ssid, password, wait=True, timeout=60):
        self.connect_calls.append({"ssid": ssid, "password": password, "wait": wait, "timeout": timeout})
        if self.connect_rc == 0:
            self.ssid = ssid
            self.connected = True
            self.ip = "192.168.1.99"
            return 0
        return self.connect_rc

    def get_ssid(self, from_cache=True):
        return self.ssid

    def is_connected(self):
        return self.connected

    def get_ip(self):
        return self.ip

    def get_gateway(self):
        return "192.168.1.1"


def make_backend(tmp_path, fw=None, connect_rc=0, runner=None):
    fake_w = fw or FakeWifi(connect_rc)
    psk_file = tmp_path / "wpa.conf"
    psk_file.write_text('network={\n ssid="HomeWifi"\n psk="SuperSecretPass123"\n}\n')
    live = tmp_path / "live_state.json"
    live.write_text(json.dumps({"running": True, "live": {"viewers": [{"present": True}]}, "activity_log": [{"t": "12:00:00", "text": "psk=\"SuperSecretPass123\" token sk-abcdefgh123456"}]}))

    def default_runner(args, **kw):
        class R:
            returncode = 0
            stdout = "1: wlan0 inet 192.168.1.50/24"
        return R()

    b = MaintenanceBackend(
        wifi_factory=lambda: fake_w,
        live_state_path=live,
        busy_path=tmp_path / "busy",
        last_run_log_path=tmp_path / "last_run.log",
        wpa_conf_path=psk_file,
        battery_sysfs_dir=tmp_path / "no_bat",
        sleep_fn=lambda s: None,
        command_runner=runner or default_runner,
        tcp_connect_check=lambda h, p, t: True,
        scan_wait_s=0.0,
    )
    return b, fake_w


def test_chunk_envelopes_reassemble_complex_unicode_and_escapes():
    obj = {"text": ('引号"反斜杠\\\n换行\t制表符 🚀 松果派测试 ' * 120), "arr": list(range(50))}
    chunks = chunk_result_envelopes("job-123", "result", obj)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 480
        env = json.loads(c.decode("utf-8"))
        assert env["id"] == "job-123" and env["kind"] == "result" and env["total"] == len(chunks)
    reordered = [json.loads(c.decode("utf-8")) for c in chunks]
    joined = "".join(sorted(reordered, key=lambda e: e["seq"])[i]["part"] for i in range(len(chunks)))
    assert json.loads(joined) == obj


def test_scan_wifi_dedup_and_sort(tmp_path):
    b, _ = make_backend(tmp_path)
    res = b.scan_wifi()
    assert res["ok"] is True
    ssids = [a["ssid"] for a in res["aps"]]
    assert ssids == ["A", "B"]  # deduped, strongest rssi first, empty skipped
    assert res["aps"][0]["rssi"] == -40


def test_scan_wifi_security_label_not_truncated_brackets(tmp_path):
    from board.src.ble_maintenance import _security_label

    b, w = make_backend(tmp_path)
    w.aps = [
        FakeAP("Mix", -40, "[WPA-PSK-CCMP+TKIP][WPA2-PSK-CCMP+TKIP][WPS][ESS]", 1),
        FakeAP("Pure2", -50, "[WPA2-PSK-CCMP][WPS][ESS]", 44),
        FakeAP("Pure2OnlyEss", -55, "[WPA2-PSK-CCMP][ESS]", 36),
        FakeAP("Wpa3", -60, "[WPA3-SAE-CCMP][ESS]", 149),
        FakeAP("Open", -65, "[ESS]", 11),
        FakeAP("Wpa3Transition", -66, "[WPA2-PSK-CCMP][WPA3-SAE-CCMP][ESS]", 149),
    ]
    res = b.scan_wifi()
    labels = {a["ssid"]: a["security"] for a in res["aps"]}
    assert labels == {
        "Mix": "WPA/WPA2",
        "Pure2": "WPA2",
        "Pure2OnlyEss": "WPA2",
        "Wpa3": "WPA3",
        "Open": "开放",
        "Wpa3Transition": "WPA2/WPA3",
    }
    for a in res["aps"]:
        assert "[" not in a["security"] and "]" not in a["security"]
    assert _security_label("WPA2") == "WPA2"


def test_set_wifi_validation_and_official_connect(tmp_path):
    b, w = make_backend(tmp_path)
    # Invalid short password rejected without calling wifi.connect
    bad = b.set_wifi({"ssid": "NewNet", "password": "123"})
    assert bad["ok"] is False
    assert w.connect_calls == []

    # Bad ssid newline rejected
    bad2 = b.set_wifi({"ssid": "bad\nssid", "password": "12345678"})
    assert bad2["ok"] is False and w.connect_calls == []

    ok = b.set_wifi({"ssid": "NewNet", "password": "StrongPass99", "timeout_s": 30})
    assert ok["ok"] is True
    assert ok["ip"] == "192.168.1.99"
    assert "StrongPass99" not in json.dumps(ok)  # password never echoed back
    assert w.connect_calls[0]["timeout"] == 30

    # Password in failure exception is redacted
    class ExplodingWifi(FakeWifi):
        def connect(self, *a, **kw):
            raise RuntimeError("auth failed for pass SuperSecretPass123")

    b2, _ = make_backend(tmp_path, fw=ExplodingWifi())
    res2 = b2.set_wifi({"ssid": "NewNet", "password": "SuperSecretPass123"})
    assert res2["ok"] is False
    assert "SuperSecretPass123" not in json.dumps(res2)


def test_wifi_failure_reports_official_rollback(tmp_path):
    b, _ = make_backend(tmp_path, connect_rc=-2)
    res = b.set_wifi({"ssid": "WrongNet", "password": "wrongpass123"})
    assert res["ok"] is False
    assert res["rolled_back_to_previous"] is True
    assert "wrongpass123" not in json.dumps(res)


def test_logs_redact_wifi_psk_and_tokens(tmp_path):
    b, _ = make_backend(tmp_path)
    (tmp_path / "last_run.log").write_text("connect failed psk=\"SuperSecretPass123\" Authorization Bearer abc.def.ghi " + ("x" * 50))
    res = b.get_logs()
    assert res["ok"] is True and res["redacted"] is True
    assert "SuperSecretPass123" not in res["text"]
    assert "sk-abcdefgh123456" not in res["text"]
    assert "abc.def.ghi" not in res["text"]


def test_logs_include_ble_journal_redacted_and_filter_bridge_ips(tmp_path):
    def runner(args, **kw):
        class R:
            returncode = 0
        if args and args[0] == "journalctl":
            R.stdout = "Dec 31 python3: [ble-maint] set_wifi failed psk=\"SuperSecretPass123\"\n"
        else:
            R.stdout = (
                "2: wlan0 inet 192.168.1.50/24 brd 192.168.1.255 scope global wlan0\n"
                "3: docker0 inet 172.17.0.1/16 scope global docker0\n"
                "4: br-abc123 inet 172.18.0.1/16 scope global br-abc123\n"
                "5: usb0 inet 10.228.124.1/24 scope global usb0\n"
            )
        return R()

    b, _ = make_backend(tmp_path, runner=runner)
    assert b._local_ipv4_list() == ["192.168.1.50"]
    logs = b.get_logs()
    assert "BLE 运维服务近期日志" in logs["text"]
    assert "SuperSecretPass123" not in logs["text"]


def test_clock_check_does_not_claim_https_verified(tmp_path):
    b, _ = make_backend(tmp_path)
    res = b.get_diagnostics()
    clock_row = next(c for c in res["checks"] if c["name"] == "系统时间")
    assert "本地时钟" in clock_row["detail"]
    assert "HTTPS 时间有效" not in clock_row["detail"]


def test_service_set_wifi_journal_log_never_leaks_password(tmp_path, capsys):
    from board.src.ble_maintenance import BleMaintenanceService

    class LeakyBackend:
        def set_wifi(self, req):
            return {"ok": False, "error": f"connect failed for pass {req.get('password')}"}

        def execute(self, req):
            return {"ok": True}

        def compact_status_text(self):
            return "ok"

    svc = BleMaintenanceService(
        LeakyBackend(),
        local_name="PM-Test",
        schedule_fn=lambda d, fn: None,
        reboot_runner=lambda: None,
    )
    svc._emit_envelopes = lambda *a, **k: None
    # Run worker body synchronously by invoking captured thread target
    created = []

    class SyncThread:
        def __init__(self, target=None, **kw):
            self._target = target
            created.append(self)

        def start(self):
            self._target()

    import board.src.ble_maintenance as mod
    orig_thread = mod.threading.Thread
    mod.threading.Thread = SyncThread
    try:
        svc._on_write(json.dumps({"id": "j1", "cmd": "set_wifi", "ssid": "HomeWifi", "password": "SuperSecretPass123"}).encode(), {})
    finally:
        mod.threading.Thread = orig_thread
    out = capsys.readouterr().out
    assert "cmd=set_wifi" in out and "ssid=HomeWifi" in out and "pass_len=18" in out
    assert "SuperSecretPass123" not in out


def test_diagnostics_returns_checks(tmp_path):
    b, _ = make_backend(tmp_path)
    res = b.get_diagnostics()
    assert "checks" in res and len(res["checks"]) >= 8
    assert res["ok"] is True


def test_service_whitelist_ack_result_and_reboot_confirm(tmp_path):
    b, _ = make_backend(tmp_path)
    sent = []
    scheduled = []
    reboot_calls = []

    class FakeSrv:
        _values = {"info": b"{}"}

        def set_cached_value(self, k, v):
            self._values[k] = v

        def notify(self, key, data: bytes):
            sent.append(bytes(data))

    svc = BleMaintenanceService(
        backend=b,
        schedule_fn=lambda d, fn: scheduled.append((d, fn)),
        reboot_runner=lambda: reboot_calls.append(1),
    )
    svc._srv = FakeSrv()

    def collect_result(jid):
        for _ in range(200):
            res_parts = []
            for raw in sent:
                env = json.loads(raw.decode("utf-8"))
                if env.get("id") == jid and env.get("kind") == "result":
                    res_parts.append(env)
            if res_parts and len(res_parts) == res_parts[0]["total"]:
                res_parts.sort(key=lambda e: e["seq"])
                return json.loads("".join(e["part"] for e in res_parts))
            time.sleep(0.01)
        raise AssertionError(f"no complete result for {jid}")

    # Unknown command rejected synchronously
    svc._on_write(json.dumps({"id": "u1", "cmd": "shell_exec", "script": "ls"}).encode(), {})
    r_unknown = json.loads(sent[-1].decode("utf-8"))
    assert r_unknown["kind"] == "result"
    res_obj = json.loads("".join([r_unknown["part"]]))
    assert res_obj["ok"] is False

    # Ping produces ack + result
    svc._on_write(json.dumps({"id": "p1", "cmd": "ping"}).encode(), {})
    rp = collect_result("p1")
    assert rp["ok"] is True and rp["pong"] is True
    kinds = [json.loads(x)["kind"] for x in sent if json.loads(x).get("id") == "p1"]
    assert "ack" in kinds and "result" in kinds

    # Reboot without confirm must NOT schedule reboot
    svc._on_write(json.dumps({"id": "rb0", "cmd": "reboot_device"}).encode(), {})
    r0 = collect_result("rb0")
    assert r0["ok"] is False and scheduled == [] and reboot_calls == []

    # Reboot with confirm schedules after result is already queued
    svc._on_write(json.dumps({"id": "rb1", "cmd": "reboot_device", "confirm": True}).encode(), {})
    r1 = collect_result("rb1")
    assert r1["ok"] is True and len(scheduled) == 1 and reboot_calls == []
    scheduled[0][1]()
    assert reboot_calls == [1]


def test_wifi_concurrent_lock_rejects_parallel_provisioning(tmp_path):
    b, w = make_backend(tmp_path)
    started = []
    release = __import__("threading").Event()

    orig_connect = w.connect
    def slow_connect(*a, **kw):
        started.append(1)
        release.wait(2.0)
        return orig_connect(*a, **kw)

    w.connect = slow_connect
    svc = BleMaintenanceService(backend=b)
    sent = []

    class FakeSrv:
        _values = {"info": b"{}"}
        def set_cached_value(self, k, v): pass
        def notify(self, key, data): sent.append(bytes(data))

    svc._srv = FakeSrv()
    svc._on_write(json.dumps({"id": "w1", "cmd": "set_wifi", "ssid": "A1", "password": "12345678"}).encode(), {})
    for _ in range(100):
        if started:
            break
        time.sleep(0.01)
    # Second set_wifi while first is running must fail fast
    svc._on_write(json.dumps({"id": "w2", "cmd": "set_wifi", "ssid": "B2", "password": "12345678"}).encode(), {})
    release.set()
    time.sleep(0.2)
    all_txt = "".join(x.decode("utf-8") for x in sent)
    assert "w2" in all_txt
