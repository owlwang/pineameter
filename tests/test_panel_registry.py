from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

import pytest

from scripts.panel_registry import PanelRegistry, validate_ipv4
from scripts.host_control import HostHandler, BoardRunnerManager
from http.server import ThreadingHTTPServer


def test_initial_seed_uses_real_current_ip_and_is_honest(tmp_path):
    rp = tmp_path / "reg" / "panel_registry.json"
    reg = PanelRegistry(path=rp, seed_ip="192.168.30.239", seed_now=1000)
    snap = reg.snapshot("192.168.30.239")
    assert len(snap["households"]) == 1 and len(snap["devices"]) == 1
    assert snap["households"][0]["device_count"] == 1
    assert snap["devices"][0]["ip"] == "192.168.30.239"
    assert snap["devices"][0]["household_id"] == snap["households"][0]["id"]
    # Permissions 0600 on file, 0700 on directory
    assert (rp.stat().st_mode & 0o777) == 0o600
    assert (rp.parent.stat().st_mode & 0o777) == 0o700


def test_household_crud_members_validation_and_unassign_on_delete(tmp_path):
    reg = PanelRegistry(path=tmp_path / "r.json", seed_ip="10.0.0.5")
    h = reg.upsert_household({
        "name": "2号家庭-李宅", "location": "北京朝阳", "note": "65寸电视",
        "members": [{"label": "爷爷", "age_band": "65岁及以上", "gender": "男"}, {"label": "孙女", "age_band": "18岁以下", "gender": "女"}],
    })
    hh_list = reg.snapshot()["households"]
    assert len(hh_list) == 2 and h["members"][0]["member_id"] == "M1" and h["members"][1]["member_id"] == "M2"

    # Update household with custom XSS-like text -> stored verbatim (escaped on UI), never executed
    reg.upsert_household({"id": h["id"], "name": "<img src=x onerror=alert(1)>", "location": "", "note": "", "members": h["members"]})
    stored = reg.snapshot()["households"]
    names = [x["name"] for x in stored]
    assert "<img src=x onerror=alert(1)>" in names

    # Invalid age band / gender rejected
    with pytest.raises(ValueError):
        reg.upsert_household({"name": "x", "members": [{"label": "a", "age_band": "999"}]})
    with pytest.raises(ValueError):
        reg.upsert_household({"name": "x", "members": [{"label": "a", "gender": "未知枚举"}]})
    with pytest.raises(ValueError):
        reg.upsert_household({"name": "   "})
    with pytest.raises(ValueError):
        reg.upsert_household({"name": "带\n换行控制符"})

    # Bind a device then delete household -> device survives unassigned
    d = reg.upsert_device({"name": "客厅A", "ip": "192.168.30.77", "household_id": h["id"]})
    reg.delete_household(h["id"])
    snap = reg.snapshot()
    assert all(x["id"] != h["id"] for x in snap["households"])
    assert len(snap["devices"]) == 2  # original seed + new device both still exist
    dv = [x for x in snap["devices"] if x["id"] == d["id"]][0]
    assert dv["household_id"] == ""


def test_device_ip_validation_uniqueness_and_select_logic(tmp_path):
    reg = PanelRegistry(path=tmp_path / "r.json", seed_ip="10.0.0.10")
    # Invalid IPv4 inputs rejected
    for bad in ("192.168.1.2; ls", "999.1.1.1", "0.0.0.0", "224.0.0.1", "example.com", "10.0.0.1:8790", "-oProxyCommand=x", "10.0.0.256"):
        with pytest.raises(ValueError):
            reg.upsert_device({"name": "d", "ip": bad})

    h2 = reg.upsert_household({"name": "客户乙", "members": []})["id"]
    d2 = reg.upsert_device({"name": "设备B", "ip": "192.168.5.20", "household_id": h2, "room": "主卧"})
    # Duplicate IP on another device id rejected
    with pytest.raises(ValueError):
        reg.upsert_device({"name": "设备C", "ip": "192.168.5.20", "household_id": h2})
    # Editing same device id keeps its IP fine
    reg.upsert_device({"id": d2["id"], "name": "设备B改名", "ip": "192.168.5.20", "household_id": h2})
    # Nonexistent household rejected
    with pytest.raises(ValueError):
        reg.upsert_device({"name": "D", "ip": "192.168.5.99", "household_id": "hh_nonexistent"})

    # Select device -> target_ip & active household auto-follow device's household
    sel = reg.select(device_id=d2["id"])
    assert sel["target_ip"] == "192.168.5.20" and sel["active_household_id"] == h2

    # Nonexistent select rejected
    with pytest.raises(ValueError):
        reg.select(device_id="dev_missing")
    with pytest.raises(ValueError):
        reg.select(household_id="hh_missing")


