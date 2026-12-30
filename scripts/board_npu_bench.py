"""On-device NPU latency/memory benchmark + real microphone capture test for PineaCAM.

Run via official maixpy-skill cli.py from vendor/pineacam-devkit (never directly via raw SSH alone):
    python3 -B skills/maixpy/scripts/maixpy_skill/cli.py run /abs/path/scripts/board_npu_bench.py --timeout 180

Hardware rules:
- Lazy `maix` imports inside functions only (Mac py_compile / import safe).
- Models loaded once with dual_buff=False, camera closed in finally, recorders closed via
  reset(False)+finish() (production MaixAudioSource.close()).
- Non-GUI: never opens display or writes audio files to disk.
- Outputs structured JSON on a single marker line: NPU_BENCH_JSON {...}
"""
from __future__ import annotations

import array
import gc
import json
import math
import os
import statistics
import sys
import time


def _mem_stats() -> tuple[float, float]:
    """Return (MemAvailable_MB, self_VmRSS_MB)."""
    avail_kb = 0
    rss_kb = 0
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for ln in f:
            if ln.startswith("MemAvailable:"):
                avail_kb = int(ln.split()[1])
    with open("/proc/self/status", "r", encoding="utf-8") as f:
        for ln in f:
            if ln.startswith("VmRSS:"):
                rss_kb = int(ln.split()[1])
    return round(avail_kb / 1024.0, 2), round(rss_kb / 1024.0, 2)


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(math.ceil(q * len(s))) - 1))
    return round(s[idx], 2)


def _timing_summary(vals_ms: list[float]) -> dict:
    return {
        "n": len(vals_ms),
        "mean_ms": round(statistics.fmean(vals_ms), 2) if vals_ms else 0.0,
        "p50_ms": _pct(vals_ms, 0.50),
        "p90_ms": _pct(vals_ms, 0.90),
        "min_ms": round(min(vals_ms), 2) if vals_ms else 0.0,
        "max_ms": round(max(vals_ms), 2) if vals_ms else 0.0,
    }


def _pcm_stats(pcm: bytes) -> dict:
    n_samples = len(pcm) // 2
    if n_samples == 0:
        return {"samples": 0, "peak": 0, "rms": 0.0, "rms_dbfs": -120.0}
    arr = array.array("h")
    arr.frombytes(pcm[: n_samples * 2])
    peak = max(abs(x) for x in arr)
    sq = 0.0
    for x in arr:
        sq += float(x) * float(x)
    rms = math.sqrt(sq / n_samples)
    dbfs = 20.0 * math.log10(rms / 32768.0) if rms > 1e-9 else -120.0
    return {
        "samples": n_samples,
        "peak": peak,
        "rms": round(rms, 1),
        "rms_dbfs": round(dbfs, 2),
    }


