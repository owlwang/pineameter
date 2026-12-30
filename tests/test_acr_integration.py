from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from board.src.app_main import RuntimeEngine, FakeVisionAdapter, FakeAudioAdapter, load_acr_lcd_credentials
from board.src.storage import Storage

ACR_ID_1 = "cccab7ed17cd28d6b6e488cfd0a5f695"
ACR_ID_2 = "11112222333344445555666677778888"

INTL_CREDS = {
    "host": "identify-lcd-test.example.com",
    "access_key": "test_ak",
    "access_secret": "test_sk",
}


def _lcd_payload(title: str, acrid: str, score: int = 100) -> bytes:
    obj = {
        "status": {"code": 0, "msg": "Success", "version": "1.0"},
        "metadata": {
            "timestamp_utc": "2026-12-29 11:29:12",
            "custom_streams": [
                {
                    "title": title,
                    "acrid": acrid,
                    "score": score,
                    "timestamp_ms": "1798543744326",
                    "result_type": "live",
                }
            ],
        },
        "result_type": 0,
    }
    return json.dumps(obj).encode("utf-8")


def _make_engine(tmp_path: Path, settings, transport, **kw):
    return RuntimeEngine(
        settings,
        vision=FakeVisionAdapter(),
        audio=FakeAudioAdapter(),
        screen=None,
        db_path=tmp_path / "test_acr.db",
        live_state_path=tmp_path / "live.json",
        busy_path=None,
        use_web=False,
        transport=transport,
        **kw,
    )


def _fill_ring_48k(engine: RuntimeEngine, seconds: float = 4.5) -> None:
    import math, struct
    sr = 48000
    n = int(sr * seconds)
    buf = bytearray(n * 2)
    for i in range(n):
        # ~180 Hz tone well inside audio band, non-silent
        v = int(6000 * math.sin(2 * math.pi * 180 * i / sr))
        struct.pack_into("<h", buf, i * 2, v)
    with engine.ring_lock:
        engine.ring.write(bytes(buf))


def test_load_acr_lcd_credentials_enforces_0600_and_format(tmp_path: Path):
    p = tmp_path / "secrets.json"
    body = {"acr_lcd": {"host": "https://identify-lcd-test.example.com/", "access_key": "ak1", "access_secret": "sk1"}}
    p.write_text(json.dumps(body), encoding="utf-8")

    os.chmod(p, 0o644)
    assert load_acr_lcd_credentials(p) is None

    os.chmod(p, 0o600)
    got = load_acr_lcd_credentials(p)
    assert got == {
        "host": "identify-lcd-test.example.com",
        "access_key": "ak1",
        "access_secret": "sk1",
    }

    link = tmp_path / "link.json"
    link.symlink_to(p)
    assert load_acr_lcd_credentials(link) is None

    p.write_text(json.dumps({"acr_lcd": {"host": "bad host with space", "access_key": "a", "access_secret": "b"}}), encoding="utf-8")
    assert load_acr_lcd_credentials(p) is None


def test_acr_disabled_when_disable_cloud_or_no_creds(tmp_path: Path, settings):
    calls = []

    def tr(*a):
        calls.append(a)
        return 200, _lcd_payload("CCTV1", ACR_ID_1)

    e1 = _make_engine(tmp_path, settings, tr, disable_cloud=True, acr_lcd_creds=INTL_CREDS)
    assert e1.lcd_enabled is False
    assert e1.acr_lcd_client is None
    assert e1._acr_step_once() is False
    assert calls == []
    assert e1._public_channel_status()["enabled"] is False

    e2 = _make_engine(tmp_path, settings, tr, disable_cloud=False, secrets_path=tmp_path / "missing.json")
    assert e2.lcd_enabled is False
    assert e2._acr_step_once() is False
    assert calls == []


def test_lcd_identifies_cctv1_into_state_seconds_and_tools(tmp_path: Path, settings):
    seen = {}

    def tr(url, body, headers, timeout):
        seen["url"] = url
        seen["body"] = body
        return 200, _lcd_payload("CCTV1", ACR_ID_1, score=100)

    eng = _make_engine(tmp_path, settings, tr, disable_cloud=False, acr_lcd_creds=INTL_CREDS)
    assert eng.lcd_enabled is True
    # Ring not warm yet -> skips cleanly
    assert eng._acr_step_once() is False

    _fill_ring_48k(eng, 4.5)
    assert eng._acr_step_once() is True
    assert seen["url"] == "https://identify-lcd-test.example.com/v1/identify"
    assert b"RIFF" in seen["body"] and b"sample" in seen["body"]
    assert b"test_sk" not in seen["body"]  # secret never in multipart body, only HMAC signature

    ch = eng._public_channel_status()
    assert ch["enabled"] is True and ch["locked"] is True
    assert ch["channel_name"] == "CCTV1"
    assert ch["channel_id"] == ACR_ID_1
    assert ch["stats"]["ok"] == 1

    c = eng._content_for_second("有声", True)
    assert c["channel_id"] == ACR_ID_1
    assert c["content_type"] == "program"
    assert c["audio_state"] == "CHANNEL_LOCKED_PROGRAM"

    if not hasattr(eng, 'audio_rms'):
        eng.audio_rms = 0.0
    st = eng._state_payload()
    assert st["channel"]["channel_name"] == "CCTV1"
    assert st["channel"]["locked"] is True
    assert "CCTV1" in st["content_note"]

    lt = eng._tool_live_status()
    assert lt["channel_name"] == "CCTV1"
    tl = eng._tool_content_timeline(10)
    assert tl["channel_now"] == "CCTV1"
    assert eng._tool_content_timeline(10)["note"]