def test_empty_registry_not_reseeded_after_user_deletes_all(tmp_path):
    rp = tmp_path / "r.json"
    reg = PanelRegistry(path=rp, seed_ip="10.0.0.1")
    hid = reg.snapshot()["households"][0]["id"]
    did = reg.snapshot()["devices"][0]["id"]
    reg.delete_device(did)
    reg.delete_household(hid)
    assert reg.snapshot()["devices"] == [] and reg.snapshot()["households"] == []
    # Reload from disk: respects user's empty state instead of re-inserting sample customer
    reg2 = PanelRegistry(path=rp, seed_ip="10.0.0.1")
    assert reg2.snapshot()["devices"] == [] and reg2.snapshot()["households"] == []


class _FakeHttpMgr:
    def __init__(self, tmp_path):
        self.board_ip = "10.0.0.50"
        self.registry = PanelRegistry(path=tmp_path / "reg.json", seed_ip=self.board_ip)
        self.switched_to = []

    def connect_ip(self, ip, auto_start=False):
        self.switched_to.append(ip)
        self.board_ip = ip
        return {"ok": True, "ip": ip, "ssh_online": False, "board_app_up": False}


def test_http_registry_routes_and_probe_uses_registered_ip_only(tmp_path, monkeypatch):
    import scripts.host_control as hc

    mgr = _FakeHttpMgr(tmp_path)
    probed_ips = []

    def fake_probe(ip, timeout_s=2.5, token=None):
        probed_ips.append(ip)
        return True, "App 在线 · fake"

    monkeypatch.setattr(hc, "probe_device_app", fake_probe)
    hcls = type("H", (HostHandler,), {"manager": mgr})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), hcls)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"

    def req(method, path, obj=None):
        data = json.dumps(obj).encode() if obj is not None else None
        r = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        code, j = req("GET", "/api/registry")
        assert code == 200 and j["ok"] and len(j["devices"]) == 1
        did_seed = j["devices"][0]["id"]

        # Create household and device via HTTP
        code, j = req("POST", "/api/registry/household", {"name": "三户", "members": [{"label": "爸爸", "age_band": "35-49", "gender": "男"}]})
        assert code == 200 and j["ok"]
        hh_id = j["saved_id"]

        code, j = req("POST", "/api/registry/device", {"name": "卧室机", "ip": "192.168.40.66", "household_id": hh_id})
        assert code == 200 and j["ok"]
        did2 = j["saved_id"]

        # Bad IP via HTTP returns 400 with ok False
        code, j = req("POST", "/api/registry/device", {"name": "坏", "ip": "1.1.1.1; rm -rf /"})
        assert code == 400 and j["ok"] is False

        # Select device switches manager target IP through connect_ip
        code, j = req("POST", "/api/registry/select", {"device_id": did2})
        assert code == 200 and mgr.board_ip == "192.168.40.66" and mgr.switched_to == ["192.168.40.66"]
        assert j["registry"]["current_target_ip"] == "192.168.40.66"

        # Probe only touches stored IP of registered device_id, ignoring any malicious 'ip' field in body
        code, j = req("POST", "/api/registry/probe", {"id": did_seed, "ip": "169.254.169.254"})
        assert code == 200 and probed_ips == ["10.0.0.50"]
        assert j["registry"]["devices"][0]["last_probe_ok"] is True

        # Delete device only removes registry entry
        code, j = req("POST", "/api/registry/device/delete", {"id": did2})
        assert code == 200 and all(d["id"] != did2 for d in j["registry"]["devices"])
        code, j = req("POST", "/api/registry/unknown", {})
        assert code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_manager_registry_defaults_isolated(tmp_path):
    cfg = tmp_path / "cfg.json"
    rp = tmp_path / "reg.json"
    m = BoardRunnerManager(board_ip="192.168.30.239", config_path=cfg, registry_path=rp)
    assert m.registry.path == rp
    assert m.registry.snapshot()["devices"][0]["ip"] == "192.168.30.239"


