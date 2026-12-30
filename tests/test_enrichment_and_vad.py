from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct

import pytest

from board.src.sound_activity import SoundActivityMonitor
from board.src.dwell_gate import DwellGate
from board.src.local_enrich import LocalEnricher, fit_power_calib, apply_power_calib, match_box_to_person
from board.src.industry_metrics import compute_industry_metrics
from board.src.storage import Storage
from board.src.config import load_settings
from board.src.app_main import run_board_runtime, FakeAudioAdapter, FakeVisionAdapter


def _pcm_sine(sr: int, freq: float, amp: float, dur_s: float, am_freq: float | None = None) -> list[bytes]:
    chunks = []
    total_n = int(sr * dur_s)
    chunk_n = int(sr * 0.05)
    for start in range(0, total_n, chunk_n):
        buf = bytearray()
        for i in range(start, min(start + chunk_n, total_n)):
            t = i / sr
            env = 1.0 if am_freq is None else (0.5 + 0.5 * (0.5 + 0.5 * math.sin(2 * math.pi * am_freq * t))) / 0.75
            v = int(max(-32700, min(32700, amp * env * math.sin(2 * math.pi * freq * t))))
            buf += struct.pack("<h", v)
        chunks.append(bytes(buf))
    return chunks


def test_sound_activity_silence_hum_and_speech():
    mon = SoundActivityMonitor(sample_rate=48000, silence_rms=350.0)
    t = 1000.0
    # Silence
    for _ in range(25):
        st = mon.feed(b"\x00" * 4800, t)
        t += 0.05
    assert st["state"] == "silent" and st["sound_active"] is False and st["label"] == "静音"

    # Steady 60Hz hum (low ZCR, constant RMS)
    for pcm in _pcm_sine(48000, 60.0, 1800.0, 1.4, am_freq=None):
        st = mon.feed(pcm, t)
        t += 0.05
    assert st["state"] == "steady_noise", st
    assert st["sound_active"] is False and st["label"] == "环境底噪"

    # Modulated speech-like sound (strong syllabic AM + mid ZCR)
    for pcm in _pcm_sine(48000, 900.0, 3500.0, 1.6, am_freq=3.0):
        st = mon.feed(pcm, t)
        t += 0.05
    assert st["sound_active"] is True and st["state"] in ("speech_like", "active_sound"), st


def test_dwell_gate_threshold_grace_and_ad_focus():
    g = DwellGate(dwell_normal_s=10.0, dwell_ad_s=5.0, grace_s=20.0, bridge_s=2.0)
    s = g.update(0.0, True)
    assert s["state"] == "accumulating" and not s["allow_vlm"]
    # Passer-by 4s never unlocks, and >2s dropout resets accumulation
    s = g.update(4.0, True)
    assert not s["allow_vlm"] and s["present_acc_s"] == 4.0
    s = g.update(6.5, False)
    assert s["state"] == "idle" and s["present_acc_s"] == 0.0

    # Accumulate full 10s -> unlocks
    s = g.update(10.0, True)
    assert s["state"] == "accumulating"
    s = g.update(15.0, True)
    assert s["state"] == "accumulating" and s["present_acc_s"] == 5.0
    s = g.update(20.0, True)
    assert s["state"] == "active" and s["allow_vlm"] is True and s["present_acc_s"] == 10.0

    # Brief absence within grace keeps active warm but suppresses new VLM while nobody is present
    s = g.update(32.0, False)
    assert s["state"] == "active" and s["allow_vlm"] is False
    # Person returns within 20s -> resumes immediately without re-waiting 10s
    s = g.update(33.0, True)
    assert s["state"] == "active" and s["allow_vlm"] is True

    # Absence beyond 20s grace drops back to idle
    s = g.update(55.0, False)
    assert s["state"] == "idle" and s["present_acc_s"] == 0.0

    # ad_focus profile unlocks at 5s
    g2 = DwellGate(dwell_normal_s=10.0, dwell_ad_s=5.0)
    g2.update(100.0, True, profile="ad_focus")
    s2 = g2.update(106.0, True, profile="ad_focus")
    assert s2["state"] == "active" and s2["target_dwell_s"] == 5.0

    # User-configurable dwell (e.g. 30s if desired)
    g2.set_normal_dwell(30.0)
    assert g2.target_dwell_s("normal") == 30.0


