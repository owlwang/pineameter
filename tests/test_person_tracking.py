from __future__ import annotations

import math
import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from board.src.app_main import FakeAudioAdapter, run_board_runtime
from board.src.config import load_settings
from board.src.fusion import FusionConfig, FusionEngine, GeometrySample
from board.src.person_tracking import (
    StablePersonTracker,
    TrackingBucketBuffer,
    create_person_tracker,
)
from board.src.vision_front import MaixVisionFront


# ---------------- Fake maix.tracker module for exact wrapper contract testing ----------------

class _FakeObject:
    def __init__(self, x, y, w, h, class_id, score):
        assert isinstance(x, int) and isinstance(y, int) and isinstance(w, int) and isinstance(h, int)
        assert isinstance(class_id, int) and isinstance(score, float)
        self.x, self.y, self.w, self.h, self.class_id, self.score = x, y, w, h, class_id, score


class _FakeMaixByteTracker:
    instances: list["_FakeMaixByteTracker"] = []

    def __init__(self, max_lost_buff_num, track_thresh, high_thresh, match_thresh, max_history):
        self.args = (max_lost_buff_num, track_thresh, high_thresh, match_thresh, max_history)
        self.queue: list[list] = []
        self.seen_objs: list[list] = []
        _FakeMaixByteTracker.instances.append(self)

    def update(self, objs):
        self.seen_objs.append(list(objs))
        return self.queue.pop(0) if self.queue else []


def _fake_track(tid: int, x: float, y: float, w: float, h: float, lost: bool = False, score: float = 0.8):
    hist_obj = SimpleNamespace(x=x, y=y, w=w, h=h)
    return SimpleNamespace(id=tid, score=score, lost=lost, history=[hist_obj])


def _install_fake_maix(monkeypatch):
    _FakeMaixByteTracker.instances.clear()
    fake_maix = types.ModuleType("maix")
    fake_tracker = SimpleNamespace(ByteTracker=_FakeMaixByteTracker, Object=_FakeObject)
    fake_maix.tracker = fake_tracker
    monkeypatch.setitem(sys.modules, "maix", fake_maix)
    monkeypatch.setitem(sys.modules, "maix.tracker", fake_tracker)
    return fake_tracker


# ---------------- ByteTrack backend contract ----------------

def test_maix_bytetrack_adapter_args_types_and_lost_filter(monkeypatch):
    fake_mod = _install_fake_maix(monkeypatch)
    tr = create_person_tracker(
        {"tick_interval_s": 0.5, "max_lost_s": 2.0, "bytetrack": {"track_thresh": 0.45, "high_thresh": 0.5, "match_thresh": 0.8, "max_history": 8}},
        backend="bytetrack",
    )
    assert tr.backend_name == "bytetrack"
    bt = _FakeMaixByteTracker.instances[-1]
    # max_lost_buff_num derived from max_lost_s / tick_interval_s = 2.0 / 0.5 = 4
    assert bt.args == (4, 0.45, 0.5, 0.8, 8)

    # Queue contains both active and lost tracks (real ByteTracker returns both)
    bt.queue.append([_fake_track(7, 10, 20, 100, 200, lost=False), _fake_track(9, 300, 20, 90, 180, lost=True)])
    out = tr.update([(10, 20, 100, 200, 0.9), (300, 20, 90, 180, 0.3)], now_mono_ms=1000)
    assert len(out) == 1 and out[0]["id"] == "V1" and out[0]["bt_id"] == 7 and out[0]["box"] == (10.0, 20.0, 100.0, 200.0)
    # Verify Object() got int coords and float score
    assert len(bt.seen_objs[0]) == 2 and all(isinstance(o, _FakeObject) for o in bt.seen_objs[0])


def test_bytetrack_explicit_requires_maix_but_auto_falls_back_on_mac():
    # On Mac without maix installed, explicit "bytetrack" raises, "auto" falls back cleanly
    if "maix" not in sys.modules or not hasattr(sys.modules.get("maix"), "tracker"):
        with pytest.raises(Exception):
            create_person_tracker(backend="bytetrack")
        tr = create_person_tracker(backend="auto")
        assert tr.backend_name.startswith("python_two_stage")


