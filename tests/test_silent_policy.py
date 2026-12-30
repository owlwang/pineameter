"""Silent-operation guard: user explicitly forbade making any noise on the board (2026-12-28).

Guarantees:
- Benchmark/diagnostic scripts never invoke speaker playback (`aplay`, `speaker-test`, `audio.Player`).
- Board runtime pure-logic modules never call `aplay` directly.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_benchmark_script_has_no_speaker_playback():
    src = (ROOT / "scripts" / "board_npu_bench.py").read_text(encoding="utf-8")
    for token in ("aplay", "speaker-test", "audio.Player", "paplay"):
        assert token not in src, f"Forbidden speaker playback token in benchmark script: {token}"


def test_board_src_modules_do_not_call_aplay_directly():
    for py in (ROOT / "board" / "src").glob("*.py"):
        txt = py.read_text(encoding="utf-8")
        assert '"aplay"' not in txt and "'aplay'" not in txt, f"{py.name} invokes aplay directly"


def test_maix_audio_source_close_uses_reset_and_finish():
    txt = (ROOT / "board" / "src" / "audio_capture.py").read_text(encoding="utf-8")
    assert "self._rec.finish()" in txt and "self._rec.reset(False)" in txt