def run_benchmark() -> dict:
    result: dict = {"ok": False, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    avail0, rss0 = _mem_stats()
    result["mem_start"] = {"avail_mb": avail0, "rss_mb": rss0}

    from maix import camera, image, nn  # lazy board-only import
    from maix import time as mtime

    result["mem_after_import_maix"] = dict(zip(["avail_mb", "rss_mb"], _mem_stats()))

    models: dict = {}
    model_meta: list[dict] = []
    cam = None

    def bench_call(fn, warmup: int = 5, iters: int = 20) -> tuple[dict, float]:
        for _ in range(warmup):
            fn()
        ts = []
        for _ in range(iters):
            t0 = time.perf_counter()
            fn()
            ts.append((time.perf_counter() - t0) * 1000.0)
        avail_now, rss_now = _mem_stats()
        s = _timing_summary(ts)
        s["avail_mb_after"] = avail_now
        s["rss_mb_after"] = rss_now
        return s, s["mean_ms"]

    try:
        # 1. Load models sequentially to measure incremental memory footprints
        load_specs = [
            ("pose_yolo11n", lambda: nn.YOLO11(model="/root/models/yolo11n_pose.mud", dual_buff=False)),
            ("face_yolov8n", lambda: nn.YOLOv8(model="/root/models/yolov8n_face.mud", dual_buff=False)),
            ("face_landmarks", lambda: nn.FaceLandmarks(model="/root/models/face_landmarks.mud")),
        ]
        prev_avail = _mem_stats()[0]
        prev_rss = _mem_stats()[1]
        for name, ctor in load_specs:
            try:
                t0 = time.perf_counter()
                m = ctor()
                load_ms = (time.perf_counter() - t0) * 1000.0
                models[name] = m
                avail_now, rss_now = _mem_stats()
                model_meta.append({
                    "name": name,
                    "ok": True,
                    "load_ms": round(load_ms, 1),
                    "avail_mb_after_load": avail_now,
                    "avail_mb_delta_from_prev": round(avail_now - prev_avail, 2),
                    "rss_mb_after_load": rss_now,
                    "rss_mb_delta_from_prev": round(rss_now - prev_rss, 2),
                    "input_wh": [m.input_width(), m.input_height()],
                })
                prev_avail, prev_rss = avail_now, rss_now
            except Exception as e:
                model_meta.append({"name": name, "ok": False, "error": f"{type(e).__name__}: {e}"})

        result["core_models"] = model_meta
        result["mem_after_core_models_loaded"] = dict(zip(["avail_mb", "rss_mb"], _mem_stats()))

        # 2. Open camera at core model input size (640x480 RGB888)
        cw = models["pose_yolo11n"].input_width() if "pose_yolo11n" in models else 640
        ch = models["pose_yolo11n"].input_height() if "pose_yolo11n" in models else 480
        cam = camera.Camera(cw, ch, image.Format.FMT_RGB888)
        for _ in range(10):
            _ = cam.read()
            time.sleep(0.05)
        cam_read_ms = []
        for _ in range(20):
            t0 = time.perf_counter()
            _ = cam.read()
            cam_read_ms.append((time.perf_counter() - t0) * 1000.0)
        result["camera_640x480_read_timing"] = _timing_summary(cam_read_ms)

        frame = cam.read()

        # Per-model inference timings
        infer_res: dict = {}
        if "pose_yolo11n" in models:
            m = models["pose_yolo11n"]
            t, _ = bench_call(lambda: m.detect(frame, conf_th=0.5, iou_th=0.45, keypoint_th=0.5))
            objs = m.detect(frame, conf_th=0.5, iou_th=0.45, keypoint_th=0.5)
            t["live_persons_in_frame"] = len(objs)
            infer_res["pose_yolo11n"] = t

        face_objs_sample = []
        if "face_yolov8n" in models:
            m = models["face_yolov8n"]
            t, _ = bench_call(lambda: m.detect(frame, conf_th=0.35, iou_th=0.45))
            face_objs_sample = m.detect(frame, conf_th=0.35, iou_th=0.45)
            t["live_faces_in_frame"] = len(face_objs_sample)
            infer_res["face_yolov8n"] = t

        if "face_landmarks" in models:
            lm = models["face_landmarks"]
            if face_objs_sample:
                obj = face_objs_sample[0]
                img_std = lm.crop_image(frame, obj.x, obj.y, obj.w, obj.h, obj.points)
                input_source = "aligned_live_face"
            else:
                img_std = image.Image(lm.input_width(), lm.input_height(), bg=image.COLOR_BLACK)
                input_source = "synthetic_model_input_no_face_in_scene"
            if img_std is None:
                img_std = image.Image(lm.input_width(), lm.input_height(), bg=image.COLOR_BLACK)
                input_source = "synthetic_fallback_crop_failed"
            t_det, _ = bench_call(lambda: lm.detect(img_std, 0.5, True, False))
            t_crop, _ = bench_call(lambda: lm.crop_image(frame, 100, 100, 80, 80, [125, 125, 145, 125]), warmup=3, iters=15)
            t_det["input_source"] = input_source
            t_det["crop_image_only"] = t_crop
            infer_res["face_landmarks"] = t_det

        result["core_inference"] = infer_res

        # 3. Optional models loaded incrementally to measure extra memory & latency
        opt_meta: list[dict] = []
        prev_avail = _mem_stats()[0]
        prev_rss = _mem_stats()[1]
        for name, ctor in [
            ("emotion_7cls", lambda: nn.Classifier(model="/root/models/face_emotion.mud", dual_buff=False)),
            ("yolo11n_coco80", lambda: nn.YOLO11(model="/root/models/yolo11n.mud", dual_buff=False)),
        ]:
            try:
                t0 = time.perf_counter()
                m = ctor()
                load_ms = (time.perf_counter() - t0) * 1000.0
                models[name] = m
                avail_now, rss_now = _mem_stats()
                opt_meta.append({
                    "name": name, "ok": True, "load_ms": round(load_ms, 1),
                    "avail_mb_after_load": avail_now,
                    "avail_mb_delta_from_prev": round(avail_now - prev_avail, 2),
                    "rss_mb_after_load": rss_now,
                    "rss_mb_delta_from_prev": round(rss_now - prev_rss, 2),
                })
                prev_avail, prev_rss = avail_now, rss_now
            except Exception as e:
                opt_meta.append({"name": name, "ok": False, "error": f"{type(e).__name__}: {e}"})
        result["optional_models"] = opt_meta

        opt_infer: dict = {}
        if "emotion_7cls" in models:
            em = models["emotion_7cls"]
            g = image.Image(em.input_width(), em.input_height(), bg=image.COLOR_BLACK).to_format(image.Format.FMT_GRAYSCALE)
            t, _ = bench_call(lambda: em.classify(g, softmax=True))
            t["input_wh"] = [em.input_width(), em.input_height()]
            t["labels"] = list(em.labels)
            opt_infer["emotion_7cls"] = t

        if "yolo11n_coco80" in models:
            y = models["yolo11n_coco80"]
            t, _ = bench_call(lambda: y.detect(frame, conf_th=0.35, iou_th=0.45))
            lbls = list(y.labels)
            t["has_cell_phone_label"] = ("cell phone" in lbls)
            t["has_tv_label"] = ("tv" in lbls)
            t["has_person_label"] = ("person" in lbls)
            t["cell_phone_label_id"] = lbls.index("cell phone") if "cell phone" in lbls else -1
            t["tv_label_id"] = lbls.index("tv") if "tv" in lbls else -1
            opt_infer["yolo11n_coco80"] = t
        result["optional_inference"] = opt_infer

        result["mem_all_5_models_loaded"] = dict(zip(["avail_mb", "rss_mb"], _mem_stats()))

        # 4. Combined pipeline benchmarks (live camera read each frame)
        def run_combo(use_full5: bool, n: int = 25) -> dict:
            ts = []
            min_avail = _mem_stats()[0]
            crops_ms = []
            for _ in range(n):
                t0 = time.perf_counter()
                im = cam.read()
                if "pose_yolo11n" in models:
                    models["pose_yolo11n"].detect(im, conf_th=0.5, iou_th=0.45, keypoint_th=0.5)
                if use_full5 and "yolo11n_coco80" in models:
                    models["yolo11n_coco80"].detect(im, conf_th=0.35, iou_th=0.45)
                faces = models["face_yolov8n"].detect(im, conf_th=0.35, iou_th=0.45) if "face_yolov8n" in models else []
                for i in range(min(2, len(faces))):
                    obj = faces[i]
                    tc0 = time.perf_counter()
                    cs = models["face_landmarks"].crop_image(im, obj.x, obj.y, obj.w, obj.h, obj.points)
                    if cs is not None:
                        if use_full5 and "emotion_7cls" in models:
                            em = models["emotion_7cls"]
                            g = cs.to_format(image.Format.FMT_GRAYSCALE)
                            if g.width() != em.input_width() or g.height() != em.input_height():
                                g = g.resize(em.input_width(), em.input_height())
                            em.classify(g, softmax=True)
                    crops_ms.append((time.perf_counter() - tc0) * 1000.0)
                ts.append((time.perf_counter() - t0) * 1000.0)
                min_avail = min(min_avail, _mem_stats()[0])
            s = _timing_summary(ts)
            s["fps_from_mean"] = round(1000.0 / s["mean_ms"], 2) if s["mean_ms"] > 0 else 0.0
            s["min_avail_mb_during_loop"] = min_avail
            if crops_ms:
                s["per_face_crop_emotion_avg_ms"] = round(statistics.fmean(crops_ms), 2)
            return s

        try:
            result["combo_core_3models_live_cam"] = run_combo(False, n=25)
        except Exception as e:
            result["combo_core_3models_live_cam"] = {"error": f"{type(e).__name__}: {e}"}
        try:
            result["combo_full_5models_live_cam"] = run_combo(True, n=25)
        except Exception as e:
            result["combo_full_5models_live_cam"] = {"error": f"{type(e).__name__}: {e}"}

    finally:
        # Close camera cleanly
        if cam is not None:
            try:
                if hasattr(cam, "close"):
                    cam.close()
            except Exception as e:
                result["cam_close_err"] = str(e)
            cam = None
        result["mem_after_cam_closed_before_del_models"] = dict(zip(["avail_mb", "rss_mb"], _mem_stats()))
        # Release model references & GC
        models.clear()
        gc.collect()
        time.sleep(0.5)
        result["mem_after_models_cleared_gc"] = dict(zip(["avail_mb", "rss_mb"], _mem_stats()))

    # 5. Microphone real capture test using production MaixAudioSource (loaded from /tmp/tv_bench_deps)
    mic_res: dict = {"maix_audio_methods": None}
    src_mod = None
    try:
        if "/tmp/tv_bench_deps" not in sys.path:
            sys.path.insert(0, "/tmp/tv_bench_deps")
        import importlib
        src_mod = importlib.import_module("audio_capture")
    except Exception as e:
        mic_res["import_error"] = f"{type(e).__name__}: {e}"

    if src_mod is not None:
        # 5a. Ambient 1.2s non-blocking capture via production adapter
        s1 = src_mod.MaixAudioSource(sample_rate=48000, volume=100)
        try:
            s1.open()
            mic_res["recorder_methods"] = sorted([x for x in dir(s1._rec) if not x.startswith("_")])
            mic_res["has_close_method_on_recorder"] = hasattr(s1._rec, "close")
            pcm_buf = bytearray()
            t0 = time.perf_counter()
            total_frames = 0
            polls = 0
            while (time.perf_counter() - t0) < 1.2:
                polls += 1
                chunk, frames = s1.read_available_chunk(max_ms=50)
                if frames > 0:
                    pcm_buf.extend(chunk)
                    total_frames += frames
                else:
                    time.sleep(0.02)
            wall_s = time.perf_counter() - t0
            st = _pcm_stats(bytes(pcm_buf))
            mic_res["ambient_capture"] = {
                "ok": True, "wall_s": round(wall_s, 3), "actual_frames": total_frames,
                "sample_rate": s1.sample_rate,
                "audio_seconds_by_frames": round(total_frames / float(s1.sample_rate), 3),
                "poll_count": polls, **st,
            }
        except Exception as e:
            import traceback
            mic_res["ambient_capture"] = {"ok": False, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-600:]}
        finally:
            s1.close()
            mic_res["ambient_closed_rec_is_none"] = (s1._rec is None)

        # 5c. Reopen third session to verify close() truly released codec capture
        s3 = src_mod.MaixAudioSource(sample_rate=48000, volume=100)
        try:
            s3.open()
            pcm_buf = bytearray()
            t0 = time.perf_counter()
            total_frames = 0
            while (time.perf_counter() - t0) < 0.5:
                chunk, frames = s3.read_available_chunk(max_ms=50)
                if frames > 0:
                    pcm_buf.extend(chunk)
                    total_frames += frames
                else:
                    time.sleep(0.02)
            mic_res["reopen_capture"] = {
                "ok": total_frames > 0, "actual_frames": total_frames,
                "audio_seconds_by_frames": round(total_frames / float(s3.sample_rate), 3),
            }
        except Exception as e:
            mic_res["reopen_capture"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            s3.close()

    result["microphone_test"] = mic_res
    result["mem_final_end_of_script"] = dict(zip(["avail_mb", "rss_mb"], _mem_stats()))
    result["ok"] = True
    return result


if __name__ == "__main__":
    try:
        out = run_benchmark()
    except Exception as e:
        import traceback
        out = {"ok": False, "fatal_error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-2000:]}
    print("NPU_BENCH_JSON " + json.dumps(out, ensure_ascii=False), flush=True)