# ---------------- Stable VID identity & anti-swap rules ----------------

class _ScriptedBackend:
    """Scripted backend yielding fixed lists of (bid, box, score) per call."""

    def __init__(self, script: list[list[tuple]]):
        self.script = list(script)
        self.calls = 0

    def update(self, boxes, now_mono_ms):
        out = []
        for item in self.script[self.calls] if self.calls < len(self.script) else []:
            bid, box = item[0], item[1]
            sc = item[2] if len(item) > 2 else 0.8
            out.append({"bid": bid, "box": box, "score": sc})
        self.calls += 1
        return out


def test_vid_identity_does_not_swap_when_box_areas_change():
    # Backend ids 101 and 102 stable; box areas reverse order over time (legacy area-sorted tracker would swap!)
    script = [
        [(101, (0, 0, 200, 300), 0.9), (102, (400, 0, 150, 250), 0.85)],  # 101 larger -> V1
        [(102, (400, 0, 160, 260), 0.85), (101, (0, 0, 120, 180), 0.9)],  # 102 now larger & returned first!
        [(102, (395, 0, 210, 320), 0.85), (101, (0, 0, 110, 170), 0.9)],  # 102 even bigger
    ]
    tr = StablePersonTracker(backend=_ScriptedBackend(script), max_tracks=6, present_hold_s=2.0, vid_reuse_cooldown_s=10.0)
    r1 = tr.update([], 1000)
    r2 = tr.update([], 2000)
    r3 = tr.update([], 3000)
    m1 = {t["bt_id"]: t["id"] for t in r1}
    m2 = {t["bt_id"]: t["id"] for t in r2}
    m3 = {t["bt_id"]: t["id"] for t in r3}
    assert m1 == m2 == m3 == {101: "V1", 102: "V2"}
    # VIDs always unique in output
    assert len({t["id"] for t in r3}) == len(r3)


def test_vid_quarantine_prevents_reusing_departed_person_id_for_newcomer():
    # bid=1 owns V1, leaves; new bid=2 arrives immediately -> must NOT get V1 during cooldown
    script = [
        [(1, (0, 0, 100, 200), 0.9)],
        [(1, (2, 0, 100, 200), 0.9)],
        [],  # no detections for a long time -> expires past present_hold_s (1.0s)
        [(2, (500, 0, 120, 220), 0.88)],  # newcomer at another position
        [(2, (505, 0, 120, 220), 0.88)],
    ]
    tr = StablePersonTracker(
        backend=_ScriptedBackend(script), max_tracks=4, present_hold_s=1.0, vid_reuse_cooldown_s=10.0
    )
    r1 = tr.update([], 1000)
    assert [t["id"] for t in r1] == ["V1"]
    r2 = tr.update([], 2000)
    assert [t["id"] for t in r2] == ["V1"]
    r3 = tr.update([], 12000)  # 12s later, hold expired -> V1 now in quarantine (until 22s)
    assert r3 == []
    r4 = tr.update([], 12100)  # newcomer arrives during V1 quarantine
    assert [t["id"] for t in r4] == ["V2"], "must not hand V1 to a different track during quarantine"
    r5 = tr.update([], 13000)
    assert [t["id"] for t in r5] == ["V2"]


def test_brief_dropout_within_hold_keeps_vid_and_continuity():
    script = [
        [(50, (100, 100, 120, 200), 0.9)],
        [],  # missed this tick
        [],  # missed another tick (still < present_hold_s)
        [(50, (110, 100, 120, 200), 0.88)],  # found again -> same V1 and same bid 50
    ]
    tr = StablePersonTracker(backend=_ScriptedBackend(script), present_hold_s=2.0, vid_reuse_cooldown_s=10.0)
    a = tr.update([], 1000)
    b = tr.update([], 1500)
    c = tr.update([], 2000)
    d = tr.update([], 2500)
    assert [x["id"] for x in a] == ["V1"] and a[0]["matched_now"] is True
    assert [x["id"] for x in b] == ["V1"] and b[0]["matched_now"] is False
    assert [x["id"] for x in c] == ["V1"]
    assert [x["id"] for x in d] == ["V1"] and d[0]["matched_now"] is True and d[0]["bt_id"] == 50


