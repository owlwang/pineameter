from __future__ import annotations

import json
from pathlib import Path

import pytest

from board.src.vlm_client import (
    VlmClient,
    VlmSchemaError,
    extract_json_object,
    parse_vlm_content,
)

FIX = Path(__file__).parent / "fixtures"
CASES = {c["name"]: c for c in json.loads((FIX / "vlm_samples.json").read_text(encoding="utf-8"))}


def test_extract_and_parse_clean_and_fenced():
    r1 = parse_vlm_content(CASES["clean_json"]["content"], allowed_ids=["V1"])
    assert r1.items["V1"].gaze_target == "tv"
    assert r1.coerced_fields == 0

    r2 = parse_vlm_content(CASES["fenced_with_brace_inside_string"]["content"], allowed_ids=["V1"])
    assert r2.items["V1"].gaze_target == "phone"
    assert r2.items["V1"].expression == "happy"


def test_hallucinated_ids_dropped_and_invalid_enums_coerced():
    r = parse_vlm_content(CASES["hallucinated_and_invalid_fields"]["content"], allowed_ids=["V1"], id_map={"V1": "track:1"})
    assert r.dropped_ids == ["V9"]
    assert "track:1" in r.items
    item = r.items["track:1"]
    assert item.gaze_target == "unclear"
    assert item.posture == "unclear"
    assert item.activity == "other"
    assert item.expression == "unclear"
    assert item.confidence == 0.5  # boolean True rejected as non-numeric
    assert r.coerced_fields == 5


def test_duplicate_id_keeps_higher_confidence():
    r = parse_vlm_content(CASES["duplicate_id_keeps_higher_conf"]["content"], allowed_ids=["V1"])
    assert r.items["V1"].gaze_target == "away"
    assert r.items["V1"].confidence == 0.85


def test_invalid_text_raises_clean_schema_error():
    with pytest.raises(VlmSchemaError):
        extract_json_object("抱歉，我没办法分析这张图片。")
    with pytest.raises(VlmSchemaError):
        parse_vlm_content('{"wrong_root": 123}', allowed_ids=["V1"])


def test_vlm_client_builds_openai_payload_and_parses_content():
    captured = {}
    tiny_jpg = b"\xff\xd8\xff\xdbFAKE_JPEG_BYTES\xff\xd9"

    def fake_transport(url, body, headers, timeout):
        captured["url"] = url
        captured["payload"] = json.loads(body.decode("utf-8"))
        captured["auth"] = headers.get("Authorization", "")
        return 200, json.dumps(
            {"choices": [{"message": {"content": CASES["clean_json"]["content"]}}], "usage": {"prompt_tokens": 120, "completion_tokens": 40}}
        ).encode("utf-8")

    client = VlmClient(
        base_url="https://api.modelbest.cn/v1",
        model="MiniCPM-V-4.7-1B",
        api_key="personal_test_key",
        transport=fake_transport,
    )
    content, meta = client.verify_audience(tiny_jpg, "PROMPT_TEXT")
    p = captured["payload"]
    assert captured["url"] == "https://api.modelbest.cn/v1/chat/completions"
    assert captured["auth"] == "Bearer personal_test_key"
    assert p["model"] == "MiniCPM-V-4.7-1B" and p["stream"] is False
    assert p["chat_template_kwargs"] == {"enable_thinking": False}
    assert p["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "PROMPT_TEXT" in p["messages"][0]["content"][0]["text"]
    assert meta["tokens_in"] == 120 and meta["latency_ms"] >= 0
    parsed = parse_vlm_content(content, allowed_ids=["V1"])
    assert parsed.items["V1"].gaze_target == "tv"


def test_vlm_client_rejects_non_jpeg_and_auth_error_maps_cleanly():
    client = VlmClient(base_url="https://api.modelbest.cn/v1", model="m", api_key="k", transport=lambda *a: (401, b""))
    with pytest.raises(Exception):
        client.verify_audience(b"notjpeg", "p")
    tiny_jpg = b"\xff\xd8abc\xff\xd9"
    with pytest.raises(Exception) as ei:
        client.verify_audience(tiny_jpg, "p")
    assert "401" in str(ei.value)


def test_zero_width_char_in_key_and_mapping_form():
    from board.src.vlm_client import parse_vlm_content

    # Zero-width space hidden inside the "viewers" key name (observed in real 1B output)
    dirty = '{"view\u200bers":[{"id":"V1","gaze_target":"tv","posture":"sitting","expression":"neutral","confidence":0.9}]}'
    res = parse_vlm_content(dirty, allowed_ids=["V1"])
    assert "V1" in res.items and res.items["V1"].gaze_target == "tv"

    # Mapping form {"viewers": {"V1": {...}}}
    as_map = '{"viewers":{"V1":{"gaze_target":"phone","posture":"lying","confidence":0.8}}}'
    res2 = parse_vlm_content(as_map, allowed_ids=["V1"])
    assert res2.items["V1"].gaze_target == "phone" and res2.items["V1"].posture == "lying"


def test_missing_final_root_brace_repaired_and_id_normalized():
    from board.src.vlm_client import parse_vlm_content

    # Exact failure pattern from real MiniCPM-V-4.7-1B: missing final root '}'
    raw = '{"viewers":[{"id":"1","gaze_target":"tv","posture":"sitting","activity":"using_phone","expression":"unclear","confidence":0.7}]'
    res = parse_vlm_content(raw, allowed_ids=["V1"])
    assert "V1" in res.items
    assert res.items["V1"].gaze_target == "tv"
    assert res.items["V1"].activity == "using_phone"

    # Integer id 2 normalized to V2 only because V2 is allowed
    res2 = parse_vlm_content('{"viewers":[{"id":2,"gaze_target":"tv"}]}', allowed_ids=["V2"])
    assert "V2" in res2.items

    # Hallucinated id must still be dropped even with repair
    res3 = parse_vlm_content('{"viewers":[{"id":"9","gaze_target":"tv"}]}', allowed_ids=["V1"])
    assert len(res3.items) == 0 and "9" in res3.dropped_ids


def test_typographic_quotes_and_fullwidth_colon_fallback_only_when_needed():
    from board.src.vlm_client import parse_vlm_content

    # Exact observed malformed output with fullwidth right quote and fullwidth colon
    raw = '{"viewers”：[]}'
    res = parse_vlm_content(raw, allowed_ids=["V1"])
    assert res.items == {}  # valid empty viewers list, no crash

    # Curly quotes inside a normal JSON string value must NOT break first-pass strict parsing
    # (key value not used for enums but parser should still parse valid JSON as-is)
    raw2 = '{"viewers":[{"id":"V1","gaze_target":"tv","posture":"sitting","expression":"neutral","confidence":0.8}]}'
    assert parse_vlm_content(raw2, allowed_ids=["V1"]).items["V1"].gaze_target == "tv"
