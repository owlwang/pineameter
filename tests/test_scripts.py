from __future__ import annotations
import re

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import wave

import pytest

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _build(tmp_path: Path, name: str = "pkg") -> Path:
    from scripts.build_bundle import build_bundle
    out = tmp_path / name
    info = build_bundle(out, root=ROOT)
    assert info["files"] == ["app.yaml", "icon.png", "main.py"]
    return out


def test_build_bundle_valid_three_files_and_standalone_execution(tmp_path: Path):
    pkg = _build(tmp_path)
    lines = (pkg / "app.yaml").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "id: tv_ratings" and "icon: icon.png" in lines

    # 1) Running bundle directly outside repo cwd on Mac -> loads all modules cleanly and hits non-board guard (exit code 2)
    run = subprocess.run([PY, str(pkg / "main.py")], cwd=str(tmp_path), capture_output=True, text=True, timeout=30)
    assert run.returncode == 2, f"stdout={run.stdout} stderr={run.stderr}"
    assert "PineaCAM board runtime" in run.stdout
    assert run.stderr.strip() == ""  # no ImportError/NameError during load of all 15 modules!

    # 2) Import bundle without executing __main__ (spec name not __main__) and use embedded pure logic from clean cwd
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('custom_bundle_entry', {str(pkg / 'main.py')!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "import tv_board.acr_client as ac\n"
        "import tv_board.config as cfg\n"
        "import tv_board.fusion as fus\n"
        "sig = ac.build_signature('my_access_key', 'my_access_secret', 'audio', 1700000000)\n"
        "assert sig == 'irNCGbn6nK9yf/ZS3hEmTQX3X2o='\n"
        "s = cfg.load_default_settings()\n"
        "assert s['vlm']['model_fast'] == 'MiniCPM-V-4.7-1B'\n"
        "prompts_ok = hasattr(sys.modules['tv_board']._embedded, 'PROMPTS')\n"
        "import tv_board\n"
        "assert 'audience_verify_zh' in tv_board._embedded.PROMPTS\n"
        "assert 'index.html' in tv_board._embedded.WEB_ASSETS\n"
        "assert fus.FusionConfig().non_tv_hysteresis_bins == 2\n"
        "print('BUNDLE_STANDALONE_OK')\n"
    )
    res = subprocess.run([PY, "-c", code], cwd=str(tmp_path), capture_output=True, text=True, timeout=30)
    assert res.returncode == 0 and "BUNDLE_STANDALONE_OK" in res.stdout, f"{res.stdout}\n{res.stderr}"


def test_build_bundle_detects_unregistered_module_and_secret_injection(tmp_path: Path):
    from scripts.build_bundle import BuildError, build_bundle

    # Secret literal injection into web asset gets caught by scanner
    root_copy = tmp_path / "root_copy"
    shutil.copytree(ROOT / "board", root_copy / "board")
    shutil.copytree(ROOT / "configs", root_copy / "configs")
    web = root_copy / "board" / "src" / "web_assets" / "index.html"
    web.write_text(web.read_text() + "\n<!-- sk-" "live12345678901234567890abcdef" " -->\n")
    with pytest.raises(BuildError) as ei:
        build_bundle(tmp_path / "bad_secret", root=root_copy)
    assert "forbidden secret" in str(ei.value)

    # Add unregistered .py module -> build fails loudly instead of silently omitting code
    (root_copy / "board" / "src" / "extra_new_module.py").write_text("X = 1\n")
    web.write_text("<html></html>")
    with pytest.raises(BuildError) as ei2:
        build_bundle(tmp_path / "bad_mod", root=root_copy)
    assert "extra_new_module" in str(ei2.value)


def test_board_tool_check_package_offline_cli(tmp_path: Path):
    pkg = _build(tmp_path)
    ok = subprocess.run([PY, str(ROOT / "scripts" / "board_tool.py"), "check-package", "--package-dir", str(pkg)], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr

    bad = tmp_path / "bad_pkg"
    shutil.copytree(pkg, bad)
    y = bad / "app.yaml"
    y.write_text(y.read_text().replace("id: tv_ratings", "id: wrong_id"), encoding="utf-8")
    fail = subprocess.run([PY, str(ROOT / "scripts" / "board_tool.py"), "check-package", "--package-dir", str(bad)], capture_output=True, text=True)
    assert fail.returncode == 1
    # Non-interactive remote install must refuse to run (safety guard)
    non_tty = subprocess.run([PY, str(ROOT / "scripts" / "board_tool.py"), "install", "--package-dir", str(pkg)], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    assert non_tty.returncode != 0 and "交互式终端" in (non_tty.stderr + non_tty.stdout)


def test_make_pseudo_tv_schedule_contiguous_and_complete_assets(tmp_path: Path):
    from scripts.make_pseudo_tv import build_schedule, default_manifest

    m = default_manifest()
    sched = build_schedule(m["channels"], total_duration_ms=m["total_duration_ms"], block_target_ms=m["block_target_ms"], seed=42)
    tl = sched["timeline"]
    assert tl[0]["start_offset_ms"] == 0 and tl[-1]["end_offset_ms"] == 120000
    for i in range(len(tl)):
        assert tl[i]["end_offset_ms"] == tl[i]["start_offset_ms"] + tl[i]["duration_ms"]
        if i > 0:
            assert tl[i]["start_offset_ms"] == tl[i - 1]["end_offset_ms"]
        if i < len(tl) - 1:
            assert tl[i]["partial"] is False and tl[i]["duration_ms"] == tl[i]["full_asset_duration_ms"]
            assert tl[i]["source_offset_ms"] == 0

    ads = [s for s in tl if s["content_type"] == "ad"]
    assert len(ads) >= 3
    assert any(a["in_library"] is False for a in ads)  # held-out negative ad present
    assert len(sched["channel_switches"]) >= 2  # switches between chA and chB simulated

    # CLI offline JSON generation
    out_json = tmp_path / "sched.json"
    r = subprocess.run([PY, str(ROOT / "scripts" / "make_pseudo_tv.py"), "--out-json", str(out_json)], capture_output=True, text=True)
    assert r.returncode == 0 and out_json.exists()
    data = json.loads(out_json.read_text())
    assert data["total_duration_ms"] == 120000


def test_evaluate_metrics_and_cli_markdown_output(tmp_path: Path):
    from scripts.evaluate import confusion_metrics, interval_iou, score_ad_events

    assert interval_iou(0, 100, 50, 150) == pytest.approx(50 / 150)
    gt = [
        {"creative_id": "a1", "start_ts_ms": 10000, "end_ts_ms": 25000},
        {"creative_id": "a2", "start_ts_ms": 40000, "end_ts_ms": 55000},
        {"creative_id": "a3", "start_ts_ms": 70000, "end_ts_ms": 85000},
    ]
    pred = [
        {"creative_id": "a1", "start_ts_ms": 11000, "end_ts_ms": 26000},  # match, start err 1s
        {"creative_id": "a2", "start_ts_ms": 52000, "end_ts_ms": 67000},  # inter 3s / union 27s IoU=0.111<0.3, start diff 12s>3s -> NOT matched
        {"creative_id": "a9", "start_ts_ms": 90000, "end_ts_ms": 105000},  # wrong id -> FP
    ]
    s = score_ad_events(gt, pred)
    assert s["tp"] == 1 and s["fp"] == 2 and s["fn"] == 2
    assert s["precision"] == pytest.approx(1 / 3, abs=1e-4)
    assert s["recall"] == pytest.approx(1 / 3, abs=1e-4)
    assert s["start_err_p50_s"] == 1.0

    cm = confusion_metrics(["sit", "sit", "stand", "stand"], ["sit", "stand", "stand", "stand"], ["sit", "stand"])
    # sit: TP1 FP0 FN1 -> P1 R0.5 F1=0.6667; stand: TP2 FP1 FN0 -> P0.6667 R1 F1=0.8 -> macro ~0.7333
    assert cm["per_label"]["sit"]["f1"] == pytest.approx(0.6667)
    assert cm["per_label"]["stand"]["f1"] == pytest.approx(0.8)
    assert cm["macro_f1"] == pytest.approx(0.7333, abs=1e-3)

    in_json = tmp_path / "eval.json"
    in_json.write_text(json.dumps({"gt_ads": gt, "pred_ads": pred}, ensure_ascii=False))
    out_md = tmp_path / "EVALUATION.md"
    r = subprocess.run([PY, str(ROOT / "scripts" / "evaluate.py"), "--input", str(in_json), "--out", str(out_md)], capture_output=True, text=True)
    assert r.returncode == 0
    md = out_md.read_text(encoding="utf-8")
    assert "0.3333" in md and "NaN" not in md


def test_acr_bootstrap_dry_run_probes_local_wav_duration(tmp_path: Path):
    from scripts.acr_bootstrap import ManifestError, build_plan

    wav_path = tmp_path / "ad.wav"
    # 1.5s at 16kHz = 24000 samples
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x10\x00" * 24000)

    manifest = {
        "file_bucket": {
            "name": "test_ads",
            "files": [{"path": "ad.wav", "creative_id": "c_ad1", "kind": "ad", "brand": "B1", "duration_s": 999}],
        },
        "live_bucket": {
            "name": "test_live",
            "channels": [{"title": "测试台", "url": "http://127.0.0.1:9000/live.m3u8"}],
        },
    }
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    # WAV actual duration overrides stale duration_s=999 in manifest
    plan = build_plan(manifest, tmp_path)
    assert plan["mode"] == "plan_only_no_network"
    assert plan["files_to_upload"][0]["duration_s"] == 1.5
    assert plan["avr_project"]["type"] == "AVR" and plan["lcd_project"]["type"] == "LCD"

    r = subprocess.run([PY, str(ROOT / "scripts" / "acr_bootstrap.py"), "--manifest", str(mpath)], capture_output=True, text=True)
    assert r.returncode == 0 and "plan_only_no_network" in r.stdout

    # --apply without token refuses cleanly without making network calls
    r_apply = subprocess.run([PY, str(ROOT / "scripts" / "acr_bootstrap.py"), "--manifest", str(mpath), "--apply"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "")})
    assert r_apply.returncode != 0


def test_board_tool_remote_scripts_have_required_imports():
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "scripts" / "board_tool.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_remote_call":
            try:
                script = eval(compile(ast.Expression(node.args[0]), "<remote>", "eval"), {"__builtins__": {}}, {"APP_ID": "tv_ratings"})
            except Exception:
                continue
            compile(script, "<remote_script>", "exec")
            if "subprocess." in script:
                assert re.search(r"(?m)^\s*import\s+[^\n]*\bsubprocess\b", script) or re.search(r"(?m)^\s*from\s+subprocess\s+import", script), "remote script uses subprocess without importing it"
            found += 1
    assert found >= 3, f"expected >=3 remote scripts checked, got {found}"


def test_gt_template_json_valid_and_labels_match_script():
    import json
    from pathlib import Path
    p = Path(__file__).resolve().parents[1] / "configs" / "gt_action_script_template.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d["duration_s"] == 180
    assert len(d["steps"]) == 6
    allowed_g = set(d["labels"]["gaze_target"])
    allowed_p = set(d["labels"]["posture"])
    for s in d["steps"]:
        assert s["gaze_target"] in allowed_g and s["posture"] in allowed_p
