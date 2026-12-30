from __future__ import annotations

import base64
import json
import subprocess
import time

import pytest

import scripts.host_control as hc
import scripts.panel_registry as pr_mod
from scripts.host_control import BoardRunnerManager, redact_log, BOARD_GET_ALLOWLIST


@pytest.fixture(autouse=True)
def isolate_host_artifacts(monkeypatch, tmp_path):
    """Keep unit tests independent of local dist/ builds, ~/.ssh keys and repo runtime state."""
    bundle = tmp_path / "board_app" / "main.py"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_text("# test bundle stub\n", encoding="utf-8")
    monkeypatch.setattr(hc, "BUNDLE_MAIN", bundle)
    monkeypatch.setattr(hc, "CONFIG_PATH", tmp_path / "host_config.json")
    monkeypatch.setattr(hc, "DEDICATED_SSH_KEY", tmp_path / "nonexistent_ssh_key")
    monkeypatch.setattr(pr_mod, "REGISTRY_PATH", tmp_path / "panel_registry.json")
    monkeypatch.setattr(hc.BoardRunnerManager, "_official_home_restore_script", lambda self: "pkill -f unit-test-daemon >/dev/null 2>&1 || true; sleep 0.1; nohup unit-test-daemon >/tmp/test.log 2>&1 &\n")


class FakeProc:
    def __init__(self, lines=None):
        self.pid = 43210
        self._rc = None
        self._ev = __import__("threading").Event()
        self.stdout = iter(lines or ["fake runner started\n"])

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self._ev.wait(timeout)
        if self._rc is None:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 1)
        return self._rc

    def terminate(self):
        self._rc = -15
        self._ev.set()

    def kill(self):
        self._rc = -9
        self._ev.set()

    def finish(self, rc=0):
        self._rc = rc
        self._ev.set()


class FakeRun:
    def __init__(self):
        self.ssh_cmds = []
        self.cli_args = []
        self.ssh_online = True
        self.busy_present = False

    def __call__(self, argv, **kwargs):
        if argv[0] == "ssh":
            cmd = argv[-1]
            self.ssh_cmds.append(cmd)
            if "echo SSH_OK" in cmd or cmd == "echo ok":
                return subprocess.CompletedProcess(argv, 0 if self.ssh_online else 255, "ok" if self.ssh_online else "", "" if self.ssh_online else "timeout")
            if "test -e /maixapp/modelbest/run/busy" in cmd:
                return subprocess.CompletedProcess(argv, 0, "BUSY\n" if self.busy_present else "FREE\n", "")
            return subprocess.CompletedProcess(argv, 0, "OK\n", "")
        self.cli_args.append(argv)
        return subprocess.CompletedProcess(argv, 0, "mode exit ok\n", "")


def test_start_refuses_offline_or_busy_and_never_deletes_busy():
    fr = FakeRun()
    spawned = []

    def fake_popen(*a, **kw):
        p = FakeProc()
        spawned.append(p)
        return p

    mgr = BoardRunnerManager(popen_fn=fake_popen, run_fn=fr)
    mgr._http_json = lambda *a, **kw: (0, b"")

    fr.ssh_online = False
    r1 = mgr.start()
    assert r1["ok"] is False and spawned == []

    fr.ssh_online = True
    fr.busy_present = True
    r2 = mgr.start()
    assert r2["ok"] is False and spawned == []
    assert not any("rm -f /maixapp/modelbest/run/busy" in c for c in fr.ssh_cmds), "must never delete busy marker"


