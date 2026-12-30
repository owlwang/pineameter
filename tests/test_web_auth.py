from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from board.src.app_main import EmbeddedWebServer, is_loopback_host, resolve_web_auth_token


def _req(url: str, method: str = "GET", data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_loopback_helper():
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("::1")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("192.168.1.20")


def test_resolve_web_auth_token_precedence(monkeypatch, tmp_path):
    settings = {"toolsd": {"auth_token": "settings-token-123456"}}
    assert resolve_web_auth_token(settings, "explicit-token-123456") == "explicit-token-123456"
    assert resolve_web_auth_token(settings, None) == "settings-token-123456"
    monkeypatch.delenv("PINEAMETER_WEB_TOKEN", raising=False)
    monkeypatch.delenv("TV_RATINGS_WEB_TOKEN", raising=False)
    assert resolve_web_auth_token({}, None) == ""
    monkeypatch.setenv("PINEAMETER_WEB_TOKEN", "env-token-123456")
    assert resolve_web_auth_token({}, None) == "env-token-123456"


def test_non_loopback_bind_requires_strong_token():
    srv = EmbeddedWebServer("0.0.0.0", 0, lambda: {"ok": True})
    with pytest.raises(RuntimeError, match="访问令牌"):
        srv.start()
    srv2 = EmbeddedWebServer("0.0.0.0", 0, lambda: {"ok": True}, auth_token="short")
    with pytest.raises(RuntimeError, match="至少 16"):
        srv2.start()


def test_embedded_web_auth_flow():
    token = "unit-test-token-0123456789"
    srv = EmbeddedWebServer(
        "127.0.0.1",
        0,
        lambda: {"ok": True},
        state_fn=lambda: {"state": "ok"},
        control_fn=lambda body: {"ok": True, "action": body.get("action")},
        preview_fn=lambda: b"jpg",
        raw_frame_fn=lambda: b"rawjpg",
        auth_token=token,
    )
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.actual_port}"
        # health is public so discovery works even with auth enabled
        code, body = _req(base + "/api/health")
        assert code == 200
        h = json.loads(body)
        assert h["service"] == "tv_ratings" and h["auth_required"] is True

        # protected endpoints reject missing/wrong tokens
        for path in ("/api/state", "/api/dashboard", "/api/frame.jpg", "/api/preview.jpg"):
            code, _ = _req(base + path)
            assert code == 401, path
        code, _ = _req(base + "/api/state", headers={"Authorization": "Bearer wrong-token-000000"})
        assert code == 401
        code, _ = _req(base + "/api/control", method="POST", data=b'{"action":"pause"}', headers={"Content-Type": "application/json"})
        assert code == 401
        code, _ = _req(base + "/api/agent", method="POST", data=b'{"question":"hi"}', headers={"Content-Type": "application/json"})
        assert code == 401

        # valid Bearer header / X-Auth-Token / query param succeed
        code, body = _req(base + "/api/state", headers={"Authorization": "Bearer " + token})
        assert code == 200 and json.loads(body)["state"] == "ok"
        code, body = _req(base + "/api/state", headers={"X-Auth-Token": token})
        assert code == 200
        code, body = _req(base + "/api/frame.jpg?token=" + token)
        assert code == 200 and body == b"rawjpg"
        code, body = _req(base + "/api/control", method="POST", data=b'{"action":"pause"}',
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        assert code == 200 and json.loads(body)["ok"] is True
    finally:
        srv.close()


def test_loopback_without_token_is_open_for_local_use():
    srv = EmbeddedWebServer("127.0.0.1", 0, lambda: {"ok": True}, state_fn=lambda: {"state": "local"}, auth_token="")
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.actual_port}"
        code, body = _req(base + "/api/state")
        assert code == 200 and json.loads(body)["state"] == "local"
    finally:
        srv.close()
