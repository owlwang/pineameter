from __future__ import annotations

"""Tests for local posture/emotion fallbacks, VLM confidence floor and 5s-cadence gate alignment."""

from board.src.fusion import FusionConfig, FusionEngine, GeometrySample, VlmRecord
from board.src.vision_front import estimate_posture_px, estimate_posture_from_norm_kps, map_emotion_label
from board.src.config import load_settings
from board.src.app_main import RuntimeEngine, FakeVisionAdapter, FakeAudioAdapter


def _kps(s, h, k, a):
    pts = [None] * 17
    # shoulders 5,6
    pts[5], pts[6] = (s[0] - 10, s[1]), (s[0] + 10, s[1])
    # hips 11,12
    pts[11], pts[12] = (h[0] - 8, h[1]), (h[0] + 8, h[1])
    if k is not None:
        pts[13], pts[14] = (k[0] - 4, k[1]), (k[0] + 4, k[1])
    if a is not None:
        pts[15], pts[16] = (a[0] - 4, a[1]), (a[0] + 4, a[1])
    return pts


def test_local_posture_geometry_side_sitting():
    # Side view sitting: shoulders (100,100), hips (100,180), knees (156,184), ankles (159,263)
    pts = _kps((100, 100), (100, 180), (156, 184), (159, 263))
    assert estimate_posture_px(pts) == "sitting"


def test_local_posture_geometry_front_sitting_foreshortened():
    # Front view sitting: thigh foreshortened so hip->knee vertical drop is small, shin goes down
    pts = _kps((100, 100), (100, 180), (105, 192), (108, 275))
    assert estimate_posture_px(pts) == "sitting"


def test_local_posture_geometry_standing():
    pts = _kps((100, 80), (100, 170), (101, 255), (102, 345))
    assert estimate_posture_px(pts) == "standing"


def test_local_posture_geometry_lying():
    pts = _kps((100, 200), (190, 206), (275, 208), (355, 210))
    assert estimate_posture_px(pts) == "lying"


def test_local_posture_geometry_missing_knees_or_noise_is_unclear():
    pts = _kps((100, 100), (100, 180), None, None)
    assert estimate_posture_px(pts) == "unclear"
    assert estimate_posture_px([None] * 17) == "unclear"
    # normalized wrapper also works and handles None joints
    norm = [[p[0] / 640.0, p[1] / 360.0] if p else None for p in _kps((100, 80), (100, 150), (100, 220), (100, 290))]
    assert estimate_posture_from_norm_kps(norm, (80, 60, 40, 240), 640, 360) == "standing"


def test_fer7_emotion_mapping_and_threshold():
    assert map_emotion_label("happy", 0.8) == ("happy", 0.8)
    assert map_emotion_label("surprise", 0.7)[0] == "surprised"
    assert map_emotion_label("angry", 0.6)[0] == "frown"
    assert map_emotion_label("disgust", 0.9)[0] == "frown"
    assert map_emotion_label("neutral", 0.5)[0] == "neutral"
    assert map_emotion_label("sad", 0.55)[0] == "sad"
    # fear has no clean equivalent in our 6 classes -> None; low score -> None
    assert map_emotion_label("fear", 0.95)[0] is None
    assert map_emotion_label("happy", 0.49) == (None, 0.0)


def test_fusion_accepts_mid_conf_posture_but_rejects_very_low():
    cfg = FusionConfig(min_vlm_confidence=0.5, posture_min_confidence=0.45)
    eng = FusionEngine(cfg)
    content = {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"}
    eng.ingest_geometry(10, [GeometrySample("V1", present=True, posture="unclear", head_toward_tv=True)])
    # confidence 0.5 sitting must be accepted (previously min_vlm_confidence=0.6 nuked it)
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=10_200, gaze_target="unclear", posture="sitting", confidence=0.5)])
    r10 = eng.close_second(10, content)[0]
    assert r10["posture"] == "sitting"

    # confidence 0.3 lying must still be rejected; local posture fallback (standing) kicks in
    eng.ingest_geometry(11, [GeometrySample("V1", present=True, posture="standing", head_toward_tv=True)])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=11_200, gaze_target="unclear", posture="lying", confidence=0.3)])
    r11 = eng.close_second(11, content)[0]
    assert r11["posture"] == "standing"


