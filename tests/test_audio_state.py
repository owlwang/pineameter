from __future__ import annotations

import json
from pathlib import Path

from board.src.acr_client import parse_identify_response
from board.src.audio_state import (
    CreativeRegistry,
    STATE_AD,
    STATE_PROGRAM,
    STATE_SEARCHING,
    STATE_SILENT,
    ContentSegmenter,
    SegmenterConfig,
)
from board.src.config import load_default_settings

FIX = Path(__file__).parent / "fixtures"


def _out(name: str):
    return parse_identify_response(json.loads((FIX / name).read_text(encoding="utf-8")))


def _registry() -> CreativeRegistry:
    return CreativeRegistry(
        [
            {"acrid": "ad_acrid_001", "creative_id": "ad_brandA_15s_v1", "kind": "ad", "brand": "品牌A", "duration_s": 15, "title": "品牌A广告"},
            {"acrid": "ad_acrid_002", "creative_id": "ad_brandB_30s_v1", "kind": "ad", "brand": "品牌B", "duration_s": 30, "title": "品牌B广告"},
            {"audio_id": "", "acrid": "other", "creative_id": "no_cid_clash"},
        ]
    )


def test_creative_registry_ignores_empty_audio_id():
    reg = CreativeRegistry([{"audio_id": "", "creative_id": "x"}, {"audio_id": "101", "creative_id": "y"}])
    from board.src.acr_client import CustomFileMatch
    m = CustomFileMatch(acrid="", audio_id="", title="", bucket_id="", score=None)
    assert reg.lookup(m) is None


def test_channel_sticky_two_hit_switch_and_ambiguity():
    seg = ContentSegmenter(SegmenterConfig(), registry=_registry())
    seg.on_lcd_result(now_wall_ms=1000, outcome=_out("acr_lcd_hit.json"))
    assert seg.channel_id == "ch_acrid_A"
    assert seg.channel_ambiguous is False

    only_b = _out("acr_lcd_streams_alias.json")  # only chB (score 91)
    seg.on_lcd_result(now_wall_ms=2000, outcome=only_b)
    assert seg.channel_id == "ch_acrid_A"  # single conflicting hit does NOT switch

    # ChA returns -> pending reset
    seg.on_lcd_result(now_wall_ms=2500, outcome=_out("acr_lcd_hit.json"))
    seg.on_lcd_result(now_wall_ms=3000, outcome=only_b)
    assert seg.channel_id == "ch_acrid_A"
    seg.on_lcd_result(now_wall_ms=4000, outcome=only_b)
    assert seg.channel_id == "ch_acrid_B"  # 2 consecutive hits -> switched
    seg.pop_closed_segments()  # clear

    # Ambiguity with never-locked channel leaves channel_id None rather than arbitrary pick
    seg2 = ContentSegmenter(SegmenterConfig(), registry=_registry())
    seg2.on_lcd_result(now_wall_ms=1000, outcome=_out("acr_lcd_ambiguous.json"))
    assert seg2.channel_ambiguous is True
    assert seg2.channel_id is None


def test_ad_boundary_chaining_and_predicted_end():
    seg = ContentSegmenter(SegmenterConfig(), registry=_registry())
    seg.on_lcd_result(1000, _out("acr_lcd_hit.json"))
    # Open Ad A: sample start wall 3500, offsets -> start_est = 1500, duration 15s -> pred end = 16500
    seg.on_avr_result(now_wall_ms=11000, outcome=_out("acr_avr_hit.json"), sample_start_wall_ms=3500, sample_duration_ms=7500)
    seg.pop_closed_segments()  # clear the initial LCD program segment closed when Ad A started
    assert seg.state == STATE_AD
    snap = seg.status_snapshot()["active_segment"]
    assert snap["creative_id"] == "ad_brandA_15s_v1"
    assert snap["start_ts_ms"] == 1500
    assert snap["predicted_end_wall_ms"] == 16500

    # Re-match same Ad A -> does NOT split segment
    seg.on_avr_result(now_wall_ms=12000, outcome=_out("acr_avr_hit.json"), sample_start_wall_ms=4500, sample_duration_ms=7500)
    assert seg.pop_closed_segments() == []
    assert seg.status_snapshot()["active_segment"]["segment_id"] == snap["segment_id"]

    # Ad B starts at sample_start 16500 + 1000 - 1500 = 16000 -> Ad A closed at B's start (16000), chaining exact
    seg.on_avr_result(now_wall_ms=23000, outcome=_out("acr_avr_hit2.json"), sample_start_wall_ms=16500, sample_duration_ms=7500)
    closed = seg.pop_closed_segments()
    assert len(closed) == 1
    ad_a = closed[0]
    active_b = seg.status_snapshot()["active_segment"]
    assert ad_a["end_reason"] == "matched_next"
    assert ad_a["end_ts_ms"] == active_b["start_ts_ms"] == 16000
    assert active_b["creative_id"] == "ad_brandB_30s_v1"
    assert active_b["predicted_end_wall_ms"] == 16000 + 30000

    # Two consecutive misses at/after predicted end -> close at predicted end, open program segment
    seg.on_avr_result(now_wall_ms=46500, outcome=_out("acr_nomatch.json"), sample_start_wall_ms=39500, sample_duration_ms=7000)
    assert seg.state == STATE_AD  # 1st miss, and 46500 < pred_end(46000) + grace(3000)
    seg.on_avr_result(now_wall_ms=46600, outcome=_out("acr_nomatch.json"), sample_start_wall_ms=39600, sample_duration_ms=7000)
    closed2 = seg.pop_closed_segments()
    assert any(c["content_type"] == "ad" and c["end_reason"] == "predicted_end" and c["end_ts_ms"] == 46000 for c in closed2)