def test_index_html_registry_markup_and_js_syntax():
    root = Path(__file__).resolve().parents[1]
    html = (root / "board" / "src" / "web_assets" / "index.html").read_text(encoding="utf-8")
    assert 'id="regDetails"' in html and 'id="devBody"' in html and 'id="hhSelect"' in html
    # regDetails must be marked host-only so board standalone :8790 hides it
    reg_tag_pos = html.index('id="regDetails"')
    reg_tag_start = html.rindex('<section', 0, reg_tag_pos)
    reg_tag_end = html.index('>', reg_tag_pos)
    reg_open_tag = html[reg_tag_start:reg_tag_end]
    assert 'data-host-only="1"' in reg_open_tag, reg_open_tag
    assert "querySelectorAll('[data-host-only]')" in html
    # BLE maintenance entry point: host-only, opens in new tab, must NOT trigger switchTab (not .nav-tab)
    assert 'id="navBleMaintLink"' in html and 'href="/ble-maintenance"' in html
    nav_ble_tag = html[html.rindex("<a", 0, html.index('id="navBleMaintLink"')):html.index(">", html.index('id="navBleMaintLink"'))]
    assert 'data-host-only="1"' in nav_ble_tag and 'target="_blank"' in nav_ble_tag
    assert 'nav-ext-link' in nav_ble_tag and 'nav-tab' not in nav_ble_tag
    # Separated clean posture & expression canvases (no raw noisy keypoint skeleton)
    assert 'id="poseCanvas"' in html and 'id="exprCanvas"' in html and 'id="sceneCanvas"' not in html
    assert "const POST_KEY = {sitting:'sitting', standing:'standing', lying:'lying'};" in html
    assert "subLabel: v.member_label ? String(v.member_label) : ('观众 ' + slotNum)" in html
    # Threshold-based status colors and visible threshold ticks on metric bars
    assert 'id="soundTick"' in html and 'id="memTick"' in html
    assert 'const SOUND_SILENCE_RMS = 185;' in html and 'const MEM_WARN_MB = 220;' in html and 'const MEM_CRIT_MB = 150;' in html
    assert 'function renderMetricIndicators(' in html and 'metric-legend' in html
    assert 'const gateWarming =' in html and "? '确认中' : rawPostText" in html
    # MiniCPM5 supervisor tuning & contribution ablation panels
    assert 'id="btnSupToggle"' in html and 'id="supDecisionList"' in html
    assert 'id="btnRunAblation"' in html and 'id="ablBody"' in html
    assert "action: 'set_supervisor'" in html and "action: 'run_ablation'" in html
    assert "data-view=\"canvases\"" in html
    assert "esc(d.name)" in html and "esc(m.label)" in html and "esc(hhNameById(d.household_id))" in html

    # Extract main inline script and check syntax with node if available
    if shutil.which("node"):
        scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
        assert scripts
        js_path = root / "dist" / "_check_index_script.js"
        js_path.parent.mkdir(parents=True, exist_ok=True)
        js_path.write_text(scripts[-1], encoding="utf-8")
        try:
            p = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, timeout=15)
            assert p.returncode == 0, p.stderr
        finally:
            js_path.unlink(missing_ok=True)



def test_html_state_machine_no_competing_poll_intervals():
    root = Path(__file__).resolve().parents[1]
    html = (root / "board" / "src" / "web_assets" / "index.html").read_text(encoding="utf-8")
    # Only the single serial tickLoop chain is allowed to schedule state/status polling
    assert "setInterval(refreshState" not in html
    assert "setInterval(refreshHost" not in html
    assert "function evaluateStateMachine(" in html and "failStreak >= 6" in html
    assert 'id="btnMainAction"' in html and 'id="btnQuit"' not in html and 'id="offlineBanner"' not in html