def test_fusion_local_emotion_and_posture_cover_vlm_unclear():
    cfg = FusionConfig(gaze_ttl_ms=7000, posture_ttl_ms=10500, expression_ttl_ms=11000, min_vlm_confidence=0.5)
    eng = FusionEngine(cfg)
    content = {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"}
    eng.ingest_geometry(20, [GeometrySample("V1", present=True, posture="sitting", emotion_label="happy", emotion_conf=0.88, head_toward_tv=True)])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=20_200, gaze_target="unclear", posture="unclear", expression="unclear", confidence=0.5)])
    r20 = eng.close_second(20, content)[0]
    assert r20["posture"] == "sitting"
    assert r20["expression"] == "happy"


def test_runtime_cadence_scales_dwell_bridge_and_ttl(tmp_path):
    settings = load_settings()
    settings["sampling"]["interval_normal_s"] = 5.0
    settings["sampling"]["dwell_bridge_s"] = 2.0
    eng = RuntimeEngine(
        settings, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "r.db", live_state_path=tmp_path / "live.json",
        busy_path=None, disable_cloud=True, use_web=False,
    )
    eng._apply_fusion_cadence()
    assert eng.dwell_gate.bridge_s >= 6.0
    assert eng.fusion.cfg.posture_ttl_ms >= 10000
    # Simulate a 5s NPU tick where person_present=False on ONE tick -> allow_vlm must stay True (bridge not tripped)
    t0 = 1000.0
    eng.dwell_gate.update(t0, True, profile="normal")
    s2 = eng.dwell_gate.update(t0 + 5.0, True, profile="normal")
    s3 = eng.dwell_gate.update(t0 + 10.0, True, profile="normal")
    assert s3["state"] == "active" and s3["allow_vlm"] is True
    s4 = eng.dwell_gate.update(t0 + 15.0, False, profile="normal")  # single 5s missed frame
    assert s4["state"] == "active" and s4["allow_vlm"] is True, "single 5s miss must not kill VLM allowance"
    s5 = eng.dwell_gate.update(t0 + 20.0, False, profile="normal")  # 10s without seeing anyone (> bridge 6s, < grace 20s)
    assert s5["state"] == "active" and s5["allow_vlm"] is False, "sustained absence beyond bridge pauses VLM while staying warm"


from board.src.vision_front import dedup_nested_boxes, SimplePersonTracker


def test_dedup_nested_boxes_prevents_phantom_v2():
    outer = (100, 40, 220, 340, 0.88)
    inner = (132, 80, 150, 220, 0.76)  # 100% inside outer -> inner torso box duplicate
    kept = dedup_nested_boxes([outer, inner])
    assert len(kept) == 1 and kept[0] == outer

    # Two adjacent people with moderate overlap (<65% containment, IoU<0.4) must NOT be merged
    p_a = (10, 20, 120, 240, 0.9)
    p_b = (100, 22, 120, 240, 0.85)  # overlap 30x238 -> containment ~0.25, IoU ~0.15
    assert len(dedup_nested_boxes([p_a, p_b])) == 2

    tr = SimplePersonTracker()
    out = tr.update([outer, inner], now_ms=1000)
    assert [t["vid"] for t in out] == ["V1"], "nested inner torso box must not spawn V2"
    out2 = tr.update([outer, inner], now_ms=1200)
    assert [t["vid"] for t in out2] == ["V1"]


def test_fusion_holds_last_good_posture_when_latest_vlm_says_unclear():
    cfg = FusionConfig(
        gaze_ttl_ms=3000, posture_ttl_ms=4000, expression_ttl_ms=4000,
        min_vlm_confidence=0.5, posture_min_confidence=0.45,
        posture_hold_ttl_ms=20000, expression_hold_ttl_ms=15000,
    )
    eng = FusionEngine(cfg)
    content = {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"}
    eng.ingest_geometry(100, [GeometrySample("V1", present=True, posture="unclear")])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=100_200, gaze_target="tv", posture="sitting", expression="neutral", confidence=0.88)])
    r100 = eng.close_second(100, content)[0]
    assert r100["posture"] == "sitting" and r100["expression"] == "neutral"

    # At t=112s: latest VLM record says unclear + low conf, local geometry also unclear (motion blur)
    # -> must fall back to last known good posture sitting / expression neutral via vlm_hold
    eng.ingest_geometry(112, [GeometrySample("V1", present=True, posture="unclear", emotion_label=None)])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=112_200, gaze_target="unclear", posture="unclear", expression="unclear", confidence=0.4)])
    r112 = eng.close_second(112, content)[0]
    assert r112["posture"] == "sitting", f"expected held sitting, got {r112}"
    assert r112["expression"] == "neutral", f"expected held neutral, got {r112}"
    assert r112["evidence_source"] == "vlm_hold"


