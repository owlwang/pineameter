from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

from board.src.ble_maintenance import CMD_UUID, EVT_UUID, INFO_UUID, SERVICE_UUID
from scripts.build_ble_service import build_ble_service

ROOT = Path(__file__).resolve().parents[1]


def test_build_ble_service_runs_standalone_print_info(tmp_path):
    out_py = tmp_path / "ble_maintaind.py"
    info = build_ble_service(out_py)
    assert Path(info["path"]).is_file()
    assert info["sha256"] == __import__("hashlib").sha256(out_py.read_bytes()).hexdigest()

    r = subprocess.run([sys.executable, "-B", str(out_py), "--print-info"], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    payload = json.loads(r.stdout.strip().splitlines()[-1])
    assert payload["service_uuid"] == SERVICE_UUID
    assert payload["info_uuid"] == INFO_UUID
    assert payload["cmd_uuid"] == CMD_UUID
    assert payload["evt_uuid"] == EVT_UUID


def test_ble_web_html_uuids_match_backend_and_no_external_assets():
    html = (ROOT / "scripts" / "ble_maintenance.html").read_text(encoding="utf-8")
    for u in (SERVICE_UUID, INFO_UUID, CMD_UUID, EVT_UUID):
        assert u in html, f"missing uuid {u} in maintenance HTML"
    assert "navigator.bluetooth.requestDevice" in html
    assert "<script src=" not in html.lower()
    assert "<link" not in html.lower()
    assert 'id: jobId' in html or "Object.assign({ id: jobId }" in html


def test_ble_service_tool_unit_constant_and_safety():
    from scripts import ble_service_tool as t

    assert t.SERVICE_NAME == "pineameter-ble-maint.service"
    assert "After=bluetooth.service" in t.UNIT_TEXT
    assert 'Environment="LD_LIBRARY_PATH=' in t.UNIT_TEXT
    assert 'Environment="PATH=' in t.UNIT_TEXT
    # Ensure unit never touches measurement app or camera services
    assert "tv_ratings" not in t.UNIT_TEXT
    assert "camera" not in t.UNIT_TEXT.lower()