def test_power_calib_and_box_matching():
    a, b = fit_power_calib([(1.0, 2.0), (2.0, 4.0)])
    assert abs(a - 1.0) < 1e-6 and abs(b - math.log(2.0)) < 1e-6
    assert apply_power_calib(1.5, a, b) == 3.0
    a1, b1 = fit_power_calib([(2.0, 3.0)])
    assert apply_power_calib(2.0, a1, b1) == 3.0
    assert apply_power_calib(0.0) is None
    assert apply_power_calib(float("nan")) is None
    with pytest.raises(ValueError):
        fit_power_calib([])
    assert match_box_to_person((210, 110, 40, 40), [{"id": "V1", "box": (200, 100, 120, 220)}]) == "V1"


class _FakeFaceObj:
    def __init__(self, x, y, w, h, tag, class_id=0, score=0.9):
        self.x, self.y, self.w, self.h = x, y, w, h
        self.tag = tag
        self.class_id = class_id
        self.score = score
        self.points = [0] * 34


class _FakeRecognizer:
    """Mimics MaixPy FaceRecognizer labels semantics: labels[0] == 'unknown'."""

    def __init__(self, present_tag: str = "tag_alice", present_xywh=(210, 110, 40, 40)):
        self.present_tag = present_tag
        self.present_xywh = present_xywh
        self._lib: dict[str, str] = {}
        self.labels = ["unknown"]

    def recognize(self, img, conf_th=0.5, iou_th=0.45, compare_th=0.85, get_feature=False, get_face=False):
        if self.present_tag is None:
            return []
        found_label_idx = 0
        for idx, (lb, tg) in enumerate(self._lib.items(), start=1):
            if tg == self.present_tag:
                found_label_idx = idx
                break
        x, y, w, h = self.present_xywh
        return [_FakeFaceObj(x, y, w, h, self.present_tag, class_id=found_label_idx, score=0.93 if found_label_idx else 0.5)]

    def add_face(self, face, label):
        self._lib[label] = face.tag
        self.labels = ["unknown"] + list(self._lib.keys())

    def remove_face(self, idx=-1, label=""):
        if label:
            self._lib.pop(label, None)
        else:
            keys = list(self._lib.keys())
            if 0 <= idx < len(keys):
                self._lib.pop(keys[idx], None)
        self.labels = ["unknown"] + list(self._lib.keys())

    def save_faces(self, path):
        Path(path).write_text(json.dumps(self._lib), encoding="utf-8")

    def load_faces(self, path):
        self._lib = json.loads(Path(path).read_text(encoding="utf-8"))
        self.labels = ["unknown"] + list(self._lib.keys())


class _FakeDepth:
    def __init__(self, raw_val=1.5):
        self.raw_val = raw_val

    def get_depth(self, img, fit=None):
        return object()

    def get_distance(self, depth_t, x, y, w, h, fit=None):
        return self.raw_val