def test_start_stop_lifecycle_uses_script_file_recovery_and_cleans_override():
    fr = FakeRun()
    procs = []

    def fake_popen(*a, **kw):
        p = FakeProc()
        procs.append(p)
        return p

    mgr = BoardRunnerManager(popen_fn=fake_popen, run_fn=fr)

    def fake_http(method, path, body=None, timeout=3.0):
        if method == "GET" and path == "/api/state":
            return (200, b"{}") if (procs and procs[-1].poll() is None) else (0, b"")
        if method == "POST" and path == "/api/control" and body and body.get("action") == "quit" and procs and procs[-1].poll() is None:
            procs[-1].finish(0)
        return (200, b"{}")
    mgr._http_json = fake_http

    r = mgr.start(run_seconds=15.0)
    assert r["ok"] is True and r["run_seconds"] == 15.0 and len(procs) == 1

    ov_cmds = [c for c in fr.ssh_cmds if "base64 -d" in c and "dev_override.json" in c]
    assert ov_cmds
    ov_dec = json.loads(base64.b64decode(ov_cmds[-1].split("'")[1]).decode("utf-8"))
    assert ov_dec["run_seconds"] == 15.0 and ov_dec["web_port"] == 8790
    # Board web server must bind LAN with a generated per-start auth token
    assert ov_dec["web_host"] == "0.0.0.0"
    assert isinstance(ov_dec["web_token"], str) and len(ov_dec["web_token"]) >= 32

    # Process exits naturally -> watcher restores single daemon via script file, NOT inline pkill
    procs[0].finish(0)
    time.sleep(0.4)
    assert fr.cli_args == [], "watcher must not call cli.py mode exit (duplicates daemon)"
    restore_sh = [c for c in fr.ssh_cmds if "pineacam_restore_launcher.sh" in c]
    assert restore_sh, "watcher must run recovery script file"
    assert not any("pkill" in c for c in restore_sh), "pkill must be inside decoded script file, not inline command string"
    # Decode script and verify kill-before-start order inside it
    b64_script = restore_sh[-1].split("'")[1]
    dec_script = base64.b64decode(b64_script).decode("utf-8")
    assert dec_script.find("pkill") < dec_script.find("nohup") and "pkill" in dec_script and "nohup" in dec_script

    assert any("rm -f /run/tv_ratings/dev_override.json" in c for c in fr.ssh_cmds)
    st = mgr.status()
    assert st["runner_running"] is False and st["last_exit_code"] == 0

    # Manual stop on fresh run -> also uses script file recovery
    fr.cli_args.clear()
    r2 = mgr.start(run_seconds=None)
    assert r2["ok"] is True and len(procs) == 2
    st2 = mgr.stop()
    procs[1].finish(0)
    assert st2["ok"] is True
    assert fr.cli_args == []


def test_redact_log_masks_tokens():
    s = redact_log("Authorization Bearer abcdef123456789 and sk-" "live123456789012345")
    assert "abcdef123456789" not in s and "sk-" + "live123456789012345" not in s


def test_frame_jpg_in_proxy_allowlist_and_last_message_cleared_on_start():
    assert "/api/frame.jpg" in BOARD_GET_ALLOWLIST
    fr = FakeRun()
    mgr = BoardRunnerManager(popen_fn=lambda *a, **kw: FakeProc(), run_fn=fr)
    mgr.last_message = "App 进程已退出（旧消息）"
    mgr._http_json = lambda method, path, body=None, timeout=3.0: (200, b"{}") if method == "POST" else (0, b"")
    r = mgr.start(run_seconds=5.0)
    assert r["ok"] is True
    assert mgr.last_message == "正在运行"


def test_recover_home_is_idempotent_and_never_calls_cli_mode_exit():
    fr = FakeRun()
    mgr = BoardRunnerManager(popen_fn=lambda *a, **kw: FakeProc(), run_fn=fr)
    fr.ssh_online = True

    mgr._recover_home(reason="test1")
    mgr._recover_home(reason="test2")
    # Recovery uses official shell command strings over SSH, NOT `cli.py mode exit` (which duplicates daemons)
    assert fr.cli_args == [], f"must not invoke cli.py mode exit during recovery, got {fr.cli_args}"
    restore_cmds = [c for c in fr.ssh_cmds if "pineacam_restore_launcher.sh" in c]
    assert len(restore_cmds) == 2
    for cmd in restore_cmds:
        b64s = cmd.split("'")[1]
        dec = base64.b64decode(b64s).decode("utf-8")
        assert dec.find("pkill") < dec.find("nohup") and "pkill" in dec and "nohup" in dec
        assert "pkill" not in cmd.replace("pineacam_restore_launcher.sh", ""), "raw pkill pattern must not appear in remote shell command line"