def test_silence_gate_stops_queries_and_closes_ad_without_extending():
    cfg = SegmenterConfig(silence_rms_threshold=350.0, silence_timeout_ms=4500, max_queries_per_minute=30)
    seg = ContentSegmenter(cfg, registry=_registry())
    seg.on_audio_level(rms=900.0, now_mono_ms=0, now_wall_ms=10000)
    seg.on_avr_result(now_wall_ms=10500, outcome=_out("acr_avr_hit.json"), sample_start_wall_ms=3000, sample_duration_ms=7500)
    assert seg.state == STATE_AD

    seg.on_audio_level(rms=80.0, now_mono_ms=1000, now_wall_ms=10500)  # silence begins (last audible 10000)
    seg.on_audio_level(rms=80.0, now_mono_ms=5400, now_wall_ms=14900)
    assert seg.state == STATE_AD  # 4400ms < 4500ms timeout
    seg.on_audio_level(rms=80.0, now_mono_ms=5500, now_wall_ms=15000)
    assert seg.state == STATE_SILENT
    closed = seg.pop_closed_segments()
    ads = [c for c in closed if c["content_type"] == "ad"]
    assert len(ads) == 1 and ads[0]["end_reason"] == "silence"
    # Segment end clamped to last audible time (<= silence start + tolerance, never extended into silent seconds)
    assert ads[0]["end_ts_ms"] <= 10500

    plan = seg.tick(now_mono_ms=5600)
    assert plan.project == "none" and plan.reason == "silent_no_query"
    assert seg.queries_used_last_minute(5600) == 0

    # Sound resumes -> closes a silent interval segment and immediately forces fresh queries
    seg.on_audio_level(rms=900.0, now_mono_ms=10000, now_wall_ms=19500)
    closed2 = seg.pop_closed_segments()
    sil = [c for c in closed2 if c["content_type"] == "silent"]
    assert len(sil) == 1 and sil[0]["end_reason"] == "audio_resumed"
    p2 = seg.tick(now_mono_ms=10000)
    assert p2.project in ("avr", "lcd", "both") and p2.reason == "force_after_silence"


def test_query_rate_limit_never_exceeds_max_per_minute():
    cfg = SegmenterConfig(max_queries_per_minute=3, avr_search_interval_ms=1000, lcd_steady_interval_ms=1000, lcd_change_interval_ms=1000)
    seg = ContentSegmenter(cfg, registry=_registry())
    # Lock channel first via LCD so subsequent scheduler wants both types on 1s intervals
    seg.on_lcd_result(1000, _out("acr_lcd_hit.json"))
    seg._last_lcd_mono = 0  # simulate due timers for clean quota test
    seg._last_avr_mono = 0

    for t in range(0, 60000, 100):  # hammer tick every 100ms for 60s
        plan = seg.tick(now_mono_ms=t, novelty=(t % 200 == 0))
        _ = plan
    used_at_59900 = seg.queries_used_last_minute(59900)
    assert used_at_59900 <= 3

    # After window slides past 60s, quota replenishes and never exceeds cap
    for t in range(61000, 62000, 50):
        seg.tick(now_mono_ms=t, novelty=True)
    assert seg.queries_used_last_minute(62000) <= 3