def test_local_enrich_enrollment_replace_permissions_and_distance(tmp_path):
    fr = _FakeRecognizer()
    dm = _FakeDepth(raw_val=1.5)
    en = LocalEnricher(tmp_path, backend={"recognizer": fr, "depth": dm})
    people = [{"id": "V1", "box": (200, 100, 120, 220)}, {"id": "V2", "box": (450, 100, 100, 200)}]

    # Enroll first person locally
    r = en.request_enroll("本人", replace=True)
    assert r["ok"]
    out = en.process_frame(object_with_wh(640, 480), people, now_mono=time_now() + 1.0)
    assert en.enroll_status["state"] == "success"
    bin_p = tmp_path / "local_faces.bin"
    assert bin_p.is_file() and (bin_p.stat().st_mode & 0o777) == 0o600
    assert (tmp_path / "local_faces_meta.json").stat().st_mode & 0o777 == 0o600

    # Second tick: now known member label mapped to V1 (not V2), V2 unknown member_label None
    out2 = en.process_frame(object_with_wh(640, 480), people, now_mono=time_now() + 2.0)
    assert out2["V1"]["member_label"] == "本人" and out2["V1"]["face_score"] == 0.93
    assert out2["V2"]["member_label"] is None

    # Re-enroll same label with new face tag (replace=True) -> no duplicate label in library
    fr.present_tag = "tag_new_alice_angle"
    en.request_enroll("本人", replace=True)
    en.process_frame(object_with_wh(640, 480), people, time_now() + 3.0)
    assert en.list_labels() == ["本人"]
    # Old angle no longer matches because replaced
    fr.present_tag = "tag_alice"
    out_old = en.process_frame(object_with_wh(640, 480), people, time_now() + 4.0)
    assert out_old["V1"]["member_label"] is None

    # Distance calibration to true meters
    cal = en.calibrate_to_true(3.0)  # last_center_raw_m was 1.5 -> factor 2x
    assert cal["ok"] and cal["now_calibrated_m"] == 3.0
    out_cal = en.process_frame(object_with_wh(640, 480), people, time_now() + 5.0)
    assert out_cal["V1"]["distance_m"] == 3.0

    # Reload persistency into a brand new LocalEnricher using fresh fake recognizer
    en2 = LocalEnricher(tmp_path, backend={"recognizer": _FakeRecognizer(), "depth": _FakeDepth(1.5)})
    assert en2.cal_b != 0.0  # loaded calibration from disk

    # Remove & clear
    assert en.remove_label("本人")["labels"] == []
    assert not bin_p.exists()
    en.request_enroll("妈妈")
    en.process_frame(object_with_wh(640, 480), people, time_now() + 6.0)
    assert en.list_labels() == ["妈妈"]
    assert en.clear_all()["labels"] == []
    assert not bin_p.exists()

    # Reserved label rejected
    assert en.request_enroll("unknown")["ok"] is False


def time_now() -> float:
    import time
    return time.monotonic()


def object_with_wh(w: int, h: int):
    class _F:
        def width(self):
            return w

        def height(self):
            return h
    return _F()


def test_industry_metrics_exact_hand_computed():
    rows = []
    for ts in range(10):
        gaze = "tv" if (ts <= 4 or ts >= 7) else "phone"
        is_ad = 5 <= ts <= 6
        rows.append({
            "ts_sec": ts, "viewer_key": "V1", "present": True, "gaze_target": gaze,
            "content_type": "ad" if is_ad else "local_sound_active",
            "creative_id": "ad_x" if is_ad else None,
        })
    for ts in (2, 3):
        rows.append({"ts_sec": ts, "viewer_key": "V2", "present": True, "gaze_target": "phone",
                     "content_type": "local_sound_active", "creative_id": None})
    extra = [{"ts_sec": ts, "viewer_key": "V1", "member_label": "本人", "distance_m": 1.0} for ts in range(10)]
    # V1 alone: 8/10 bins inside >=2s tv runs
    rows_v1 = [r for r in rows if r["viewer_key"] == "V1"]
    im_v1 = compute_industry_metrics(rows_v1, extra, near_threshold_m=1.2)
    assert im_v1["mrc_attention_2s_seconds_share"] == 0.8
    # All viewers (V1 10 bins + V2 2 phone bins -> 8/12 in >=2s tv runs)
    im = compute_industry_metrics(rows, extra, near_threshold_m=1.2)
    assert im["mrc_attention_2s_seconds_share"] == round(8 / 12, 4)
    assert im["attention_bouts_ge2s_count"] == 2
    assert im["presence_ge2s_seconds_share"] == 1.0
    assert im["vpvh_avg"] == 1.2  # (8*1 + 2*2)/10
    assert im_v1["program_attention_rate"] == 1.0 and im_v1["ad_attention_rate"] == 0.0
    assert im_v1["program_minus_ad_attention_delta"] == 1.0
    assert im["program_attention_rate"] == 0.8 and im["ad_attention_rate"] == 0.0
    assert im["program_minus_ad_attention_delta"] == 0.8
    assert im["mean_distance_m"] == 1.0 and im["median_distance_m"] == 1.0
    assert im["too_close_viewer_seconds"] == 10
    assert im["viewer_labels"] == {"V1": "本人"}
    assert im["member_attention"]["本人"]["present_seconds"] == 10
    assert im["member_attention"]["本人"]["attention_rate_est"] == 0.8