def test_python_fallback_low_score_continues_but_never_spawns():
    # Use real pure-Python backend via backend="python"
    tr = StablePersonTracker(backend="python", track_thresh=0.5, high_thresh=0.6, match_thresh=0.8, present_hold_s=0.5)
    # High score creates V1
    r1 = tr.update([(100, 100, 100, 200, 0.9)], 1000)
    assert len(r1) == 1
    # Low score (0.3 < track_thresh 0.5) at overlapping box CONTINUES existing V1
    r2 = tr.update([(104, 102, 100, 200, 0.3)], 1200)
    assert [t["id"] for t in r2] == [r1[0]["id"]] and r2[0]["matched_now"] is True
    # Low score at a totally NEW location must NOT spawn a second person
    r3 = tr.update([(700, 100, 100, 200, 0.3)], 1400)
    assert len(r3) == 1 and r3[0]["box"][0] < 200


# ---------------- Per-second bucket voting & bounded carry ----------------

def test_bucket_vote_same_second_merges_heavy_labels():
    b = TrackingBucketBuffer(vote_ratio=0.5, backfill_max_s=1)
    ts = 1000
    # Two light tracking ticks: both present, gaze True once / None once
    b.record(ts, [GeometrySample("V1", True, "unclear", True)], extra={"V1": {"distance_m": 2.5}})
    b.record(ts, [GeometrySample("V1", True, "unclear", None)])
    # One heavy enrich tick with posture + emotion
    b.record(ts, [GeometrySample("V1", True, "sitting", True, "neutral", 0.81)], extra={"V1": {"distance_m": 2.4, "member_label": "本人"}})

    s = b.samples_for_second(ts)
    assert len(s) == 1
    g = s[0]
    assert g.present is True and g.posture == "sitting" and g.emotion_label == "neutral" and g.emotion_conf == pytest.approx(0.81)
    assert g.head_toward_tv is True
    ex = b.extra_for_second(ts)
    assert ex["V1"]["member_label"] == "本人" and ex["V1"]["distance_m"] == 2.4


def test_bucket_vote_filters_transient_false_detection():
    b = TrackingBucketBuffer(vote_ratio=0.6, backfill_max_s=1)
    b.record(10, [GeometrySample("V1", True)])
    b.record(10, [GeometrySample("V1", False)])  # 1/2 = 0.5 < 0.6 -> majority says NOT present
    s = b.samples_for_second(10)
    assert len(s) == 1 and s[0].present is False


def test_bounded_cross_second_carry_never_zero_order_holds_for_5s():
    b = TrackingBucketBuffer(vote_ratio=0.5, backfill_max_s=1)
    b.record(100, [GeometrySample("V1", True, "sitting", True, "happy", 0.7)])
    # Second 101 had no tick land in it -> carried once from confirmed-present 100s
    s101 = b.samples_for_second(101)
    assert len(s101) == 1 and s101[0].present is True and s101[0].posture == "sitting"
    # Seconds 102, 103, 104 have NO observations -> must be EMPTY (no 5s stale hold)
    assert b.samples_for_second(102) == []
    assert b.samples_for_second(103) == []
    assert b.samples_for_second(104) == []

    # With backfill_max_s=0, even 101 is not carried
    b0 = TrackingBucketBuffer(vote_ratio=0.5, backfill_max_s=0)
    b0.record(100, [GeometrySample("V1", True)])
    assert b0.samples_for_second(101) == []


def test_fusion_ingest_geometry_replace_removes_stale_viewer_key():
    eng = FusionEngine(FusionConfig())
    eng.ingest_geometry(50, [GeometrySample("V1", True), GeometrySample("V2", True)], replace=True)
    # Later consensus only has V2 -> replace=True drops V1 from that second's bucket
    eng.ingest_geometry(50, [GeometrySample("V2", True)], replace=True)
    assert set(eng._geom_by_ts[50].keys()) == {"V2"}
    # Default merge behavior unchanged
    eng.ingest_geometry(50, [GeometrySample("V3", True)])
    assert set(eng._geom_by_ts[50].keys()) == {"V2", "V3"}


