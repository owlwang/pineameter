from __future__ import annotations

"""Local-only face enrollment/recognition and monocular depth distance (lazy maix loading).

Privacy & storage rules:
- Face feature library (.bin) is saved ONLY on the board under data_dir with mode 0600 and never uploaded.
- Labels are plain member names chosen at first enrollment; 'unknown' (labels[0]) is never treated as a member.
- Distance uses preinstalled nn.YOLO26Depth (meters); optional power calibration d_true = exp(a*ln(d_raw)+b).
"""

import json
import math
import os
from pathlib import Path
import time
from typing import Any, Mapping


def is_known_label(label: Any) -> bool:
    if label is None:
        return False
    s = str(label).strip()
    return bool(s) and s.lower() != "unknown"


def fit_power_calib(pairs: list[tuple[float, float]]) -> tuple[float, float]:
    """Fit d_true = exp(a * ln(d_raw) + b) -> ln(true) = a*ln(raw) + b via least squares."""
    clean = [(float(r), float(t)) for r, t in pairs if float(r) > 0 and float(t) > 0 and math.isfinite(float(r)) and math.isfinite(float(t))]
    if not clean:
        raise ValueError("至少提供一组正数 (实测深度, 真实距离) 标定点")
    if len(clean) == 1:
        r, t = clean[0]
        return 1.0, math.log(t) - math.log(r)
    xs = [math.log(r) for r, _ in clean]
    ys = [math.log(t) for _, t in clean]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    a = (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var) if var > 1e-9 else 1.0
    a = max(0.2, min(5.0, a))
    b = my - a * mx
    return a, b


def apply_power_calib(d_raw: float | None, a: float = 1.0, b: float = 0.0) -> float | None:
    if d_raw is None:
        return None
    try:
        dr = float(d_raw)
    except Exception:
        return None
    if dr <= 0 or not math.isfinite(dr):
        return None
    val = math.exp(float(a) * math.log(dr) + float(b))
    if not math.isfinite(val) or val <= 0:
        return None
    return round(max(0.2, min(10.0, val)), 2)


def match_box_to_person(box_xywh: tuple[float, float, float, float], people: list[Mapping[str, Any]]) -> str | None:
    """Assign a face box (in source image pixels) to the best containing/closest person box."""
    fx, fy, fw, fh = box_xywh
    cx, cy = fx + fw / 2.0, fy + fh / 2.0
    best_vid, best_d = None, float("inf")
    for p in people:
        pb = p.get("box")
        if not pb or len(pb) != 4:
            continue
        px, py, pw, ph = pb
        inside = (px - fw * 0.4 <= cx <= px + pw + fw * 0.4) and (py - fh <= cy <= py + ph * 0.85)
        if inside:
            pcx, pcy = px + pw / 2.0, py + ph * 0.3
            d = math.hypot(cx - pcx, cy - pcy)
            if d < best_d:
                best_d, best_vid = d, str(p.get("id"))
    return best_vid


