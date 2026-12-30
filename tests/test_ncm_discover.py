from __future__ import annotations

import http.server
import json
import socket
import threading

import pytest

from scripts import ncm_discover as nd


FAKE_IFCONFIG_PORTS = """Hardware Port: Wi-Fi
Device: en0
Ethernet Address: aa:bb:cc:00:00:01

Hardware Port: USB 10/100/1000 LAN
Device: en7
Ethernet Address: aa:bb:cc:00:00:02

Hardware Port: iPhone USB
Device: en8
Ethernet Address: aa:bb:cc:00:00:03
"""


def _mock_mac_run(argv, timeout_s=3.0):
    cmd = argv[0]
    if cmd == "networksetup" and argv[1] == "-listallhardwareports":
        return 0, FAKE_IFCONFIG_PORTS
    if cmd == "ifconfig" and argv[1] == "-l":
        return 0, "lo0 en0 en7 en8 utun0\n"
    if cmd == "ipconfig" and argv[1] == "getifaddr":
        dev = argv[2]
        if dev == "en7":
            return 0, "10.131.167.100\n"
        if dev == "en0":
            return 0, "192.168.30.20\n"  # Wi-Fi IP must NEVER be turned into LAN scan target
        return 1, ""
    if cmd == "ifconfig":
        dev = argv[1]
        if dev == "en7":
            return 0, "en7: flags=... inet 10.131.167.100 netmask 0xffffff00\n"
        if dev == "en0":
            return 0, "en0: flags=... inet 192.168.30.20 netmask 0xffffff00\n"
        return 0, ""
    if cmd == "arp":
        return 0, "? (169.254.10.22) at de:ad:be:ef:00:01 on en7 ifscope [ethernet]\n"
    return 1, ""


def test_candidate_discovery_only_targets_usb_interfaces_never_wifi_lan():
    cands = nd.discover_candidate_ips(run=_mock_mac_run, system_name="Darwin")
    assert "10.131.167.1" in cands  # official .1 peer rule from USB interface 10.131.167.100
    assert "169.254.10.22" in cands  # link-local neighbor on USB interface
    assert "192.168.30.1" not in cands  # Wi-Fi gateway must NOT be probed!
    assert "192.168.30.20" not in cands
    # Explicit --ip is honored (validated IP literal)
    cands2 = nd.discover_candidate_ips(run=_mock_mac_run, system_name="Darwin", extra_ips=["10.55.1.1", "bad-ip"])
    assert "10.55.1.1" in cands2 and "bad-ip" not in cands2


def test_peer_octet_one_private_and_rejects_public():
    assert nd.peer_octet_one("10.131.167.100") == "10.131.167.1"
    assert nd.peer_octet_one("192.168.7.99") == "192.168.7.1"
    assert nd.peer_octet_one("8.8.8.8") is None
    assert nd.peer_octet_one("not-ip") is None


class _StubSSHServer:
    def __init__(self, banner: bytes):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.banner = banner
        self.stop_flag = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_flag.is_set():
            try:
                self.sock.settimeout(0.3)
                conn, _ = self.sock.accept()
            except Exception:
                continue
            try:
                conn.sendall(self.banner)
            except Exception:
                pass
            finally:
                conn.close()

    def close(self):
        self.stop_flag.set()
        self.sock.close()


class _StubHealthHandler(http.server.BaseHTTPRequestHandler):
    service_name = "tv_ratings"
    auth_required = True

    def do_GET(self):
        if self.path == "/api/health":
            body = json.dumps({"ok": True, "service": self.service_name, "auth_required": self.auth_required}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def test_probe_real_local_sockets_and_never_misidentifies_other_services():
    ssh = _StubSSHServer(b"SSH-2.0-OpenSSH_9.9\r\n")
    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHealthHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            web_port = srv.server_address[1]
            good = nd.probe_candidate("127.0.0.1", ssh_port=ssh.port, web_port=web_port, timeout_s=1.5)
            assert good["found"] and good["ssh_ok"] and good["web_ok"] and good["web_auth_required"] is True
            assert good["ssh_banner"].startswith("SSH-2.0-")

            # Non-SSH banner port must not be reported as SSH
            http_bad = _StubSSHServer(b"HTTP/1.1 400 Bad Request\r\n")
            try:
                bad = nd.probe_candidate("127.0.0.1", ssh_port=http_bad.port, web_port=web_port, timeout_s=1.0)
                assert bad["ssh_ok"] is False
            finally:
                http_bad.close()

            # Non-tv_ratings HTTP service must NOT be misidentified as our board
            _StubHealthHandler.service_name = "some_other_service"
            other = nd.probe_candidate("127.0.0.1", ssh_port=ssh.port, web_port=web_port, timeout_s=1.0)
            assert other["web_ok"] is False and other["web_auth_required"] is None
            # SSH still verifies our board is present even when web not publicly bound
            assert other["found"] is True and other["ssh_ok"] is True
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        ssh.close()


def test_run_discovery_uses_probe_fn_and_builds_ssh_tunnel_instructions():
    calls: list[str] = []

    def fake_probe(ip, **kw):
        calls.append(ip)
        if ip == "10.131.167.1":
            return {"ip": ip, "found": True, "ssh_ok": True, "web_ok": False, "web_auth_required": None}
        return {"ip": ip, "found": False, "ssh_ok": False, "web_ok": False}

    rep = nd.run_discovery(
        extra_ips=[],
        run=_mock_mac_run,
        system_name="Darwin",
        probe_fn=fake_probe,
        local_forward_port=18888,
    )
    assert rep["ok"] is True and rep["best"]["ip"] == "10.131.167.1"
    # Only USB-derived IPs were passed to probe_fn (Wi-Fi 192.168.30.x never probed)
    assert "10.131.167.1" in calls and all(not x.startswith("192.168.30.") for x in calls)
    joined = "\n".join(rep["next_steps"])
    assert "ssh -N -L 18888:127.0.0.1:8790 root@10.131.167.1" in joined


def test_cli_exit_codes_json(capsys):
    rc_ok = nd.main(["--json", "--ip", "127.0.0.1", "--ssh-port", "1", "--web-port", "1", "--timeout", "0.2"])
    # Port 1 is closed on localhost -> should exit 2 (not found) cleanly with JSON output
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert rc_ok == 2 and parsed["ok"] is False and "next_steps" in parsed