# ---------------- track_step on MaixVisionFront with fake NPU models (no maix import) ----------------

class _FakeImg:
    def __init__(self, w, h):
        self._w, self._h = w, h

    def width(self):
        return self._w

    def height(self):
        return self._h

    def resize(self, w, h):
        return _FakeImg(w, h)


class _FakePoseDet:
    input_w, input_h = 640, 480

    def __init__(self):
        self.boxes = [(50, 50, 120, 180, 0.8), (60, 70, 90, 120, 0.7)]  # nested inner torso box!

    def input_width(self):
        return self.input_w

    def input_height(self):
        return self.input_h

    def detect(self, img, conf_th=0.4, iou_th=0.45, keypoint_th=0.4):
        return [SimpleNamespace(x=x, y=y, w=w, h=h, score=s, points=None) for x, y, w, h, s in self.boxes]


def test_track_step_dedups_nested_boxes_and_maps_coords_and_gaze():
    vf = MaixVisionFront(width=1280, height=720, fps=15, tracking_cfg={"tick_interval_s": 0.8, "pose_conf_low": 0.2})
    pose = _FakePoseDet()
    # Replace detect to return a len/indexable real list
    pose.detect = lambda img, conf_th=0.4, iou_th=0.45, keypoint_th=0.4: [
        SimpleNamespace(x=x, y=y, w=w, h=h, score=s, points=None) for x, y, w, h, s in pose.boxes
    ]
    face_m = SimpleNamespace()
    face_m.input_width = lambda: 640
    face_m.input_height = lambda: 480
    face_m.detect = lambda img, conf_th=0.3, iou_th=0.45: [
        SimpleNamespace(x=75, y=70, w=40, h=40, score=0.9)  # face inside outer person box
    ]
    vf.models = {"pose": pose, "face": face_m}
    vf.cam = None

    # Use pure-python backend explicitly for determinism
    vf._stable_tracker = StablePersonTracker(backend="python", track_thresh=0.3, high_thresh=0.35)
    vf.tracker_backend_name = "python_two_stage"

    people, gaze = vf.track_step(_FakeImg(1280, 720), int(1_000_000))
    assert len(people) == 1, "nested torso duplicate must be deduped before tracking"
    assert people[0]["id"] == "V1"
    # Outer box (50,50,120,180) in 640x480 -> scale to 1280x720: x*2, y*1.5
    assert people[0]["box"] == (100, 75, 240, 270)
    assert gaze["V1"] is True


class _DecoupledVision:
    """Fake vision with both track_step (fast) and detect_scene (slow heavy), driven by scripted scene."""

    def __init__(self):
        self.opened = False
        self.closed = False
        self.npu_ready = True
        self.npu_errors: list = []
        self.keypoints_rel: dict = {}
        self.frame_keypoints_by_vid: dict = {}
        self.box_norm_by_vid: dict = {}
        self.track_calls = 0
        self.detect_calls = 0
        self.override_ids_seen: list[tuple] = []
        self.tracker = StablePersonTracker(backend="python", track_thresh=0.3, high_thresh=0.35, present_hold_s=1.0, max_tracks=4)
        self.t0_mono = None

    def open(self):
        self.opened = True

    def open_local_npu(self, load_emotion=False):
        self.npu_ready = True

    def close(self):
        self.closed = True

    def read_frame_copy(self):
        import time

        time.sleep(0.002)
        return _FakeImg(1280, 720)

    def _boxes_now(self, now_mono_ms):
        if self.t0_mono is None:
            self.t0_mono = now_mono_ms
        elapsed_s = (now_mono_ms - self.t0_mono) / 1000.0
        # Person A: oscillating width (area crosses Person B's area repeatedly); leaves at t=2.0s
        boxes = []
        if elapsed_s < 1.2:
            w_a = 130 + 35 * math.sin(elapsed_s * 3.0)
            boxes.append((int(120 + 15 * math.sin(elapsed_s * 2)), 80, int(w_a), 240, 0.85))
        # Person B stays throughout with its own oscillation
        w_b = 115 + 30 * math.cos(elapsed_s * 2.5)
        boxes.append((int(480 - 12 * math.sin(elapsed_s * 1.8)), 90, int(w_b), 230, 0.82))
        return boxes

    def track_step(self, frame, now_mono_ms):
        self.track_calls += 1
        boxes = self._boxes_now(now_mono_ms)
        tracked = self.tracker.update(boxes, now_mono_ms)
        people = [{"id": t["id"], "box": tuple(int(round(v)) for v in t["box"]), "score": round(t["score"], 3)} for t in tracked]
        gaze = {p["id"]: True for p in people}
        self._last_people = people
        return people, gaze

    def detect_scene(self, frame, now_wall_ms, max_people_for_sheet=4, people_override=None):
        self.detect_calls += 1
        ids = tuple(sorted(str(p["id"]) for p in (people_override or [])))
        self.override_ids_seen.append(ids)
        people = list(people_override or [])[:max_people_for_sheet]
        samples = [GeometrySample(str(p["id"]), present=True, posture="sitting", head_toward_tv=True) for p in people]
        return people, {}, samples


