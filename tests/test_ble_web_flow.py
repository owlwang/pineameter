from __future__ import annotations

import json
import shutil
import subprocess
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from board.src.ble_maintenance import chunk_result_envelopes
from scripts import host_control as hc

ROOT = Path(__file__).resolve().parents[1]
JS_TEST = ROOT / "tests" / "helpers" / "ble_maintenance_web_flow_test.js"


def test_host_ble_maintenance_route_serves_html():
    """GET /ble-maintenance returns the Web Bluetooth maintenance page without touching the board."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), hc.HostHandler)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ble-maintenance", timeout=5) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
        assert "PineaMeter BLE" in body and "navigator.bluetooth.requestDevice" in body
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_ble_web_page_js_reassembles_python_chunks(tmp_path):
    """End-to-end check that the browser JS reassembles chunks produced by Python chunk_result_envelopes."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed; skipping JS client protocol test")

    fixtures = {
        "get_status": [
            c.decode("utf-8")
            for c in chunk_result_envelopes("JOBID", "result", {
                "ok": True, "device": "松果板-test", "model": "MaixCAM2", "chip": "AX630C",
                "network": {"ssid": "Office-WiFi", "connected": True, "ip": "192.0.2.50", "gateway": "192.0.2.1", "ips": ["192.0.2.50"]},
                "power": {"capacity": 87, "voltage_mv": 4110},
                "thermal_c": 48.5, "mem_available_mb": 310.0, "disk_free_mb": 50000.0,
                "measurement": {"running": True, "present_viewers": 2},
            })
        ],
        "scan_wifi": [
            c.decode("utf-8")
            for c in chunk_result_envelopes("JOBID", "result", {
                "ok": True, "count": 2,
                "aps": [
                    {"ssid": "五楼会议室-5G", "rssi": -45, "security": "WPA2", "channel": 44},
                    {"ssid": "HomeWiFi", "rssi": -68, "security": "WPA2", "channel": 6},
                ],
            })
        ],
        "set_wifi_ok": [
            c.decode("utf-8")
            for c in chunk_result_envelopes("JOBID", "result", {
                "ok": True, "ssid": "五楼会议室-5G", "ip": "192.0.2.88",
                "message": "已连接到「五楼会议室-5G」并获取 IP：192.0.2.88",
            })
        ],
        "set_wifi_fail": [
            c.decode("utf-8")
            for c in chunk_result_envelopes("JOBID", "result", {
                "ok": False, "error": "连接新 Wi-Fi 失败（错误码 -1），官方接口已执行原 Wi-Fi 回滚保护",
                "rolled_back_to_previous": True,
            })
        ],
        "get_diagnostics": [
            c.decode("utf-8")
            for c in chunk_result_envelopes("JOBID", "result", {
                "ok": True, "summary_ok": 8, "total": 9,
                "checks": [
                    {"name": "Wi-Fi 连接", "level": "ok", "ok": True, "detail": "SSID=Office-WiFi"},
                    {"name": "存储空间", "level": "warn", "ok": False, "detail": "剩 900 MB"},
                ],
            })
        ],
        "ack_sample": chunk_result_envelopes("JOBID", "ack", {"ok": True, "accepted": True, "cmd": "get_status"})[0].decode("utf-8"),
    }
    fpath = tmp_path / "fixtures.json"
    fpath.write_text(json.dumps(fixtures, ensure_ascii=False), encoding="utf-8")

    proc = subprocess.run(
        [node, str(JS_TEST), str(ROOT / "scripts" / "ble_maintenance.html"), str(fpath)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"JS flow test failed:\n{proc.stdout}\n{proc.stderr}"
    summary_lines = [l for l in proc.stdout.splitlines() if l.startswith("JS_WEB_TEST_SUMMARY ")]
    assert summary_lines, proc.stdout
    summary = json.loads(summary_lines[-1][len("JS_WEB_TEST_SUMMARY "):])
    assert summary["total"] >= 13 and summary["failed"] == 0