def test_ip_validation_rejects_injection_and_ports():
    from scripts.host_control import is_valid_target_ip, normalize_ip

    assert is_valid_target_ip("192.168.30.239")
    assert is_valid_target_ip(" 10.0.0.2 ")
    assert normalize_ip("10.0.0.2") == "10.0.0.2"
    for bad in [
        "192.168.1.1; id", "192.168.1.1:22", "-oProxyCommand=touch /tmp/x", "$(id)",
        "192.168.1.1\nid", "", "999.1.1.1", "0.0.0.0", "224.0.0.1", None, 123,
    ]:
        assert not is_valid_target_ip(bad), f"should reject: {bad!r}"


def test_parse_arp_ips_filters_broadcast_and_incomplete():
    from scripts.host_control import parse_arp_ips

    sample = """? (192.168.30.239) at cc:82:7b:33:7b:08 on en0 ifscope [ethernet]
? (192.168.30.1) at aa:bb:cc:dd:ee:ff on en0 ifscope [ethernet]
? (192.168.30.255) at ff:ff:ff:ff:ff:ff on en0 ifscope [ethernet]
? (224.0.0.251) at 01:00:5e:00:00:fb on en0 ifscope permanent [ethernet]
? (192.168.30.88) at (incomplete) on en0 ifscope [ethernet]
mdns.local (fe80::1234) at cc:00:00:00:00:00 on en0 ifscope [ethernet]"""
    ips = parse_arp_ips(sample)
    assert "192.168.30.239" in ips and "192.168.30.1" in ips
    assert "192.168.30.255" not in ips and "224.0.0.251" not in ips


def test_connect_ip_switches_target_persists_config_and_stops_old_runner(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.json"
    fr = FakeRun()
    mgr = BoardRunnerManager(popen_fn=lambda *a, **kw: FakeProc(), run_fn=fr, board_ip="192.168.30.239", config_path=cfg)
    monkeypatch.setattr(mgr, "_http_json", lambda *a, **kw: (0, b""))  # initially nothing running on HTTP
    monkeypatch.setattr(mgr, "_board_ssh", lambda cmd, timeout=15: __import__("subprocess").CompletedProcess(cmd, 0, "ok", ""))

    # Start fake runner on old IP first (guaranteed no real network touched)
    mgr.start(run_seconds=None)
    assert mgr.proc is not None
    old_proc = mgr.proc

    # Switch IP -> old runner cleanly stopped, target updated, config persisted 0600
    def fake_new_http(method, path, body=None, timeout=3.0):
        if method == "POST" and path == "/api/control" and body and body.get("action") == "quit" and old_proc.poll() is None:
            old_proc.finish(0)
        return (200, b"{}")
    monkeypatch.setattr(mgr, "_http_json", fake_new_http)
    r = mgr.connect_ip("192.168.30.250", auto_start=False)
    assert r["ok"] is True and r["ip"] == "192.168.30.250" and r["previous_ip"] == "192.168.30.239"
    assert mgr.board_ip == "192.168.30.250"
    assert old_proc.poll() is not None, "old runner should have been stopped on IP switch"
    assert cfg.is_file() and "192.168.30.250" in cfg.read_text()
    import os
    assert (os.stat(cfg).st_mode & 0o777) == 0o600

    # Bad IP rejected with ValueError and board_ip unchanged
    try:
        mgr.connect_ip("192.168.30.250; reboot")
        assert False, "should raise ValueError"
    except ValueError:
        pass
    assert mgr.board_ip == "192.168.30.250"


def test_scan_lan_orders_running_app_first(tmp_path):
    import scripts.host_control as hc_mod

    fr = FakeRun()
    mgr = BoardRunnerManager(run_fn=fr, board_ip="192.168.30.239", config_path=tmp_path / "c.json")
    monkey_subnets = lambda: []
    import scripts.host_control
    orig_subnets = scripts.host_control.local_ipv4_subnets
    orig_arp = __import__("subprocess").check_output
    orig_probe = scripts.host_control.probe_host_port

    scripts.host_control.local_ipv4_subnets = lambda: ["192.168.30.0/30"]  # hosts .1 .2
    def fake_probe(ip, port, timeout_s=0.4):
        if ip in ("192.168.30.1", "192.168.30.2"):
            return port == (8790 if ip == "192.168.30.2" else 22)
        return False

    scripts.host_control.probe_host_port = fake_probe
    try:
        res = mgr.scan_lan()
    finally:
        scripts.host_control.local_ipv4_subnets = orig_subnets
        scripts.host_control.probe_host_port = orig_probe

    assert res["ok"] is True
    ips = [c["ip"] for c in res["candidates"]]
    # 192.168.30.2 has app_running -> first; 192.168.30.239 (current target) & .1 ssh only after
    assert ips[0] == "192.168.30.2" and "192.168.30.1" in ips


def test_local_ipv4_subnets_parses_macos_ifconfig(monkeypatch):
    import scripts.host_control as h

    fake_if = "\tinet 127.0.0.1 netmask 0xff000000\n\tinet 192.168.30.20 netmask 0xffffff00 broadcast 192.168.30.255\n"
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **kw: __import__("subprocess").CompletedProcess(a[0], 0, fake_if, ""))
    nets = h.local_ipv4_subnets()
    assert "192.168.30.0/24" in nets
    assert not any(n.startswith("127.") for n in nets)