def test_storage_extra_table_and_end_to_end_runtime_persist(tmp_path, monkeypatch):
    monkeypatch.setattr("board.src.app_main.load_map_personal_key", lambda: "sk-" + "test-key")
    monkeypatch.setattr("board.src.contact_sheet.compose_contact_sheet_jpeg", lambda frame, people, face_crops, quality=80: b"\xff\xd8fake_jpeg\xff\xd9")
    st = Storage(tmp_path / "s.db")
    try:
        st.upsert_viewer_extra([
            {"ts_sec": 10, "viewer_key": "V1", "member_label": "本人", "distance_m": 2.4, "sound_activity": "人声活动"}
        ], session_id="s1")
        got = st.fetch_viewer_extra(session_id="s1", start_ts=5, end_ts=20)
        assert len(got) == 1 and got[0]["member_label"] == "本人" and got[0]["distance_m"] == 2.4
        assert st.fetch_viewer_extra(session_id="other") == []
    finally:
        st.close()

    class _LiteEnricher:
        def process_frame(self, frame, people, now_mono):
            return {str(p["id"]): {"member_label": "本人", "face_score": 0.95, "distance_m": 2.4, "raw_distance_m": 2.4} for p in people}

        def status_dict(self):
            return {"labels": ["本人"], "enroll_status": {"state": "success"}, "cal_a": 1.0, "cal_b": 0.0}

    settings = load_settings()
    settings["sampling"]["dwell_before_vlm_s"] = 0.3
    settings["sampling"]["interval_normal_s"] = 1.0
    settings["sampling"]["idle_geom_interval_s"] = 1.0
    summary = run_board_runtime(
        settings, vision=FakeVisionAdapter(), audio=FakeAudioAdapter(), screen=None,
        db_path=tmp_path / "rt" / "r.db", live_state_path=tmp_path / "rt" / "live.json",
        busy_path=None, run_seconds=4.0, disable_cloud=False, use_web=False,
        transport=_fake_vlm_transport_ok, enricher=_LiteEnricher(),
    )
    assert summary["vlm_calls"] >= 1 and summary["vlm_ok"] >= 1, summary
    import sqlite3
    conn = sqlite3.connect(summary["db_path"])
    try:
        n_ex = conn.execute("SELECT COUNT(*) FROM viewer_second_extra WHERE member_label='本人'").fetchone()[0]
        dists = [r[0] for r in conn.execute("SELECT DISTINCT distance_m FROM viewer_second_extra").fetchall()]
        st_rows = [r[0] for r in conn.execute("SELECT DISTINCT content_type FROM viewer_seconds").fetchall()]
    finally:
        conn.close()
    assert n_ex >= 1 and dists == [2.4]
    assert "local_sound_active" in st_rows


def _fake_vlm_transport_ok(url, body, headers, timeout):
    # Mimic VLM client transport returning OpenAI-like content envelope expected by VlmClient
    payload = json.dumps({
        "choices": [{"message": {"content": json.dumps({"viewers": [{"id": "V1", "gaze_target": "tv", "posture": "sitting", "activity": "watching_tv", "expression": "neutral", "confidence": 0.92}]}, ensure_ascii=False)}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40},
    }, ensure_ascii=False).encode("utf-8")
    return 200, payload