def test_lcd_switch_requires_two_hits_and_persists_segments(tmp_path: Path, settings, monkeypatch):
    # Advance simulated wall clock by 10s per query so segment duration exceeds min_segment_ms
    # deterministically (real segmenter intentionally drops sub-threshold fragments).
    fake_wall_ms = [1_800_000_000_000]
    monkeypatch.setattr(time, "time", lambda: fake_wall_ms[0] / 1000.0)
    responses = [
        (200, _lcd_payload("CCTV1", ACR_ID_1, 100)),
        (200, _lcd_payload("CCTV2", ACR_ID_2, 99)),
        (200, _lcd_payload("CCTV2", ACR_ID_2, 98)),
    ]

    def tr(url, body, headers, timeout):
        return responses.pop(0)

    eng = _make_engine(tmp_path, settings, tr, disable_cloud=False, acr_lcd_creds=INTL_CREDS)
    eng.storage = Storage(tmp_path / "seg.db")
    try:
        _fill_ring_48k(eng, 4.5)
        fake_wall_ms[0] += 10_000
        assert eng._acr_step_once() is True
        assert eng.content_segmenter.channel_name == "CCTV1"

        # First differing candidate only arms pending counter, does not switch yet
        eng.content_segmenter._last_lcd_mono = None
        fake_wall_ms[0] += 10_000
        assert eng._acr_step_once() is True
        assert eng.content_segmenter.channel_name == "CCTV1"

        # Second consecutive hit switches and closes CCTV1 segment
        eng.content_segmenter._last_lcd_mono = None
        fake_wall_ms[0] += 10_000
        assert eng._acr_step_once() is True
        assert eng.content_segmenter.channel_name == "CCTV2"
        assert eng.content_segmenter.channel_id == ACR_ID_2

        eng._flush_acr_segments(time.monotonic() + 30.0)
        rows = eng.storage._conn.execute(
            "SELECT channel_id, end_ts_ms, end_reason FROM playback_segments ORDER BY start_ts_ms"
        ).fetchall()
        assert len(rows) >= 2
        closed_cctv1 = [r for r in rows if r[0] == ACR_ID_1 and r[1] is not None]
        open_cctv2 = [r for r in rows if r[0] == ACR_ID_2 and r[1] is None]
        assert closed_cctv1 and closed_cctv1[0][2] == "channel_switch"
        assert open_cctv2
    finally:
        eng.storage.close()
        eng.storage = None


def test_lcd_no_result_and_network_error_keep_engine_healthy(tmp_path: Path, settings):
    mode = {"kind": "nomatch"}

    def tr(url, body, headers, timeout):
        if mode["kind"] == "nomatch":
            return 200, b'{"status":{"code":1001,"msg":"No result","version":"1.0"}}'
        if mode["kind"] == "silence2004":
            return 200, json.dumps({"status": {"code": 2004, "msg": "no fingerprint"}}).encode()
        raise TimeoutError("simulated cross-border timeout")

    eng = _make_engine(tmp_path, settings, tr, disable_cloud=False, acr_lcd_creds=INTL_CREDS)
    _fill_ring_48k(eng, 4.5)

    assert eng._acr_step_once() is True
    ch = eng._public_channel_status()
    assert ch["locked"] is False
    assert ch["stats"]["no_match"] == 1
    assert ch["stats"]["errors"] == 0

    mode["kind"] = "silence2004"
    eng.content_segmenter._last_lcd_mono = None
    # Add branch for 2004 in transport
    assert eng._acr_step_once() is True
    st_2004 = eng._public_channel_status()["stats"]
    assert st_2004["no_match"] == 2 and st_2004["errors"] == 0

    mode["kind"] = "timeout"
    eng.content_segmenter._last_lcd_mono = None
    # ACR client uses its own timeout to urllib, fake transport raising TimeoutError may surface via client transport
    # AcrIdentifyClient calls self._transport directly (no wrapper swallowing), so worker catches it:
    assert eng._acr_step_once() is True
    assert eng._public_channel_status()["stats"]["errors"] == 1
    # Offline/unconfigured payload shape still intact
    if not hasattr(eng, "audio_rms"):
        eng.audio_rms = 0.0
    assert eng._state_payload()["channel"]["enabled"] is True