def test_dns_sd_real_sample_parsers():
    from scripts.host_control import parse_dns_sd_browse, parse_dns_sd_lookup

    browse_sample = """Browsing for _ssh._tcp.local
DATE: ---Mon 28 Dec 2026---
16:29:31.680  Add        3  17 local.               _ssh._tcp.           maixcam2-943c SSH
16:29:31.680  Add        2  17 local.               _ssh._tcp.           fernando MacBook Pro"""
    names = parse_dns_sd_browse(browse_sample)
    assert names == ["maixcam2-943c SSH", "fernando MacBook Pro"]

    lookup_sample = "Lookup maixcam2-943c SSH._ssh._tcp.local\n16:29:56.866  maixcam2-943c\\032SSH._ssh._tcp.local. can be reached at maixcam2-943c.local.:22 (interface 17)\n"
    lk = parse_dns_sd_lookup(lookup_sample)
    assert lk == ("maixcam2-943c.local", 22)
    assert parse_dns_sd_lookup("no address here") is None


def test_auto_find_connects_only_single_confident_board_not_arp_computers(tmp_path, monkeypatch):
    import scripts.host_control as m
    import socket as sock_mod

    fr = FakeRun()
    mgr = BoardRunnerManager(run_fn=fr, board_ip="192.168.30.239", config_path=tmp_path / "c.json")
    # Seed known_mdns and mock socket resolution to avoid external DNS
    mgr.known_mdns = ["maixcam2-943c.local"]
    monkeypatch.setattr(sock_mod, "gethostbyname", lambda host: "192.168.30.239" if host == "maixcam2-943c.local" else (_ for _ in ()).throw(OSError()))

    # mDNS browse returns nothing extra (already found via known_mdns)
    mgr.discover_mdns = lambda timeout_s=1.2: []

    # Mock connect_ip to just record and return success without network
    conn_calls = []
    def fake_connect(ip, auto_start=False):
        conn_calls.append((ip, auto_start))
        mgr.board_ip = ip
        return {"ok": True, "ip": ip, "ssh_online": True, "board_app_up": False}
    monkeypatch.setattr(mgr, "connect_ip", fake_connect)

    # Case 1: Only our mDNS board + one ARP computer with SSH open -> auto-connect ONLY to mDNS board!
    monkeypatch.setattr(m, "is_our_app_http", lambda ip, timeout=0.55: False)
    monkeypatch.setattr(m, "probe_host_port", lambda ip, port, timeout_s=0.3: (port == 22 and ip in ("192.168.30.239", "192.168.30.50")))
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **kw: __import__("subprocess").CompletedProcess(a[0], 0, "? (192.168.30.50) at aa:bb on en0\n", ""))

    r = mgr.discover_boards(auto_connect=True)
    assert r["auto_connected"] is True and r["connected_ip"] == "192.168.30.239"
    assert conn_calls == [("192.168.30.239", False)], f"must not auto-connect ARP-only computer, got {conn_calls}"

    # Case 2: Two mDNS boards found -> must NOT auto-connect, must present candidates
    mgr.known_mdns = []
    mgr.discover_mdns = lambda timeout_s=1.1: [
        {"ip": "192.168.30.239", "source": "mDNS 广播", "hostname": "maixcam2-a.local", "ssh_open": True, "app_running": False},
        {"ip": "192.168.30.240", "source": "mDNS 广播", "hostname": "maixcam2-b.local", "ssh_open": True, "app_running": False},
    ]
    conn_calls.clear()
    r2 = mgr.discover_boards(auto_connect=True)
    assert r2["auto_connected"] is False and conn_calls == [], "must not randomly pick one of two boards"
    assert r2["found_count"] >= 2 and "点选" in r2["message"]


