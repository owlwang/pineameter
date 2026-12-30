from __future__ import annotations

"""Letterbox coordinate mapping, pure IoU tracking, and lazy MaixPy vision front-end.

Pure helpers are unit-tested on Mac. Hardware code imports maix only at runtime inside methods.
Device-verified MaixPy 4.12.6 facts:
- detect() returns maix.nn.Objects (supports len() and integer objs[i], NO slicing objs[:n]).
- Face crop helper: nn.FaceLandmarks.crop_image(frame, x, y, w, h, [eyeL_x, eyeL_y, eyeR_x, eyeR_y]).
- NPU models loaded once with dual_buff=False, camera opened once and closed in finally.
"""

import math
from typing import Any


class LetterboxMapper:
    """Maps between original camera frame and letterboxed NPU model input coordinates."""

    def __init__(self, src_w: int, src_h: int, dst_w: int, dst_h: int):
        if min(src_w, src_h, dst_w, dst_h) <= 0:
            raise ValueError("dimensions must be positive")
        self.src_w, self.src_h = float(src_w), float(src_h)
        self.dst_w, self.dst_h = float(dst_w), float(dst_h)
        self.scale = min(self.dst_w / self.src_w, self.dst_h / self.src_h)
        self.scaled_w = self.src_w * self.scale
        self.scaled_h = self.src_h * self.scale
        self.pad_x = (self.dst_w - self.scaled_w) / 2.0
        self.pad_y = (self.dst_h - self.scaled_h) / 2.0

    def point_to_model(self, x_src: float, y_src: float) -> tuple[float, float]:
        return (x_src * self.scale + self.pad_x, y_src * self.scale + self.pad_y)

    def point_to_src(self, x_model: float, y_model: float) -> tuple[float, float]:
        return ((x_model - self.pad_x) / self.scale, (y_model - self.pad_y) / self.scale)

    def box_to_src(self, x_m: float, y_m: float, w_m: float, h_m: float) -> tuple[float, float, float, float]:
        x0, y0 = self.point_to_src(x_m, y_m)
        x1, y1 = self.point_to_src(x_m + w_m, y_m + h_m)
        x0 = max(0.0, min(self.src_w, x0))
        x1 = max(0.0, min(self.src_w, x1))
        y0 = max(0.0, min(self.src_h, y0))
        y1 = max(0.0, min(self.src_h, y1))
        return (x0, y0, max(0.0, x1 - x0), max(0.0, y1 - y0))


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def iou_xywh(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def map_box_from_model(
    box: tuple[float, float, float, float],
    model_w: float,
    model_h: float,
    frame_w: float,
    frame_h: float,
) -> tuple[int, int, int, int]:
    """Map (x,y,w,h) from model input pixel coords back to camera frame coords, clamped."""
    fx = float(frame_w) / float(model_w)
    fy = float(frame_h) / float(model_h)
    x, y, w, h = box
    x0 = _clamp(x * fx, 0.0, float(frame_w) - 1.0)
    y0 = _clamp(y * fy, 0.0, float(frame_h) - 1.0)
    x1 = _clamp((x + w) * fx, x0 + 1.0, float(frame_w))
    y1 = _clamp((y + h) * fy, y0 + 1.0, float(frame_h))
    return (int(round(x0)), int(round(y0)), int(round(x1 - x0)), int(round(y1 - y0)))


def eye_points4_from_flat(points: list[int] | tuple, scale_x: float, scale_y: float) -> list[int] | None:
    """Extract first two landmark points (eyes in MaixPy face detector output) and scale them."""
    if points is None or len(points) < 4:
        return None
    return [
        int(round(float(points[0]) * scale_x)),
        int(round(float(points[1]) * scale_y)),
        int(round(float(points[2]) * scale_x)),
        int(round(float(points[3]) * scale_y)),
    ]


FER_TO_EXPR_MAP = {
    "happy": "happy",
    "neutral": "neutral",
    "sad": "sad",
    "surprise": "surprised",
    "angry": "frown",
    "disgust": "frown",
}


def map_emotion_label(raw_label: str, score: float, min_score: float = 0.5) -> tuple[str | None, float]:
    """Map FER7 face_emotion.mud label to our expression enum if score >= min_score."""
    if score is None or not math.isfinite(float(score)) or float(score) < min_score:
        return None, 0.0
    mapped = FER_TO_EXPR_MAP.get(str(raw_label or "").strip().lower())
    if not mapped:
        return None, 0.0
    return mapped, round(float(score), 4)


def _mean_pt(pts: list, idxs: tuple[int, ...]) -> tuple[float, float] | None:
    vals = []
    for i in idxs:
        if i < len(pts) and pts[i] is not None:
            p = pts[i]
            try:
                x, y = float(p[0]), float(p[1])
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(x) and math.isfinite(y):
                vals.append((x, y))
    if not vals:
        return None
    return (sum(p[0] for p in vals) / len(vals), sum(p[1] for p in vals) / len(vals))


def estimate_posture_px(pts_px: list, box_px: tuple[float, float, float, float] | None = None) -> str:
    """Pure geometric sitting / standing / lying prior from COCO-17 pixel keypoints.

    Conservative: returns "unclear" when hips/shoulders missing or legs ambiguous,
    never invents posture from keypoint noise.
    COCO indices: 5,6 shoulders; 11,12 hips; 13,14 knees; 15,16 ankles (y grows downward).
    """
    if not pts_px or len(pts_px) < 17:
        return "unclear"
    s_mid = _mean_pt(pts_px, (5, 6))
    h_mid = _mean_pt(pts_px, (11, 12))
    if s_mid is None or h_mid is None:
        return "unclear"
    sx, sy = s_mid
    hx, hy = h_mid
    torso_dx = hx - sx
    torso_dy = hy - sy
    torso_len = math.hypot(torso_dx, torso_dy)
    if torso_len < 20.0:
        return "unclear"

    k_mid = _mean_pt(pts_px, (13, 14))
    a_mid = _mean_pt(pts_px, (15, 16))
    if k_mid is None:
        return "unclear"
    kx, ky = k_mid
    thigh_dx = kx - hx
    thigh_dy = ky - hy  # vertical drop hip -> knee

    # Strong horizontal torso + horizontally extending thigh => lying
    if abs(torso_dx) > 1.35 * max(10.0, abs(torso_dy)):
        if abs(thigh_dx) > 0.6 * max(20.0, abs(thigh_dy)) or abs(torso_dx) > 2.2 * abs(torso_dy):
            return "lying"

    if a_mid is None:
        return "unclear"
    ax, ay = a_mid
    shin_down = ay - ky  # positive downward from knee to ankle

    # Sitting: shin extends downward below knee while hip->knee is short vertically (thigh horizontal or foreshortened)
    thigh_more_horizontal = abs(thigh_dx) > 0.85 * max(20.0, thigh_dy)
    thigh_short_drop = thigh_dy < 0.50 * torso_len
    if shin_down > 0.35 * torso_len and (thigh_short_drop or thigh_more_horizontal) and shin_down > 0.8 * max(0.0, thigh_dy):
        return "sitting"

    # Standing: torso vertical-dominant and thigh drops straight down with body proportions
    if abs(torso_dy) > abs(torso_dx) and thigh_dy > 0.55 * torso_len and shin_down > 0.35 * torso_len:
        return "standing"

    return "unclear"


def estimate_posture_from_norm_kps(kps_norm, box_px, frame_w: float, frame_h: float) -> str:
    """Convert normalized 17 keypoints (None for invalid) to frame pixels and estimate posture."""
    if not kps_norm or len(kps_norm) < 17 or frame_w <= 0 or frame_h <= 0:
        return "unclear"
    pts_px = []
    for p in kps_norm[:17]:
        if p is None or len(p) < 2:
            pts_px.append(None)
        else:
            try:
                px, py = float(p[0]) * frame_w, float(p[1]) * frame_h
            except (TypeError, ValueError):
                pts_px.append(None)
                continue
            if not (math.isfinite(px) and math.isfinite(py)):
                pts_px.append(None)
            else:
                pts_px.append((px, py))
    return estimate_posture_px(pts_px, box_px)


def frame_keypoints_norm(points, model_w: float, model_h: float, frame_w: float, frame_h: float) -> list | None:
    """Return 17 [x_norm, y_norm] in full camera frame (0..1), None for invalid joints.

    Preserves real camera positions and scale so all people share one scene coordinate space.
    """
    if points is None or frame_w <= 0 or frame_h <= 0 or model_w <= 0 or model_h <= 0:
        return None
    pts = list(points)
    out = []
    if pts and isinstance(pts[0], (list, tuple)):
        if len(pts) < 17:
            return None
        seq = [(float(pair[0]), float(pair[1])) if pair is not None and len(pair) >= 2 else (float("nan"), float("nan")) for pair in pts[:17]]
    else:
        if len(pts) < 34:
            return None
        seq = [(float(pts[2 * i]), float(pts[2 * i + 1])) for i in range(17)]
    fx = float(frame_w) / float(model_w)
    fy = float(frame_h) / float(model_h)
    valid_cnt = 0
    for x, y in seq:
        px, py = x * fx, y * fy
        if not _is_valid_pt(px, py):
            out.append(None)
        else:
            nx, ny = px / float(frame_w), py / float(frame_h)
            nx = max(0.0, min(1.0, nx))
            ny = max(0.0, min(1.0, ny))
            out.append([round(nx, 3), round(ny, 3)])
            valid_cnt += 1
    return out if valid_cnt >= 6 else None


def _is_valid_pt(x: float, y: float) -> bool:
    return not (math.isnan(x) or math.isnan(y) or math.isinf(x) or math.isinf(y)) and x >= 0.0 and y >= 0.0


def normalize_keypoints_rel(points, model_w: float, model_h: float, frame_w: float, frame_h: float, box_xywh: tuple) -> list | None:
    """Convert model-space COCO-17 keypoints into isotropic relative coords (None for invalid joints).

    Invalid keypoints (negative coords or NaN per MaixPy convention) are returned as None, NEVER [0, 0].
    Anchor priority: valid hip midpoint -> valid shoulder midpoint -> person box center.
    Scale = max(person box w, person box h) (isotropic, preserves limb aspect ratios).
    """
    if points is None:
        return None
    pts = list(points)
    raw_xy: list[tuple[float, float]] = []
    if pts and isinstance(pts[0], (list, tuple)):
        for pair in pts[:17]:
            if pair is None or len(pair) < 2:
                raw_xy.append((float("nan"), float("nan")))
            else:
                raw_xy.append((float(pair[0]), float(pair[1])))
    else:
        if len(pts) < 34:
            return None
        for i in range(17):
            raw_xy.append((float(pts[2 * i]), float(pts[2 * i + 1])))
    if len(raw_xy) < 17:
        return None

    fx = float(frame_w) / float(model_w) if model_w else 1.0
    fy = float(frame_h) / float(model_h) if model_h else 1.0
    valid_full: list[tuple[float, float] | None] = []
    for x, y in raw_xy:
        if not _is_valid_pt(x, y):
            valid_full.append(None)
        else:
            px, py = x * fx, y * fy
            valid_full.append((px, py) if _is_valid_pt(px, py) else None)

    # Count valid points; if too few return None to signal use canonical posture figure
    valid_cnt = sum(1 for p in valid_full if p is not None)
    if valid_cnt < 6:
        return None

    hip_pts = [valid_full[11], valid_full[12]]
    if hip_pts[0] is not None and hip_pts[1] is not None:
        hx = (hip_pts[0][0] + hip_pts[1][0]) / 2.0
        hy = (hip_pts[0][1] + hip_pts[1][1]) / 2.0
    elif hip_pts[0] is not None:
        hx, hy = hip_pts[0]
    elif hip_pts[1] is not None:
        hx, hy = hip_pts[1]
    else:
        sh_pts = [valid_full[5], valid_full[6]]
        sh_ok = [p for p in sh_pts if p is not None]
        if len(sh_ok) == 2:
            hx = (sh_ok[0][0] + sh_ok[1][0]) / 2.0
            hy = (sh_ok[0][1] + sh_ok[1][1]) / 2.0 + max(20.0, float(box_xywh[3]) * 0.25)
        elif sh_ok:
            hx, hy = sh_ok[0][0], sh_ok[0][1] + max(30.0, float(box_xywh[3]) * 0.3)
        else:
            bx, by, bw, bh = box_xywh
            hx, hy = bx + bw / 2.0, by + bh * 0.5

    bw, bh = float(box_xywh[2]), float(box_xywh[3])
    scale = max(bw, bh, 1.0)
    out = []
    for p in valid_full:
        if p is None:
            out.append(None)
        else:
            nx = max(-1.5, min(1.5, (p[0] - hx) / scale))
            ny = max(-1.5, min(1.5, (p[1] - hy) / scale))
            out.append([round(nx, 3), round(ny, 3)])
    return out


def dedup_nested_boxes(boxes: list[tuple[int, int, int, int, float]], iou_th: float = 0.40, contain_th: float = 0.65) -> list[tuple[int, int, int, int, float]]:
    """Drop nested duplicate detections of the same physical person before tracking.

    Keeps the larger-area box (sorted desc). Two people sitting side by side on a sofa do
    not overlap by >=65% containment, whereas YOLO pose sometimes emits an inner torso box
    plus a full-person box for one individual during motion.
    """
    kept: list[tuple[int, int, int, int, float]] = []
    for d in sorted(boxes, key=lambda b: b[2] * b[3], reverse=True):
        x, y, w, h, _ = d
        dup = False
        for k in kept:
            kx, ky, kw, kh, _ = k
            ov = iou_xywh((x, y, w, h), (kx, ky, kw, kh))
            iw = max(0, min(x + w, kx + kw) - max(x, kx))
            ih = max(0, min(y + h, ky + kh) - max(y, ky))
            inter = float(iw * ih)
            min_area = max(1.0, float(min(w * h, kw * kh)))
            if ov >= iou_th or (inter / min_area) >= contain_th:
                dup = True
                break
        if not dup:
            kept.append(d)
    return kept


class SimplePersonTracker:
    """Deterministic pure-Python IoU tracker producing stable anonymous V1..Vn IDs."""

    def __init__(self, iou_match_th: float = 0.25, expire_ms: int = 2000, max_tracks: int = 6, hold_gap_ms: int = 800):
        self.iou_match_th = float(iou_match_th)
        self.expire_ms = int(expire_ms)
        self.hold_gap_ms = int(hold_gap_ms)
        self.max_tracks = int(max_tracks)
        self._tracks: list[dict] = []

    def update(self, boxes: list[tuple[int, int, int, int, float]], now_ms: int) -> list[dict]:
        now = int(now_ms)
        # Expire stale tracks first
        self._tracks = [t for t in self._tracks if now - t["last_seen_ms"] <= self.expire_ms]
        matched_ids: set[str] = set()
        used_tracks: set[str] = set()

        # Dedup nested inner-torso boxes against outer person boxes, then sort by area desc
        dets = dedup_nested_boxes(boxes)[: self.max_tracks]
        for x, y, w, h, score in dets:
            best_t = None
            best_iou = self.iou_match_th
            for t in self._tracks:
                if t["vid"] in used_tracks:
                    continue
                ov = iou_xywh((x, y, w, h), (t["x"], t["y"], t["w"], t["h"]))
                if ov >= best_iou:
                    best_iou = ov
                    best_t = t
            if best_t is not None:
                # EMA smooth box position for stable screen drawing
                a = 0.5
                best_t["x"] = int(round(best_t["x"] * (1 - a) + x * a))
                best_t["y"] = int(round(best_t["y"] * (1 - a) + y * a))
                best_t["w"] = int(round(best_t["w"] * (1 - a) + w * a))
                best_t["h"] = int(round(best_t["h"] * (1 - a) + h * a))
                best_t["score"] = float(score)
                best_t["last_seen_ms"] = now
                used_tracks.add(best_t["vid"])
                matched_ids.add(best_t["vid"])
            else:
                # Smallest free V1..Vmax_tracks id
                active_ids = {t["vid"] for t in self._tracks}
                vid = None
                for i in range(1, self.max_tracks + 1):
                    cand = f"V{i}"
                    if cand not in active_ids:
                        vid = cand
                        break
                if vid is None:
                    continue
                nt = {"vid": vid, "x": int(x), "y": int(y), "w": int(w), "h": int(h), "score": float(score), "last_seen_ms": now}
                self._tracks.append(nt)
                used_tracks.add(vid)
                matched_ids.add(vid)

        alive = [t for t in self._tracks if (now - t["last_seen_ms"]) <= self.hold_gap_ms]
        alive.sort(key=lambda t: int(t["vid"][1:]) if t["vid"][1:].isdigit() else 99)
        return [dict(t) for t in alive]


class MaixVisionFront:
    """Single-owner camera + local NPU front-end (person pose, face detect, aligned face crop).

    Rules from official docs & device verification:
    - maix imported only on board at runtime inside methods;
    - camera opened once per process and closed before exit;
    - display only via display.Display() (never /dev/fb0);
    - local .mud models use dual_buff=False and run sequentially in the main vision thread.
    """

    def __init__(self, width: int = 1280, height: int = 720, fps: int = 15):
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.cam = None
        self.models: dict = {}
        self.npu_errors: list[str] = []
        self.npu_ready = False
        self.tracker = SimplePersonTracker()
        self.keypoints_rel: dict = {}
        self.frame_keypoints_by_vid: dict = {}
        self.box_norm_by_vid: dict = {}

    def open(self) -> None:
        from maix import camera, image  # type: ignore

        try:
            self.cam = camera.Camera(self.width, self.height, image.Format.FMT_RGB888)
        except Exception:
            # Fallback to standard 640x480 if high-res open is unsupported
            self.cam = camera.Camera(640, 480, image.Format.FMT_RGB888)
            self.width, self.height = 640, 480

    def open_local_npu(self, load_emotion: bool = True) -> None:
        """Load local NPU models independently so one failure degrades instead of crashing."""
        from maix import nn  # type: ignore
        import gc

        loaders = [
            ("pose", lambda: nn.YOLO11(model="/root/models/yolo11n_pose.mud", dual_buff=False)),
            ("face", lambda: nn.YOLOv8(model="/root/models/yolov8n_face.mud", dual_buff=False)),
            ("landmarks", lambda: nn.FaceLandmarks(model="/root/models/face_landmarks.mud")),
        ]
        if load_emotion:
            loaders.append(("emotion", lambda: nn.Classifier(model="/root/models/face_emotion.mud", dual_buff=False)))

        for name, ctor in loaders:
            try:
                self.models[name] = ctor()
            except Exception as exc:
                self.npu_errors.append(f"{name}:{type(exc).__name__}")
        gc.collect()
        self.npu_ready = "pose" in self.models or "face" in self.models

    def read_frame_copy(self):
        if self.cam is None:
            raise RuntimeError("MaixVisionFront not opened")
        item = self.cam.read(block=False)
        if item is None:
            return None
        frame = item.copy()
        del item
        return frame

    def detect_scene(self, frame, now_wall_ms: int, max_people_for_sheet: int = 4) -> tuple[list[dict], dict, list]:
        """Return (people [{id, box, score}], face_crops {vid: image.Image}, geometry_samples list of tuples)."""
        from .fusion import GeometrySample  # local import keeps pure helper order simple

        if frame is None:
            return [], {}, []

        fw, fh = int(frame.width()), int(frame.height())
        people: list[dict] = []
        face_crops: dict = {}
        samples: list = []

        if not self.models:
            self.keypoints_rel = {}
            self.frame_keypoints_by_vid = {}
            self.box_norm_by_vid = {}
            return people, face_crops, samples

        # Run inference on exact model input size so returned coordinates live in model space
        pose_m = self.models.get("pose")
        face_m = self.models.get("face")
        lm_m = self.models.get("landmarks")

        model_w = int(pose_m.input_width() if pose_m is not None else (face_m.input_width() if face_m is not None else 640))
        model_h = int(pose_m.input_height() if pose_m is not None else (face_m.input_height() if face_m is not None else 480))

        if fw == model_w and fh == model_h:
            small = frame
        else:
            small = frame.resize(model_w, model_h)
            if small is None:
                small = frame
                model_w, model_h = fw, fh

        sx = float(fw) / float(model_w)
        sy = float(fh) / float(model_h)

        raw_person_boxes: list[tuple[int, int, int, int, float]] = []
        raw_pose_details: list[tuple[tuple[float, float, float, float], Any]] = []
        if pose_m is not None:
            try:
                objs = pose_m.detect(small, conf_th=0.4, iou_th=0.45, keypoint_th=0.4)
                for i in range(min(len(objs), 8)):
                    o = objs[i]
                    bx, by, bw, bh = map_box_from_model((float(o.x), float(o.y), float(o.w), float(o.h)), model_w, model_h, fw, fh)
                    if bw >= 12 and bh >= 12:
                        raw_person_boxes.append((bx, by, bw, bh, float(o.score)))
                        pts_list = list(o.points) if o.points is not None else None
                        raw_pose_details.append(((float(o.x), float(o.y), float(o.w), float(o.h)), pts_list))
            except Exception:
                pass

        tracks = self.tracker.update(raw_person_boxes, int(now_wall_ms))
        people = [{"id": t["vid"], "box": (t["x"], t["y"], t["w"], t["h"]), "score": round(t["score"], 3)} for t in tracks]

        # Match each tracked person back to its best-IoU pose detection for normalized keypoints
        kp_map: dict = {}
        for p in people:
            bx, by, bw, bh = p["box"]
            best_ov = 0.20
            best_pts = None
            best_model_wh = (model_w, model_h)
            for mbox, pts_list in raw_pose_details:
                mx, my, mw, mh = map_box_from_model(mbox, model_w, model_h, fw, fh)
                ov = iou_xywh((bx, by, bw, bh), (mx, my, mw, mh))
                if ov >= best_ov and pts_list is not None:
                    best_ov = ov
                    best_pts = pts_list
            if best_pts is not None:
                norm = normalize_keypoints_rel(best_pts, model_w, model_h, fw, fh, (bx, by, bw, bh))
                if norm is not None:
                    kp_map[p["id"]] = norm
        self.keypoints_rel = kp_map
        fk_map = {}
        bnorm_map = {}
        for p in people:
            bx, by, bw, bh = p['box']
            bnorm_map[p['id']] = [round(bx / float(fw), 3), round(by / float(fh), 3), round(bw / float(fw), 3), round(bh / float(fh), 3)]
            best_ov = 0.20
            best_raw_pts = None
            for mbox, pts_list in raw_pose_details:
                mx, my, mw, mh = map_box_from_model(mbox, model_w, model_h, fw, fh)
                ov = iou_xywh((bx, by, bw, bh), (mx, my, mw, mh))
                if ov >= best_ov and pts_list is not None:
                    best_ov = ov
                    best_raw_pts = pts_list
            if best_raw_pts is not None:
                fnorm = frame_keypoints_norm(best_raw_pts, model_w, model_h, fw, fh)
                if fnorm is not None:
                    fk_map[p['id']] = fnorm
        self.frame_keypoints_by_vid = fk_map
        self.box_norm_by_vid = bnorm_map

        # Detect faces & associate each face to a tracked person (largest matching face wins)
        best_face_for_vid: dict[str, tuple[int, int, int, int, list[int] | None]] = {}
        if face_m is not None:
            try:
                fobjs = face_m.detect(small, conf_th=0.35, iou_th=0.45)
                for i in range(min(len(fobjs), 10)):
                    o = fobjs[i]
                    bx, by, bw, bh = map_box_from_model((float(o.x), float(o.y), float(o.w), float(o.h)), model_w, model_h, fw, fh)
                    pts4 = eye_points4_from_flat(list(o.points) if o.points is not None else [], sx, sy)
                    cx, cy = bx + bw / 2.0, by + bh / 2.0
                    owner_vid = None
                    best_dist = float("inf")
                    for p in people:
                        px, py, pw, ph = p["box"]
                        inside = (px - bw * 0.4 <= cx <= px + pw + bw * 0.4) and (py - bh <= cy <= py + ph * 0.85)
                        if inside:
                            pcx, pcy = px + pw / 2.0, py + ph * 0.3
                            d = math.hypot(cx - pcx, cy - pcy)
                            if d < best_dist:
                                best_dist, owner_vid = d, p["id"]
                    if owner_vid is None and len(people) == 1:
                        owner_vid = people[0]["id"]
                    if owner_vid is None:
                        continue
                    area = bw * bh
                    prev = best_face_for_vid.get(owner_vid)
                    if prev is None or area > prev[2] * prev[3]:
                        best_face_for_vid[owner_vid] = (bx, by, bw, bh, pts4)
            except Exception:
                pass

        for vid, (bx, by, bw, bh, pts4) in best_face_for_vid.items():
            if lm_m is not None and pts4 is not None:
                try:
                    aligned = lm_m.crop_image(frame, bx, by, bw, bh, pts4)
                    if aligned is not None:
                        face_crops[vid] = aligned
                except Exception:
                    pass

        # Local NPU emotion fallback using official face_emotion.mud recipe (aligned 0.9 crop -> gray -> softmax, th=0.5).
        emo_by_vid: dict[str, tuple[str | None, float]] = {}
        emo_m = self.models.get("emotion")
        if emo_m is not None:
            emo_w = emo_h = 0
            emo_labels: list = []
            try:
                from maix import image as maix_image  # type: ignore

                emo_w, emo_h = int(emo_m.input_width()), int(emo_m.input_height())
                emo_labels = list(emo_m.labels or [])
            except Exception:
                emo_w = emo_h = 0
            if emo_w > 0 and emo_h > 0:
                for vid, (bx, by, bw, bh, pts4) in best_face_for_vid.items():
                    try:
                        if lm_m is None or pts4 is None:
                            continue
                        ecrop = lm_m.crop_image(frame, bx, by, bw, bh, pts4, emo_w, emo_h, 0.9)
                        if ecrop is None:
                            continue
                        egray = ecrop.to_format(maix_image.Format.FMT_GRAYSCALE)
                        eres = emo_m.classify(egray, softmax=True)
                        if eres and emo_labels:
                            top = eres[0]
                            eidx = int(top[0])
                            escore = float(top[1])
                            raw_lb = str(emo_labels[eidx]).strip().lower() if 0 <= eidx < len(emo_labels) else ""
                            emo_by_vid[vid] = map_emotion_label(raw_lb, escore, 0.5)
                    except Exception:
                        continue

        face_vids = set(best_face_for_vid.keys())
        for p in people:
            vid = p["id"]
            # Local NPU prior from pose keypoints + face_emotion model; VLM still primary when fresh & concrete.
            try:
                post_est = estimate_posture_from_norm_kps(fk_map.get(vid), p["box"], fw, fh)
            except Exception:
                post_est = "unclear"
            emo_lb, emo_cf = emo_by_vid.get(vid, (None, 0.0))
            samples.append(
                GeometrySample(
                    viewer_key=vid,
                    present=True,
                    posture=post_est,
                    head_toward_tv=(True if vid in face_vids else None),
                    emotion_label=emo_lb,
                    emotion_conf=emo_cf,
                )
            )
        return people[:max_people_for_sheet], face_crops, samples

    def close(self) -> None:
        if self.cam is not None:
            try:
                self.cam.close()
            except Exception:
                pass
            self.cam = None
        self.models.clear()
        try:
            import gc

            gc.collect()
        except Exception:
            pass
