from __future__ import annotations

import pytest

from board.src.fusion import (
    FusionConfig,
    FusionEngine,
    GeometrySample,
    VlmRecord,
    compute_ad_report,
)


def _row(ts: int, vk: str, present=True, gaze="tv", posture="sitting", expr="neutral", conf=0.9, src="vlm", activity="watching_tv", loose=None, audio_state="AD_CONFIRMED"):
    if loose is None:
        loose = gaze in ("tv", "tv_estimated")
    return {
        "ts_sec": ts,
        "viewer_key": vk,
        "present": present,
        "posture": posture,
        "facing_tv": bool(present and gaze == "tv"),
        "facing_tv_loose": bool(present and loose),
        "gaze_target": gaze,
        "activity": activity,
        "expression": expr,
        "confidence": conf,
        "evidence_source": src,
        "audio_state": audio_state,
    }


def test_engine_phone_overrides_geometry_and_hysteresis_blink():
    eng = FusionEngine(FusionConfig(non_tv_hysteresis_bins=2, gaze_ttl_ms=3500))
    content = {"channel_id": "ch1", "content_type": "ad", "creative_id": "ad1", "audio_state": "AD_CONFIRMED"}

    # Second 100: VLM phone 1 bin between TV -> hysteresis keeps it from committing immediately
    eng.ingest_geometry(100, [GeometrySample("V1", present=True, posture="sitting", head_toward_tv=True)])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=100_400, gaze_target="tv", posture="sitting", expression="neutral", confidence=0.9)])
    rows100 = eng.close_second(100, content)
    assert rows100[0]["gaze_target"] == "tv"

    # 1-bin phone blink at 101 -> pending only, stable stays tv (not counted as phone distraction)
    eng.ingest_geometry(101, [GeometrySample("V1", present=True, posture="sitting", head_toward_tv=True)])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=101_400, gaze_target="phone", posture="sitting", activity="using_phone", expression="neutral", confidence=0.9)])
    rows101 = eng.close_second(101, content)
    assert rows101[0]["gaze_target"] == "tv"

    # Sustained phone at 102 and 103 -> commits on 103 even though head still faces camera
    for ts in (102, 103):
        eng.ingest_geometry(ts, [GeometrySample("V1", present=True, posture="sitting", head_toward_tv=True)])
        eng.ingest_vlm([VlmRecord("V1", target_mono_ms=ts * 1000 + 400, gaze_target="phone", posture="sitting", activity="using_phone", expression="neutral", confidence=0.9)])
    r102 = eng.close_second(102, content)[0]
    r103 = eng.close_second(103, content)[0]
    # r102 has consecutive phone evidence at 101 and 102 (2 bins) -> commits phone at 102 despite head facing camera
    assert r102["gaze_target"] == "phone" and r102["facing_tv"] is False
    assert r103["gaze_target"] == "phone" and r103["facing_tv"] is False


def test_engine_stale_vlm_and_low_confidence_posture():
    cfg = FusionConfig(gaze_ttl_ms=3500, posture_ttl_ms=3000, min_vlm_confidence=0.6)
    eng = FusionEngine(cfg)
    content = {"channel_id": "ch1", "content_type": "program", "creative_id": None, "audio_state": "CHANNEL_LOCKED_PROGRAM"}
    eng.ingest_geometry(200, [GeometrySample("V1", present=True, posture="standing", head_toward_tv=True)])
    # VLM posture low conf lying -> ignored, uses standing
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=200_400, gaze_target="tv", posture="lying", confidence=0.3)])
    r200 = eng.close_second(200, content)[0]
    assert r200["posture"] == "standing"

    # Stale VLM (age 5000ms at center 210_500 > gaze TTL 3500ms and posture TTL 3000ms, but inside 7s lookback window)
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=205_500, gaze_target="phone", posture="lying", confidence=0.95)])
    eng.ingest_geometry(210, [GeometrySample("V1", present=True, posture="sitting", head_toward_tv=True)])
    r210 = eng.close_second(210, content)[0]
    assert r210["gaze_target"] == "tv_estimated"
    assert r210["facing_tv"] is False and r210["facing_tv_loose"] is True
    assert r210["posture"] == "sitting"  # old VLM posture beyond posture TTL not used

def test_engine_backfill_updates_bins_and_preserves_provisional_flags():
    eng = FusionEngine(FusionConfig())
    content = {"channel_id": "ch1", "content_type": "program", "creative_id": None, "audio_state": "CHANNEL_LOCKED_PROGRAM"}
    for ts in (300, 301, 302):
        eng.ingest_geometry(ts, [GeometrySample("V1", present=True, posture="sitting", head_toward_tv=False)])
    for ts in (300, 301, 302):
        eng.close_second(ts, content)
    before = {(r["ts_sec"]): r for r in eng.collect_rows()}
    assert all(before[ts]["gaze_target"] == "unclear" for ts in (300, 301, 302))  # precondition before late VLM
    eng.mark_sealed_up_to(302)  # 300, 301 sealed (provisional=False); 302 still True

    # Late VLM arrives for 300_400 and 301_400: at bin 302 center (302_500), the 301_400 record
    # is still fresh (age 1.1s <= 3.5s TTL), so 302 also correctly becomes tv via TTL replay.
    eng.ingest_vlm([
        VlmRecord("V1", target_mono_ms=300_400, gaze_target="tv", posture="sitting", confidence=0.9),
        VlmRecord("V1", target_mono_ms=301_400, gaze_target="tv", posture="sitting", confidence=0.9),
    ])
    rows = {(r["ts_sec"]): r for r in eng.collect_rows()}
    assert rows[300]["gaze_target"] == "tv" and rows[300]["provisional"] is False
    assert rows[301]["gaze_target"] == "tv" and rows[301]["provisional"] is False
    assert rows[302]["gaze_target"] == "tv" and rows[302]["provisional"] is True