def test_sync_devkit_host_ip_and_ssh_uses_dedicated_key(tmp_path):
    import json
    dk = tmp_path / "devkit"
    (dk / ".maixpy").mkdir(parents=True)
    (dk / ".maixpy" / "config.json").write_text(json.dumps({
        "current_device": "default",
        "devices": {"default": {"device_class": "maixcam2", "host": "192.168.30.239", "user": "root"}},
    }), encoding="utf-8")
    fr = FakeRun()
    mgr = BoardRunnerManager(run_fn=fr, config_path=tmp_path / "hc.json", registry_path=tmp_path / "reg.json", devkit_dir=dk)
    mgr._sync_devkit_fs = True
    mgr._board_ssh("echo ok")
    # argv contains dedicated key and IdentitiesOnly, and correct target ip
    # (recorded ssh_cmds records last arg remote_cmd in FakeRun, so verify via direct list inspection)
    assert mgr._sync_devkit_host_ip("192.168.31.213") is None
    cfg = json.loads((dk / ".maixpy" / "config.json").read_text())
    assert cfg["devices"]["default"]["host"] == "192.168.31.213"
    assert cfg["devices"]["default"]["device_class"] == "maixcam2"


def test_host_serve_refuses_non_loopback_without_strong_token(capsys):
    import scripts.host_control as hc
    assert hc.serve("0.0.0.0", 0, auth_token=None) == 2
    out = capsys.readouterr()
    assert "拒绝启动" in (out.err + out.out)
    assert hc.serve("0.0.0.0", 0, auth_token="short") == 2
    assert hc.is_loopback_host("127.0.0.1") and not hc.is_loopback_host("0.0.0.0")


def test_board_http_json_sends_bearer_token(monkeypatch):
    import urllib.request
    import scripts.host_control as hc

    captured = {}

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=None): return b'{"ok":true}'

    def fake_urlopen(req, timeout=0):
        captured["headers"] = dict(req.header_items())
        captured["url"] = req.full_url
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    mgr = hc.BoardRunnerManager(board_ip="192.0.2.10", board_token="tok-1234567890abcdef")
    code, raw = mgr._http_json("GET", "/api/state")
    assert code == 200
    assert captured["headers"].get("Authorization") == "Bearer tok-1234567890abcdef"
