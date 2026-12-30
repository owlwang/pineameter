from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
from pathlib import Path
import wave

import pytest

from board.src.acr_client import (
    AcrIdentifyClient,
    CustomFileMatch,
    build_identify_fields,
    build_signature,
    downsample_48k_to_16k,
    encode_multipart,
    parse_identify_response,
    pcm_to_wav_bytes,
)
from board.src.http_util import HttpStatusError

FIX = Path(__file__).parent / "fixtures"


def test_hmac_signature_matches_precomputed_vector():
    sig = build_signature("my_access_key", "my_access_secret", "audio", 1700000000)
    assert sig == "irNCGbn6nK9yf/ZS3hEmTQX3X2o="


def test_wav_bytes_and_multipart_are_well_formed():
    pcm = b"\x01\x00\x02\x00" * 1600  # 3200 samples at 16k = 0.2s
    wav = pcm_to_wav_bytes(pcm, sample_rate=16000)
    with wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 3200
        assert wf.readframes(3200) == pcm

    fields = build_identify_fields("ak", "sk", len(wav), data_type="audio", timestamp=1700000000)
    body, ctype = encode_multipart(fields, file_bytes=wav, boundary="TESTBOUNDARY")
    assert ctype == "multipart/form-data; boundary=TESTBOUNDARY"
    assert body.count(b"--TESTBOUNDARY") == len(fields) + 2
    assert wav in body
    assert b'name="sample_bytes"\r\n\r\n' + str(len(wav)).encode() in body


def test_parse_custom_file_hit_and_ad_start_formula():
    data = json.loads((FIX / "acr_avr_hit.json").read_text())
    out = parse_identify_response(data, http_status=200)
    assert out.ok and out.status_code == 0
    assert len(out.custom_files) == 1
    m = out.custom_files[0]
    assert m.acrid == "ad_acrid_001"
    # sample_start = 3500, sample_begin=500, db_begin=2500 -> start = 3500+500-2500 = 1500
    est, method = m.estimate_start_wall_ms(sample_start_wall_ms=3500, sample_duration_ms=7500)
    assert method == "db_sample_offsets"
    assert est == 1500

    # Fallback via play_offset_ms (10500) at sample end (3500+7500=11000) -> 11000-10500 = 500 (documented fallback)
    m2 = CustomFileMatch(acrid="a", audio_id="", title="t", bucket_id="", score=None, play_offset_ms=10500)
    est2, method2 = m2.estimate_start_wall_ms(sample_start_wall_ms=3500, sample_duration_ms=7500)
    assert method2 == "play_offset_from_sample_end"
    assert est2 == 500


def test_parse_lcd_custom_streams_and_streams_alias_and_string_timestamp():
    o1 = parse_identify_response((FIX / "acr_lcd_hit.json").read_bytes())
    assert o1.ok and len(o1.channels) == 2
    assert o1.channels[0].acrid == "ch_acrid_A"
    assert o1.channels[0].timestamps_ms == 1700000005000  # string numeric converted to int
    assert o1.channels[1].result_type == "timeshift"

    o2 = parse_identify_response((FIX / "acr_lcd_streams_alias.json").read_text())
    assert o2.ok and o2.channels[0].acrid == "ch_acrid_B" and o2.channels[0].result_type == "live"


def test_nomatch_business_code_is_clean_outcome_and_http_error_raises():
    nomatch = parse_identify_response((FIX / "acr_nomatch.json").read_bytes(), http_status=200)
    assert not nomatch.ok
    assert nomatch.status_code == 1001
    assert nomatch.channels == [] and nomatch.custom_files == []

    with pytest.raises(HttpStatusError) as ei:
        parse_identify_response(b"unauthorized", http_status=401)
    assert ei.value.code == 401


def test_downsample_48k_to_16k_length_and_dc():
    from board.src.ring_pcm import int16_to_pcm_bytes
    from array import array

    # 0.1s of 48k DC=3000 -> 4800 samples -> 1600 samples at 16k, average close to 3000
    src = int16_to_pcm_bytes(array("h", [3000] * 4800))
    out = downsample_48k_to_16k(src, use_scipy=False)
    assert len(out) == 1600 * 2
    arr = array("h")
    arr.frombytes(out)
    mid = list(arr[100:-100])  # interior after FIR transient settles
    assert sum(mid) / len(mid) == pytest.approx(3000, abs=30)


def test_acr_client_transport_injection_and_no_secret_leak():
    captured = {}

    def fake_transport(url, body, headers, timeout):
        captured["url"] = url
        captured["body"] = body
        captured["headers"] = headers
        return 200, (FIX / "acr_nomatch.json").read_bytes()

    client = AcrIdentifyClient(
        {"host": "identify-test.example.com", "access_key": "ak_test", "access_secret": "secret_value_xyz"},
        transport=fake_transport,
    )
    out = client.identify(b"\x00\x01" * 1600, timestamp=1700000000)
    assert not out.ok and out.status_code == 1001
    assert captured["url"] == "https://identify-test.example.com/v1/identify"
    # Secret never appears raw in multipart body (only HMAC signature base64)
    assert b"secret_value_xyz" not in captured["body"]