def test_compute_ad_report_hand_calculated_numbers():
    start_ms = 1_000_000
    end_ms = 1_015_000  # 15s
    seg = {"start_ts_ms": start_ms, "end_ts_ms": end_ms, "creative_id": "adA", "title": "广告A", "brand": "品牌A", "channel_id": "chA"}

    rows = []
    baseline = []
    for ts in range(995, 1000):
        baseline.append(_row(ts, "V1", expr="neutral"))

    for ts in range(1000, 1015):
        # V1: present all 15s; tv for 12s (1000..1009, 1013..1014), phone for 3s (1010..1012)
        v1_phone = 1010 <= ts <= 1012
        rows.append(_row(
            ts, "V1",
            present=True,
            gaze="phone" if v1_phone else "tv",
            activity="using_phone" if v1_phone else "watching_tv",
            expr="happy" if ts in (1005, 1006) else "neutral",
            conf=0.9 if ts in (1005, 1006) else 0.85,
            src="vlm",
        ))
        # V2: present 5s (1000..1004), absent 5s (1005..1009), present 5s (1010..1014)
        v2_present = (ts < 1005) or (ts >= 1010)
        rows.append(_row(
            ts, "V2",
            present=v2_present,
            gaze="tv" if v2_present else "unclear",
            posture="sitting",
            expr="neutral",
            src="vlm" if ts < 1010 else "geometry_fallback",  # 10 bins vlm, 5 bins fallback
            loose=(v2_present),
        ))

    rep = compute_ad_report(seg, rows, baseline)
    assert rep["duration_s"] == 15.0
    assert rep["avg_present_count"] == pytest.approx(1.6667, abs=1e-4)
    assert rep["peak_present_count"] == 2
    assert rep["co_viewing_rate"] == pytest.approx(10 / 15, abs=1e-4)
    assert rep["attention_rate_est"] == pytest.approx(0.9, abs=1e-4)
    assert rep["attentive_ge2s_share_strict"] == 1.0
    assert rep["phone_pickup_count"] == 1  # only V1 has a >=3s phone run
    assert rep["phone_seconds_total"] == 3.0

    v1 = rep["viewers"]["V1"]
    assert v1["presence_s"] == 15.0 and v1["onscreen_s_strict"] == 12.0
    assert v1["attention_rate_est"] == pytest.approx(0.8)
    assert v1["phone_pickup_count"] == 1
    assert v1["reaction_moments"] == [
        {"viewer_key": "V1", "label": "happy", "start_s": 5.0, "duration_s": 2.0, "confidence": 0.9}
    ]

    v2 = rep["viewers"]["V2"]
    assert v2["presence_s"] == 10.0 and v2["onscreen_s_strict"] == 10.0
    assert v2["leave_count"] == 1 and v2["return_count"] == 1

    assert rep["quality"]["vlm_coverage_pct"] == pytest.approx(25 / 30, abs=1e-4)
    assert rep["quality"]["geometry_fallback_pct"] == pytest.approx(5 / 30, abs=1e-4)


def test_compute_ad_report_ge2s_threshold_and_fractional_overlap():
    seg = {"start_ts_ms": 500, "end_ts_ms": 2500, "creative_id": "adF", "start_method": ""}
    # ts 0 overlaps [0,1000) with [500,2500) -> 0.5s; ts 1 full 1.0s; ts 2 overlap [2000,3000) with 2500 -> 0.5s
    rows = [
        _row(0, "A", gaze="tv", src="vlm"),  # 0.5s onscreen -> NOT >=2s
        _row(1, "A", gaze="tv", src="vlm"),
        _row(2, "A", gaze="tv", src="vlm"),  # total onscreen = 0.5+1.0+0.5 = 2.0s -> IS >=2s
        _row(0, "B", present=False, src="vlm"),
        _row(1, "B", present=False, src="vlm"),
        _row(2, "B", present=False, src="vlm"),
    ]
    rep = compute_ad_report(seg, rows)
    assert rep["duration_s"] == 2.0
    assert rep["viewers"]["A"]["presence_s"] == 2.0
    assert rep["viewers"]["A"]["onscreen_s_strict"] == 2.0
    assert rep["attentive_ge2s_share_strict"] == 0.5  # A qualifies (>=2s), B does not