def test_fusion_hold_expires_and_never_masks_real_change_or_leaving():
    cfg = FusionConfig(
        gaze_ttl_ms=3000, posture_ttl_ms=4000, expression_ttl_ms=4000,
        min_vlm_confidence=0.5, posture_min_confidence=0.45,
        posture_hold_ttl_ms=20000, expression_hold_ttl_ms=15000,
    )
    eng = FusionEngine(cfg)
    content = {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"}
    eng.ingest_geometry(200, [GeometrySample("V1", present=True, posture="unclear")])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=200_200, gaze_target="tv", posture="sitting", expression="happy", confidence=0.9)])

    # (1) Real posture change seen by current-frame local pose prior beats old held VLM sitting
    eng.ingest_geometry(210, [GeometrySample("V1", present=True, posture="standing")])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=210_200, gaze_target="unclear", posture="unclear", expression="unclear", confidence=0.4)])
    r210 = eng.close_second(210, content)[0]
    assert r210["posture"] == "standing", f"local concrete standing must beat held sitting: {r210}"

    # (2) Explicit fresh leaving beats hold -> present False
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=211_200, gaze_target="away", posture="leaving", confidence=0.9)])
    r211 = eng.close_second(211, content)[0]
    assert r211["present"] is False and r211["posture"] == "leaving"

    # (3) Once hold TTL (20s) is exceeded without any good VLM posture, posture expires to unclear (not infinite hold)
    eng.ingest_geometry(225, [GeometrySample("V1", present=True, posture="unclear")])
    eng.ingest_vlm([VlmRecord("V1", target_mono_ms=225_200, gaze_target="unclear", posture="unclear", confidence=0.4, present=True)])
    # Re-ingest geometry with present=True (present hold window default 1500ms needs geom presence to keep present)
    r225 = eng.close_second(225, content)[0]
    assert r225["posture"] == "unclear", f"expired hold must not keep stale posture after 25s: {r225}"


def test_exact_51s_five_motion_bursts_covered_by_vlm_hold():
    """Replay exact 5 real burst durations (14+14+10+7+6=51s): hold disabled vs enabled."""
    bursts = [14, 14, 10, 7, 6]
    content = {"content_type": "local_sound_active", "audio_state": "LOCAL_SOUND"}

    # Use fresh engine per burst via helper so state/history never bleeds across bursts
    def run_isolated(hold_enabled: bool):
        tot = up = ue = h = 0
        for d in bursts:
            cfg = FusionConfig(
                gaze_ttl_ms=5000, posture_ttl_ms=6000, expression_ttl_ms=6000,
                min_vlm_confidence=0.5, posture_min_confidence=0.45,
                posture_hold_ttl_ms=20500 if hold_enabled else 0,
                expression_hold_ttl_ms=16500 if hold_enabled else 0,
            )
            eng = FusionEngine(cfg)
            eng.ingest_geometry(100, [GeometrySample("V1", present=True, posture="unclear")])
            eng.ingest_vlm([VlmRecord("V1", target_mono_ms=100_100, gaze_target="tv", posture="sitting", expression="neutral", confidence=0.9)])
            eng.close_second(100, content)
            for k in range(1, d + 1):
                bsec = 100 + k
                eng.ingest_geometry(bsec, [GeometrySample("V1", present=True, posture="unclear", emotion_label=None)])
                eng.ingest_vlm([VlmRecord("V1", target_mono_ms=bsec * 1000 + 100, gaze_target="unclear", posture="unclear", expression="unclear", confidence=0.45)])
                row = eng.close_second(bsec, content)[0]
                tot += 1
                up += (row["posture"] == "unclear")
                ue += (row["expression"] == "unclear")
                h += (row["evidence_source"] == "vlm_hold")
        return tot, up, ue, h

    tot_old, up_old, ue_old, _ = run_isolated(False)
    tot_new, up_new, ue_new, h_new = run_isolated(True)
    assert tot_old == tot_new == 51
    # Without hold: all 51 burst seconds become posture unclear, all 51 expression unclear
    assert up_old == 51 and ue_old == 51
    # With hold: exact same 51 seconds are 100% covered by last-good values, 0 unclear
    assert up_new == 0 and ue_new == 0 and h_new >= 51