class _CountingEnricher:
    def __init__(self):
        self.calls = 0

    def process_frame(self, frame, people, now_mono):
        self.calls += 1
        return {
            str(p["id"]): {"member_label": None, "face_score": None, "distance_m": 2.3, "raw_distance_m": 2.3}
            for p in people
        }

    def status_dict(self):
        return {"labels": []}


def test_runtime_engine_decouples_fast_tracking_from_slow_enrich_and_uses_bucket_consensus(tmp_path):
    settings = load_settings()
    settings["sampling"]["interval_normal_s"] = 8.0
    settings["sampling"]["idle_geom_interval_s"] = 8.0
    settings["sampling"]["dwell_before_vlm_s"] = 0.2
    settings["tracking"]["enabled"] = True
    settings["tracking"]["tick_interval_s"] = 0.3
    settings["tracking"]["present_hold_s"] = 0.8
    settings["tracking"]["vid_reuse_cooldown_s"] = 5.0

    vis = _DecoupledVision()
    en = _CountingEnricher()
    summary = run_board_runtime(
        settings, vision=vis, audio=FakeAudioAdapter(), screen=None, enricher=en,
        db_path=tmp_path / "t.db", live_state_path=tmp_path / "live.json",
        busy_path=None, run_seconds=5.5, disable_cloud=True, use_web=False,
    )

    # Fast tracking ran many times; heavy NPU enrich ran only on slow cadence (1..2 times in 4.2s at 6s cadence)
    assert summary["track_ticks"] >= 8, summary
    assert summary["scene_detects"] == 1, summary
    assert summary["track_ticks"] > summary["scene_detects"] * 3
    assert en.calls == summary["scene_detects"], "heavy enricher.process_frame must ONLY run on slow cadence, never on tracking ticks"
    assert summary["tracking_enabled"] is True

    conn = sqlite3.connect(summary["db_path"])
    try:
        # Person A left at ~2.0s (plus <=1s hold). Early seconds had 2 present, later seconds must show 1 (not zero-order-held 6s!)
        rows = conn.execute(
            "SELECT ts_sec, SUM(CASE WHEN present=1 THEN 1 ELSE 0 END) AS n FROM viewer_seconds GROUP BY ts_sec ORDER BY ts_sec"
        ).fetchall()
        by_sec = {int(r[0]): int(r[1]) for r in rows}
        assert len(by_sec) >= 3, by_sec
        max_present = max(by_sec.values())
        assert max_present == 2, f"expected 2 present early, got {by_sec}"
        # Final CLOSED second is mathematically past last-observation + hold (0.8s) + carry (1s)
        assert by_sec[max(by_sec)] == 1, f"person left early; stale snapshot must not hold them in final closed bin: {by_sec}"

        # Extra per-second info written across multiple seconds (not only on heavy tick second)
        n_extra_secs = conn.execute("SELECT COUNT(DISTINCT ts_sec) FROM viewer_second_extra").fetchone()[0]
        assert n_extra_secs >= 3, n_extra_secs
    finally:
        conn.close()

    # Heavy detect_scene used the tracked IDs (people_override) on every heavy pass
    assert vis.override_ids_seen and all(len(ids) >= 1 for ids in vis.override_ids_seen)
