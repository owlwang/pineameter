from __future__ import annotations

import csv
from pathlib import Path
import sqlite3

import pytest

from board.src.storage import Storage, open_readonly, segment_to_row, viewer_second_to_row


def _vrow(ts: int, vk: str, gaze: str, prov: bool = True, session_id: str = "s1"):
    return {
        "session_id": session_id,
        "ts_sec": ts,
        "viewer_key": vk,
        "present": True,
        "posture": "sitting",
        "gaze_target": gaze,
        "activity": "watching_tv",
        "expression": "neutral",
        "confidence": 0.9,
        "evidence_source": "vlm",
        "channel_id": "ch1",
        "content_type": "ad",
        "creative_id": "ad1",
        "audio_state": "AD_CONFIRMED",
        "provisional": prov,
    }


def test_wal_writer_and_concurrent_readonly_connection(tmp_path: Path):
    db = tmp_path / "data" / "ratings.db"
    st = Storage(db)
    st.insert_session("s1", 1_000_000)
    st.upsert_viewer_seconds([_vrow(100, "V1", "tv")])

    ro = open_readonly(db)
    try:
        rows = ro.execute("SELECT * FROM viewer_seconds WHERE session_id='s1'").fetchall()
        assert len(rows) == 1 and rows[0]["gaze_target"] == "tv"

        # Late backfill upsert replaces same PK row rather than duplicating
        st.upsert_viewer_seconds([_vrow(100, "V1", "phone", prov=False)])
        rows2 = ro.execute("SELECT gaze_target, provisional FROM viewer_seconds WHERE session_id='s1'").fetchall()
        assert len(rows2) == 1
        assert rows2[0]["gaze_target"] == "phone" and rows2[0]["provisional"] == 0

        # Read-only connection must refuse writes
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO sessions(session_id, started_at_ms, consent_ack) VALUES ('bad', 1, 1)")
    finally:
        ro.close()

    # Segment internal fields do not break SQL insert (only whitelisted columns)
    seg = {
        "segment_id": "seg_1",
        "start_ts_ms": 100_000,
        "end_ts_ms": 115_000,
        "content_type": "ad",
        "creative_id": "ad1",
        "title": "品牌A",
        "audio_state": "AD_CONFIRMED",
        "predicted_end_wall_ms": 115_000,  # internal field -> filtered by segment_to_row
    }
    assert "predicted_end_wall_ms" not in segment_to_row(seg)
    assert st.upsert_segments([seg], session_id="s1") == 1

    st.save_ad_report("ad_ev_1", {"creative_id": "ad1", "start_ts_ms": 100_000, "end_ts_ms": 115_000, "attention_rate_est": 0.8}, session_id="s1")
    reps = st.query_ad_reports(limit=5)
    assert len(reps) == 1 and reps[0]["metrics"]["attention_rate_est"] == 0.8

    csv1 = tmp_path / "vs.csv"
    csv2 = tmp_path / "seg.csv"
    assert st.export_csv("viewer_seconds", csv1, session_id="s1") == 1
    assert st.export_csv("playback_segments", csv2) == 1
    with open(csv1, encoding="utf-8") as f:
        r = list(csv.DictReader(f))
    assert len(r) == 1 and r[0]["gaze_target"] == "phone"
    with pytest.raises(ValueError):
        st.export_csv("model_calls_audit", tmp_path / "bad.csv")
    st.close()


def test_viewer_second_bool_to_int_conversion():
    r = viewer_second_to_row(_vrow(10, "V1", "tv", prov=False))
    assert r["present"] == 1 and r["provisional"] == 0