class LocalEnricher:
    """Wraps nn.FaceRecognizer and nn.YOLO26Depth with an injectable backend for tests."""

    def __init__(
        self,
        data_dir: str | Path,
        face_enabled: bool = True,
        depth_enabled: bool = True,
        face_detect_model: str = "/root/models/yolov8n_face.mud",
        face_feature_model: str = "/root/models/insghtface_webface_r50.mud",
        depth_model: str = "/root/models/yolo26n_depth_640x480.mud",
        compare_th: float = 0.85,
        backend: Any | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.face_bin_path = self.data_dir / "local_faces.bin"
        self.meta_path = self.data_dir / "local_faces_meta.json"
        self.calib_path = self.data_dir / "distance_calib.json"
        self.face_enabled = bool(face_enabled)
        self.depth_enabled = bool(depth_enabled)
        self.face_detect_model = face_detect_model
        self.face_feature_model = face_feature_model
        self.depth_model_path = depth_model
        self.compare_th = float(compare_th)
        self._backend = backend  # object exposing recognizer() / depth_model() factories or direct models
        self._fr = None
        self._dm = None
        self._init_tried = False
        self.available = True
        self.init_error = ""
        self.cal_a = 1.0
        self.cal_b = 0.0
        self._pending_enroll: dict[str, Any] | None = None
        self.enroll_status: dict[str, Any] = {"state": "idle", "detail": "尚未录入"}
        self.last_center_raw_m: float | None = None
        self.tilt_depth_adjuster = None  # optional callable(raw_d, cx, cy, fw, fh) -> adjusted depth m
        self._load_calib()

    def _load_calib(self) -> None:
        try:
            if self.calib_path.is_file():
                d = json.loads(self.calib_path.read_text(encoding="utf-8"))
                self.cal_a = float(d.get("cal_a", 1.0))
                self.cal_b = float(d.get("cal_b", 0.0))
        except Exception:
            pass

    def _ensure_models(self) -> bool:
        if self._init_tried:
            return self._fr is not None or self._dm is not None
        self._init_tried = True
        try:
            if self._backend is not None:
                # Backend injection: use provided recognizer/depth objects
                self._fr = self._backend.get("recognizer") if isinstance(self._backend, dict) else getattr(self._backend, "recognizer", None)
                self._dm = self._backend.get("depth") if isinstance(self._backend, dict) else getattr(self._backend, "depth", None)
            else:
                from maix import nn  # lazy hardware-only import

                if self.face_enabled:
                    self._fr = nn.FaceRecognizer(detect_model=self.face_detect_model, feature_model=self.face_feature_model, dual_buff=False)
                if self.depth_enabled:
                    self._dm = nn.YOLO26Depth(model=self.depth_model_path, dual_buff=False)
            if self._fr is not None and self.face_bin_path.is_file():
                try:
                    self._fr.load_faces(str(self.face_bin_path))
                    os.chmod(self.face_bin_path, 0o600)
                except Exception as exc:
                    self.init_error = "load_faces: " + str(exc)[:80]
            self.available = self._fr is not None or self._dm is not None
            return self.available
        except Exception as exc:
            self.init_error = type(exc).__name__ + ": " + str(exc)[:120]
            self.available = False
            self._fr = None
            self._dm = None
            return False

    def list_labels(self) -> list[str]:
        if self._fr is None:
            return []
        try:
            return [str(x) for x in self._fr.labels if is_known_label(x)]
        except Exception:
            return []

    def _save_face_lib(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        labels = self.list_labels()
        if labels:
            self._fr.save_faces(str(self.face_bin_path))
            os.chmod(self.face_bin_path, 0o600)
        elif self.face_bin_path.exists():
            self.face_bin_path.unlink()
        meta = {"labels": labels, "updated_at": int(time.time()), "note": "local-only face feature lib (0600), never uploaded"}
        tmp = self.meta_path.with_name(self.meta_path.name + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.meta_path)

    def request_enroll(self, label: str, replace: bool = True, timeout_s: float = 20.0) -> dict[str, Any]:
        s = str(label or "").strip()
        if not s or len(s) > 32 or any(ord(c) < 32 for c in s):
            return {"ok": False, "error": "标签需为 1–32 个字符的有效文本"}
        if s.lower() == "unknown":
            return {"ok": False, "error": "unknown 是系统保留标签，请换一个成员名字"}
        self.request_enroll_now = time.monotonic()
        self._pending_enroll = {
            "label": s,
            "replace": bool(replace),
            "expires_mono": time.monotonic() + max(3.0, min(60.0, float(timeout_s))),
        }
        self.enroll_status = {"state": "pending", "label": s, "detail": f"请在 20 秒内面对镜头，尽量保持画面只有一人"}
        return {"ok": True, "enroll_status": dict(self.enroll_status)}

    def remove_label(self, label: str) -> dict[str, Any]:
        self._ensure_models()
        if self._fr is None:
            return {"ok": False, "error": "本地人脸识别模型未加载"}
        s = str(label or "").strip()
        try:
            removed = False
            try:
                self._fr.remove_face(label=s)
                removed = True
            except Exception:
                removed = False
            if not removed:
                # Fallback: idx is 0-based into enrolled face library (excluding labels[0]='unknown')
                enrolled = self.list_labels()
                for idx, lb in enumerate(enrolled):
                    if lb == s:
                        self._fr.remove_face(idx)
                        break
            self._save_face_lib()
            return {"ok": True, "labels": self.list_labels()}
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__ + ": " + str(exc)[:80]}

    def clear_all(self) -> dict[str, Any]:
        self._ensure_models()
        if self._fr is None:
            return {"ok": False, "error": "本地人脸识别模型未加载"}
        try:
            # Official pattern: labels[0] is 'unknown', remove index 0 repeatedly
            for _ in range(max(0, len(list(getattr(self._fr, "labels", []))) - 1)):
                self._fr.remove_face(0)
            self._save_face_lib()
            return {"ok": True, "labels": self.list_labels()}
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__ + ": " + str(exc)[:80]}

    def set_calib(self, cal_a: float, cal_b: float) -> None:
        self.cal_a = float(cal_a)
        self.cal_b = float(cal_b)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.calib_path.with_name(self.calib_path.name + ".tmp")
        tmp.write_text(json.dumps({"cal_a": self.cal_a, "cal_b": self.cal_b}, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.calib_path)

    def measure_center_raw_m(self, frame: Any) -> float | None:
        """Compute raw center distance from a frame on demand (CPU get_distance on fresh tensor)."""
        if frame is None or not hasattr(frame, "width") or not self._ensure_models() or self._dm is None:
            return None
        try:
            fit_arg = self._fit_contain() if self._backend is None else None
            dt = self._dm.get_depth(frame, fit_arg)
            if dt is None:
                return None
            cr = float(self._dm.get_distance(dt, int(frame.width()) // 2, int(frame.height()) // 2, int(frame.width()), int(frame.height()), fit_arg))
            if math.isfinite(cr) and cr > 0:
                self.last_center_raw_m = cr
                return cr
        except Exception:
            pass
        return None

    def calibrate_to_true(self, true_distance_m: float) -> dict[str, Any]:
        """1-point calibration anchored on last measured center raw depth (keeps current slope a)."""
        t = float(true_distance_m)
        if t <= 0.3 or t > 15:
            return {"ok": False, "error": "真实距离需在 0.3–15 米之间"}
        if self.last_center_raw_m is None or self.last_center_raw_m <= 0:
            return {"ok": False, "error": "暂无当前中心深度读数，请让镜头对准约 0.5–5 米内场景后先测一次"}
        raw = self.last_center_raw_m
        # d_true = exp(a*ln(raw)+b) -> pick new b holding current slope a: b = ln(t) - a*ln(raw)
        b_new = math.log(t) - self.cal_a * math.log(raw)
        self.set_calib(self.cal_a, b_new)
        cal_now = apply_power_calib(raw, self.cal_a, self.cal_b)
        return {"ok": True, "cal_a": round(self.cal_a, 4), "cal_b": round(self.cal_b, 4), "raw_m": round(raw, 3), "now_calibrated_m": cal_now}

    def fit_calib_pairs(self, pairs: list) -> dict[str, Any]:
        try:
            pp = [(float(p[0]), float(p[1])) for p in pairs]
            a, b = fit_power_calib(pp)
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:120]}
        self.set_calib(a, b)
        return {"ok": True, "cal_a": round(a, 4), "cal_b": round(b, 4)}

    def reload_models(self) -> dict[str, Any]:
        """Drop loaded NPU handles and reload (plus face library from disk) after an NPU-slice switch."""
        if self._fr is not None and self.list_labels():
            try:
                self._save_face_lib()
            except Exception:
                pass
        self._fr = None
        self._dm = None
        self._init_tried = False
        self.available = True
        self.init_error = ""
        try:
            import gc

            gc.collect()
        except Exception:
            pass
        time.sleep(0.2)
        ok = self._ensure_models()
        return {
            "ok": bool(ok),
            "available": bool(self.available),
            "init_error": self.init_error,
            "labels": self.list_labels(),
        }

    def status_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "init_error": self.init_error,
            "labels": self.list_labels(),
            "enroll_status": dict(self.enroll_status),
            "cal_a": round(self.cal_a, 4),
            "cal_b": round(self.cal_b, 4),
            "last_center_raw_m": round(self.last_center_raw_m, 3) if self.last_center_raw_m is not None else None,
            "face_storage": str(self.face_bin_path),
        }

    def process_frame(self, frame: Any, people: list[dict], now_mono: float) -> dict[str, dict]:
        """Called on sampling ticks. Returns {viewer_key: {member_label, face_score, distance_m, raw_distance_m}}."""
        out: dict[str, dict] = {}
        if frame is None or not hasattr(frame, "width") or not people:
            return out
        if not self._ensure_models():
            return out
        fw = int(frame.width())
        fh = int(frame.height())

        # 1) Enrollment or library recognition
        face_objs = None
        should_rec = (self._pending_enroll is not None) or (self._fr is not None and len(self.list_labels()) > 0)
        if self._fr is not None and should_rec:
            try:
                face_objs = list(self._fr.recognize(frame, 0.5, 0.45, self.compare_th, True, False))
            except Exception as exc:
                self.enroll_status = {"state": "error", "detail": "recognize 异常: " + str(exc)[:80]}

        if self._pending_enroll is not None and self._fr is not None:
            pen = self._pending_enroll
            done = False
            if face_objs:
                # Pick largest face in frame (closest person)
                best = max(face_objs, key=lambda o: int(getattr(o, "w", 0)) * int(getattr(o, "h", 0)))
                lbl = pen["label"]
                try:
                    if pen["replace"] and lbl in self.list_labels():
                        self.remove_label(lbl)
                    self._fr.add_face(best, lbl)
                    self._save_face_lib()
                    self.enroll_status = {
                        "state": "success",
                        "label": lbl,
                        "detail": f"已录入本地人脸库：{lbl}（当前已录 {len(self.list_labels())} 人）",
                        "ts": int(time.time()),
                    }
                    done = True
                    # Re-run recognition once so the very same enrollment frame maps the new member label immediately
                    try:
                        face_objs = list(self._fr.recognize(frame, 0.5, 0.45, self.compare_th, True, False))
                    except Exception:
                        face_objs = []
                except Exception as exc:
                    self.enroll_status = {"state": "error", "detail": "保存人脸库失败: " + str(exc)[:80]}
                    done = True
            if done:
                self._pending_enroll = None
            elif now_mono >= pen["expires_mono"]:
                self.enroll_status = {"state": "timeout_no_face", "label": pen["label"], "detail": "20秒内未在镜头中检测到清晰人脸，请靠近镜头重试"}
                self._pending_enroll = None

        # Map known faces and face boxes to tracked viewers
        vid_label: dict[str, tuple[str, float]] = {}
        vid_face_center: dict[str, tuple[int, int]] = {}
        if face_objs:
            for o in face_objs:
                ob = (float(o.x), float(o.y), float(o.w), float(o.h))
                vid = match_box_to_person(ob, people)
                if not vid:
                    continue
                cx, cy = int(o.x + o.w // 2), int(o.y + o.h // 2)
                vid_face_center[vid] = (cx, cy)
                cid = int(getattr(o, "class_id", 0))
                try:
                    lb = str(self._fr.labels[cid])
                except Exception:
                    lb = None
                if is_known_label(lb):
                    sc = float(getattr(o, "score", 0.0) or 0.0)
                    prev = vid_label.get(vid)
                    if prev is None or sc > prev[1]:
                        vid_label[vid] = (str(lb), sc)

        # 2) Depth map once -> CPU get_distance per viewer point
        depth_t = None
        if self._dm is not None and self.depth_enabled:
            fit_arg = self._fit_contain() if self._backend is None else None
            try:
                depth_t = self._dm.get_depth(frame, fit_arg)
            except Exception:
                depth_t = None

        for p in people:
            vid = str(p.get("id"))
            pb = p.get("box") or (0, 0, 0, 0)
            px, py, pw, ph = pb
            cx, cy = vid_face_center.get(vid, (int(px + pw * 0.5), int(py + ph * 0.25)))
            raw_d = None
            cal_d = None
            if depth_t is not None:
                try:
                    raw_d = float(self._dm.get_distance(depth_t, cx, cy, fw, fh, fit_arg))
                    eff_d = raw_d
                    adj = getattr(self, "tilt_depth_adjuster", None)
                    if adj is not None:
                        try:
                            cand = float(adj(raw_d, cx, cy, fw, fh))
                            if math.isfinite(cand) and cand > 0:
                                eff_d = cand
                        except Exception:
                            eff_d = raw_d
                    cal_d = apply_power_calib(eff_d, self.cal_a, self.cal_b)
                except Exception:
                    raw_d, cal_d = None, None
            known = vid_label.get(vid)
            out[vid] = {
                "member_label": known[0] if known else None,
                "face_score": round(known[1], 3) if known else None,
                "distance_m": cal_d,
                "raw_distance_m": round(raw_d, 3) if (raw_d is not None and math.isfinite(raw_d)) else None,
            }
        if people and out:
            # Center-of-frame reference measurement for calibration anchor
            center_pt = (fw // 2, fh // 2)
            if depth_t is not None:
                try:
                    cr = float(self._dm.get_distance(depth_t, center_pt[0], center_pt[1], fw, fh, fit_arg))
                    if math.isfinite(cr) and cr > 0:
                        self.last_center_raw_m = cr
                except Exception:
                    pass
        return out

    @staticmethod
    def _fit_contain():
        from maix import image  # lazy (only called with real board backend)

        return image.Fit.FIT_CONTAIN
