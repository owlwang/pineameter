from __future__ import annotations

"""PineaCAM TV-ratings foreground application runtime.

Architecture:
- Lazy `maix` imports only on board (Mac import and --self-test never touch maix).
- Audio capture runs in a dedicated thread (MaixAudioSource verified block=True record(ms));
  PCM frames counted from bytes//2 into RingPCM. No channel-cloud network calls in this stage.
- Vision runs in main thread: camera opened once, local NPU models (person/face/landmarks)
  run at a throttled rate and produce V1..Vn tracks + aligned face crops.
- MiniCPM-V runs single-in-flight in background threads (non-blocking UI) with circuit breaker;
  validated JSON goes into FusionEngine (wall-ms epoch base: ts_sec = wall_ms//1000 and
  VlmRecord.target_mono_ms = wall_ms so ts_sec*1000 and target_mono_ms share one time base).
- MiniCPM5 tool loop runs through agent_tools.run_tool_agent via run_http_tool_agent and executes
  real ToolContext side effects (sampling profile, highlight, CSV export).
- Silent rule: this module NEVER plays audio through the speaker.
"""

import contextlib
from collections import deque
import dataclasses
import gc
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import queue
import signal
import sys
import tempfile
import threading
import time
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

BUSY_DEFAULT = Path("/maixapp/modelbest/run/busy")
MAPS_TMP_KEY_PATH = Path("/run/tv_ratings/key")
PERSISTENT_SECRETS_PATH = Path("/root/tv_ratings/secrets.json")
DEV_OVERRIDE_PATH = Path("/run/tv_ratings/dev_override.json")


_EXTERNAL_STOP = False


def reset_external_stop() -> None:
    global _EXTERNAL_STOP
    _EXTERNAL_STOP = False


def install_sigterm_handler() -> None:
    """Async-signal-safe stop flag for SIGTERM and SIGINT (no exception inside C++ camera/audio calls)."""
    def _handler(signum: int, _frame) -> None:
        global _EXTERNAL_STOP
        _EXTERNAL_STOP = True

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)


def _system_boot_epoch() -> float | None:
    """Approximate wall-clock epoch of current boot from /proc/uptime (None if unavailable)."""
    try:
        up = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
        return time.time() - up
    except Exception:
        return None


class BusyGuard:
    """Official busy marker (plain PID int) that safely clears stale locks from reboots/crashes.

    Never steals a lock held by a currently live process on this boot; only removes own PID on exit.
    """

    def __init__(self, busy_path: Path | None, proc_root: Path | None = None):
        self.busy_path = busy_path
        self.proc_root = Path(proc_root) if proc_root is not None else Path("/proc")
        self.claimed = False
        self.pid = str(os.getpid())

    def _inspect_busy(self, bp: Path) -> tuple[bool, str]:
        from .http_util import Notice  # noqa: F401 (kept local import convention)
        txt = bp.read_text(encoding="utf-8", errors="replace").strip()
        mtime = bp.stat().st_mtime
        boot_epoch = _system_boot_epoch()
        # 1) File written before current boot -> definitely stale across reboots (PID counter reset)
        if boot_epoch is not None and mtime < boot_epoch - 2.0:
            return True, "跨开机遗留的 busy 锁"
        # 2) Empty / non-numeric busy: allow 10s grace for a process that just created it
        if not txt.isdigit():
            if time.time() - mtime > 10.0:
                return True, "超过10秒未写入有效 PID 的残留 busy 锁"
            return False, "busy 锁刚创建尚未写入 PID"
        pid = int(txt)
        pdir = self.proc_root / str(pid)
        if pid <= 1 or not pdir.is_dir():
            return True, f"原占用进程 PID {pid} 已不存在"
        # 3) PID alive: guard against OS PID reuse (process started AFTER busy file was written)
        if boot_epoch is not None:
            try:
                stat_txt = (pdir / "stat").read_text(encoding="utf-8", errors="replace")
                rest = stat_txt[stat_txt.rfind(")") + 2:].split()
                start_ticks = float(rest[19])
                clk = float(os.sysconf("SC_CLK_TCK") or 100)
                proc_start_wall = boot_epoch + start_ticks / clk
                if proc_start_wall - mtime > 5.0:
                    return True, f"PID {pid} 已被新进程复用（进程启动晚于锁文件写入）"
            except Exception:
                # If stat cannot be parsed, fall back to liveness-only conclusion (live -> not stale)
                pass
        return False, f"运行中的进程 PID {pid} 正在占用"

    def __enter__(self):
        if self.busy_path is None:
            return self
        from .http_util import Notice
        bp = self.busy_path
        if bp.parent.parent.is_dir() or bp.parent.exists():
            bp.parent.mkdir(parents=True, exist_ok=True)
            for _attempt in range(3):
                try:
                    with bp.open("x") as f:
                        f.write(self.pid)
                        f.flush()
                        os.fsync(f.fileno())
                    self.claimed = True
                    return self
                except FileExistsError:
                    try:
                        stale, reason = self._inspect_busy(bp)
                    except FileNotFoundError:
                        continue
                    except Exception as exc:
                        raise Notice(f"设备忙（读取 busy 锁状态异常：{type(exc).__name__}），请先退出其他应用再启动")
                    if stale:
                        try:
                            bp.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                    raise Notice(f"设备忙（{reason}），请先退出其他应用再启动")
            raise Notice("设备忙（busy 锁被并发占用），请稍后重试")
        return self

    def __exit__(self, *exc):
        if self.claimed and self.busy_path is not None:
            try:
                if self.busy_path.read_text(encoding="utf-8", errors="replace").strip() == self.pid:
                    self.busy_path.unlink()
            except OSError:
                pass
            self.claimed = False
        return False


def _is_0600_regular_file(p: Path) -> bool:
    import stat as stat_mod

    try:
        st = p.lstat()
    except OSError:
        return False
    return stat_mod.S_ISREG(st.st_mode) and not stat_mod.S_ISLNK(st.st_mode) and (st.st_mode & 0o077) == 0


def load_map_personal_key() -> str:
    """Load MAP personal API key from 0600 key file or 0600 secrets.json (never binding files)."""
    from .http_util import read_key_file

    try:
        if MAPS_TMP_KEY_PATH.exists():
            return read_key_file(MAPS_TMP_KEY_PATH)
    except Exception:
        return ""
    try:
        if PERSISTENT_SECRETS_PATH.exists() and _is_0600_regular_file(PERSISTENT_SECRETS_PATH):
            obj = json.loads(PERSISTENT_SECRETS_PATH.read_text(encoding="utf-8"))
            k = str(obj.get("map_api_key") or "").strip() if isinstance(obj, Mapping) else ""
            if k and k.isascii() and all(33 <= ord(c) <= 126 for c in k):
                return k
    except Exception:
        return ""
    return ""


def load_acr_lcd_credentials(secrets_path: str | Path | None = None) -> dict[str, str] | None:
    """Load acr_lcd {host, access_key, access_secret} from a 0600 non-symlink secrets.json (never logs values)."""
    p = Path(secrets_path) if secrets_path is not None else PERSISTENT_SECRETS_PATH
    try:
        if not _is_0600_regular_file(p):
            return None
        obj = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(obj, Mapping):
            return None
        sec = obj.get("acr_lcd")
        if not isinstance(sec, Mapping):
            return None
        out = {}
        for k in ("host", "access_key", "access_secret"):
            v = str(sec.get(k) or "").strip()
            if not v or not all(33 <= ord(c) <= 126 for c in v):
                return None
            out[k] = v
        host_clean = out["host"].replace("https://", "").replace("http://", "").strip("/")
        if not host_clean or "/" in host_clean or "." not in host_clean:
            return None
        out["host"] = host_clean
        return out
    except Exception:
        return None


def load_prompt_text(stem: str, fallback: str) -> str:
    try:
        from . import _embedded  # type: ignore[attr-defined]

        prompts = getattr(_embedded, "PROMPTS", {})
        if isinstance(prompts, dict) and prompts.get(stem):
            return str(prompts[stem])
    except Exception:
        pass
    try:
        p = Path(__file__).resolve().parents[2] / "configs" / "prompts" / f"{stem}.txt"
        if p.is_file():
            return p.read_text(encoding="utf-8")
    except Exception:
        pass
    return fallback


def load_web_index_html() -> bytes:
    try:
        from . import _embedded  # type: ignore[attr-defined]

        assets = getattr(_embedded, "WEB_ASSETS", {})
        if isinstance(assets, dict) and assets.get("index.html"):
            return str(assets["index.html"]).encode("utf-8")
    except Exception:
        pass
    try:
        p = Path(__file__).resolve().parent / "web_assets" / "index.html"
        if p.is_file():
            return p.read_bytes()
    except Exception:
        pass
    return b"<html><body><h1>TV Ratings</h1></body></html>"


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def is_loopback_host(host: str) -> bool:
    """True only for explicit loopback hosts (localhost / 127.0.0.0-8 / ::1)."""
    h = str(host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def resolve_web_auth_token(settings: Mapping[str, Any] | None = None, explicit: str | None = None) -> str:
    """Resolve the Web API auth token: explicit arg > settings.toolsd.auth_token > env."""
    toolsd = (settings or {}).get("toolsd") if isinstance(settings, Mapping) else None
    configured = toolsd.get("auth_token") if isinstance(toolsd, Mapping) else None
    for val in (explicit, configured, os.environ.get("PINEAMETER_WEB_TOKEN"), os.environ.get("TV_RATINGS_WEB_TOKEN")):
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


class EmbeddedWebServer:
    """In-process LAN dashboard server (no separate systemd daemon needed for initial app)."""

    def __init__(self, host: str, port: int, dashboard_fn, agent_fn=None, state_fn=None, control_fn=None, preview_fn=None, raw_frame_fn=None, auth_token: str = "", replay_fn=None):
        self.host = host
        self.auth_token = str(auth_token or "").strip()
        self.req_port = int(port)
        self.dashboard_fn = dashboard_fn
        self.agent_fn = agent_fn
        self.state_fn = state_fn or dashboard_fn
        self.control_fn = control_fn
        self.preview_fn = preview_fn
        self.raw_frame_fn = raw_frame_fn
        self.replay_fn = replay_fn
        self.httpd = None
        self.thread = None
        self.actual_port = None

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _send(self, code: int, body: bytes, ctype: str, extra_headers: dict | None = None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except Exception:
                    pass

            def _json(self, obj: Any, code: int = 200, extra_headers: dict | None = None):
                self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", extra_headers=extra_headers)

            def _provided_token(self) -> str:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip()
                hdr = (self.headers.get("X-Auth-Token") or "").strip()
                if hdr:
                    return hdr
                try:
                    vals = parse_qs(urlparse(self.path).query).get("token") or []
                    return str(vals[0]).strip() if vals else ""
                except Exception:
                    return ""

            def _auth_ok(self) -> bool:
                if not outer.auth_token:
                    return True  # non-loopback binding without token is refused at startup
                tok = self._provided_token()
                return bool(tok) and hmac.compare_digest(tok, outer.auth_token)

            def _deny(self):
                self._json({"error": "unauthorized", "auth_required": True}, code=401, extra_headers={"WWW-Authenticate": "Bearer"})

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path in ("/", "/index.html"):
                    self._send(200, load_web_index_html(), "text/html; charset=utf-8")
                    return
                if path == "/api/health":
                    self._json({"ok": True, "service": "tv_ratings", "auth_required": bool(outer.auth_token)})
                    return
                if path.startswith("/api/") and not self._auth_ok():
                    self._deny()
                    return
                if path == "/api/dashboard":
                    try:
                        self._json(outer.dashboard_fn())
                    except Exception as exc:
                        self._json({"error": type(exc).__name__}, code=500)
                elif path == "/api/state":
                    try:
                        self._json(outer.state_fn())
                    except Exception as exc:
                        self._json({"error": type(exc).__name__}, code=500)
                elif path == "/api/replay":
                    if outer.replay_fn is None:
                        self._json({"ok": False, "error": "replay unavailable"}, code=503)
                        return
                    try:
                        q = {k: (v[0] if v else "") for k, v in (parse_qs(urlparse(self.path).query) or {}).items()}
                        self._json(outer.replay_fn(q))
                    except Exception as exc:
                        self._json({"ok": False, "error": type(exc).__name__}, code=500)
                elif path == "/api/frame.jpg":
                    if outer.raw_frame_fn is None:
                        self._json({"error": "raw frame unavailable"}, code=503)
                        return
                    try:
                        jpg = outer.raw_frame_fn()
                    except Exception:
                        jpg = None
                    if jpg:
                        self._send(200, jpg, "image/jpeg")
                    else:
                        self._json({"error": "no frame yet"}, code=503)
                elif path == "/api/preview.jpg":
                    if outer.preview_fn is None:
                        self._json({"error": "preview unavailable"}, code=503)
                        return
                    try:
                        jpg = outer.preview_fn()
                    except Exception:
                        jpg = None
                    if jpg:
                        self._send(200, jpg, "image/jpeg")
                    else:
                        self._json({"error": "no frame yet"}, code=503)
                else:
                    self._json({"error": "not found"}, code=404)

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                if path.startswith("/api/") and not self._auth_ok():
                    self._deny()
                    return
                if path == "/api/control":
                    if outer.control_fn is None:
                        self._json({"error": "control unavailable"}, code=503)
                        return
                    try:
                        length = int(self.headers.get("Content-Length") or "0")
                    except ValueError:
                        length = 0
                    if length < 0 or length > 16384:
                        self._json({"error": "bad length"}, code=400)
                        return
                    try:
                        obj = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                    except Exception:
                        self._json({"error": "bad json"}, code=400)
                        return
                    try:
                        self._json(outer.control_fn(obj or {}))
                    except Exception as exc:
                        self._json({"ok": False, "error": type(exc).__name__}, code=400)
                    return
                if path != "/api/agent":
                    self._json({"error": "not found"}, code=404)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length < 0 or length > 16384:
                    self._json({"error": "bad length"}, code=400)
                    return
                try:
                    obj = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                except Exception:
                    self._json({"error": "bad json"}, code=400)
                    return
                q = str((obj or {}).get("question") or "现在大家看得认真吗？")[:200]
                if outer.agent_fn is None:
                    self._json({"error": "agent unavailable"}, code=503)
                    return
                try:
                    self._json(outer.agent_fn(q))
                except Exception as exc:
                    self._json({"error": type(exc).__name__}, code=500)

        if not is_loopback_host(self.host):
            if not self.auth_token:
                raise RuntimeError(
                    f"安全拒绝：Web 绑定到非本机地址 {self.host!r} 时必须配置访问令牌（settings.toolsd.auth_token 或环境变量 PINEAMETER_WEB_TOKEN）"
                )
            if len(self.auth_token) < 16:
                raise RuntimeError("安全拒绝：非本机绑定时访问令牌长度至少 16 个字符")

        last_err = None
        candidates = [self.req_port] + [0] if self.req_port > 0 else [0]
        for p in candidates:
            try:
                self.httpd = _QuietThreadingHTTPServer((self.host, p), Handler)
                break
            except OSError as exc:
                last_err = exc
        if self.httpd is None:
            raise RuntimeError(f"Web 端口绑定失败: {type(last_err).__name__ if last_err else 'unknown'}")
        self.actual_port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        if self.httpd is not None:
            with contextlib.suppress(Exception):
                self.httpd.shutdown()
            with contextlib.suppress(Exception):
                self.httpd.server_close()
            self.httpd = None
        if self.thread is not None:
            self.thread.join(timeout=1.5)
            self.thread = None


class RuntimeEngine:
    """Orchestrates vision, audio, fusion, VLM worker, agent tools, storage, UI and Web."""

    def __init__(
        self,
        settings: Mapping[str, Any],
        vision,
        audio,
        screen=None,
        db_path: str | Path | None = None,
        live_state_path: str | Path | None = None,
        busy_path: Path | None = None,
        run_seconds: float | None = None,
        disable_cloud: bool = False,
        use_web: bool = True,
        web_port: int | None = None,
        web_host: str | None = None,
        web_token: str | None = None,
        transport=None,
        app_need_exit=None,
        auto_actions: list | None = None,
        enricher=None,
        acr_lcd_creds: Mapping[str, Any] | None = None,
        secrets_path: str | Path | None = None,
    ) -> None:
        self.settings = settings
        self.vision = vision
        self.audio = audio
        self.screen = screen
        self.run_seconds = run_seconds
        self.disable_cloud = bool(disable_cloud)
        self.use_web = use_web
        self.transport = transport
        self.app_need_exit = app_need_exit or (lambda: False)
        self.auto_actions = sorted(list(auto_actions or []), key=lambda d: float(d.get('at_s', 0)))
        self._auto_done_idx = 0
        self.contact_sheet_jpeg_test_bytes = 0
        self.contact_sheet_jpeg_ok = False

        self.lock = threading.RLock()
        self.ring_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.paused = False
        self.exit_reason = "stopped"

        st_cfg = settings["storage"]
        self.data_dir = Path(db_path).parent if db_path is not None else Path(st_cfg["db_path"]).parent
        self.db_path = Path(db_path) if db_path is not None else Path(st_cfg["db_path"])
        self.live_state_path = (
            Path(live_state_path) if live_state_path is not None else Path(st_cfg["live_state_path"])
        )
        self.busy_path = busy_path

        # Storage ring buffer (no channel-cloud network worker)
        from .ring_pcm import RingPCM, rms_amplitude

        self.ring = RingPCM(capacity_seconds=float(settings["audio"]["ring_seconds"]), sample_rate=int(settings["audio"]["capture_rate"]))
        self.audio_frames_total = 0
        self.audio_errors = 0
        self._rms_amp = rms_amplitude
        self._last_audible_mono_ms = None
        self.sound_label = "有声"
        self.sound_active = True
        from .sound_activity import SoundActivityMonitor
        self.sound_monitor = SoundActivityMonitor(
            sample_rate=int(settings["audio"]["capture_rate"]),
            silence_rms=float(settings["audio"]["silence_rms_threshold"]),
        )
        self.sound_activity = self.sound_monitor.snapshot()

        # Third-party Live Channel Detection (LCD) — pure Python background worker state
        from .audio_state import ContentSegmenter, SegmenterConfig, CreativeRegistry, STATE_SILENT as _seg_silent
        from .acr_client import AcrIdentifyClient

        self._seg_silent_state = _seg_silent
        self.content_segmenter = ContentSegmenter(SegmenterConfig.from_settings(settings), CreativeRegistry([]))
        fp_cfg = settings.get("fingerprint", {})
        creds_in = dict(acr_lcd_creds) if acr_lcd_creds is not None else load_acr_lcd_credentials(secrets_path)
        self.lcd_enabled = bool(
            creds_in
            and not self.disable_cloud
            and bool(fp_cfg.get("lcd_enabled", True))
        )
        self.acr_lcd_client = (
            AcrIdentifyClient(creds_in, timeout_s=float(fp_cfg.get("lcd_timeout_s", 8.0)), transport=self.transport)
            if self.lcd_enabled else None
        )
        self.acr_stats: dict[str, Any] = {
            "enabled": self.lcd_enabled,
            "calls": 0,
            "ok": 0,
            "no_match": 0,
            "errors": 0,
            "last_ms": None,
            "last_code": None,
            "last_msg": "就绪待识别" if self.lcd_enabled else "未启用（未配置识台密钥或本地模式）",
        }
        self._last_lcd_ok_wall_ms: int | None = None
        self._pending_closed_segments: list[dict] = []
        self.recent_channel_segments: deque = deque(maxlen=50)
        self._last_active_seg_upsert_mono = 0.0
        self._last_audio_label: str | None = None
        self._sound_novelty = False
        self._acr_thread: threading.Thread | None = None
        if self.lcd_enabled:
            try:
                from .acr_client import downsample_48k_to_16k as _ds_warm
                _ds_warm(b"\x00\x00" * 48000)
            except Exception:
                pass

        # Fusion state (wall epoch ms basis: ts_sec = wall_ms//1000, target_mono_ms = wall_ms)
        from .fusion import FusionConfig, FusionEngine

        self.fusion = FusionEngine(FusionConfig.from_settings(settings))
        self.sampling_cfg = dict(settings.get("sampling") or {})
        from .dwell_gate import DwellGate
        from .local_enrich import LocalEnricher, fit_power_calib
        self.dwell_gate = DwellGate(
            dwell_normal_s=float(self.sampling_cfg.get("dwell_before_vlm_s", 10.0)),
            dwell_ad_s=float(self.sampling_cfg.get("dwell_ad_focus_s", 5.0)),
            grace_s=float(self.sampling_cfg.get("absence_grace_s", 20.0)),
            bridge_s=float(self.sampling_cfg.get("dwell_bridge_s", 2.0)),
        )
        self.dwell_snap = self.dwell_gate.snapshot(profile="normal")
        self.gated_vlm_skips = 0
        self._last_gate_count_mono = 0.0

        en_cfg = dict(settings.get("enrichment") or {})
        self.enricher = enricher if enricher is not None else LocalEnricher(
            self.data_dir,
            face_enabled=bool(en_cfg.get("face_recognition_enabled", True)),
            depth_enabled=bool(en_cfg.get("distance_enabled", True)),
            face_detect_model=str(en_cfg.get("face_detect_model", "/root/models/yolov8n_face.mud")),
            face_feature_model=str(en_cfg.get("face_feature_model", "/root/models/insghtface_webface_r50.mud")),
            depth_model=str(en_cfg.get("depth_model", "/root/models/yolo26n_depth_640x480.mud")),
            compare_th=float(en_cfg.get("face_compare_th", 0.85)),
        )
        self.near_threshold_m = float(en_cfg.get("distance_near_threshold_m", 1.2))
        self.viewer_extra_by_vid: dict[str, dict] = {}
        self.session_id = time.strftime("sess_%Y%m%d_%H%M%S", time.localtime())
        self.last_closed_ts: int | None = None
        self.rows_written = 0
        self.seconds_closed = 0
        self.last_closed_rows: dict[str, dict] = {}
        self.recent_rows_cache: dict[tuple[int, str], dict] = {}

        # Live scene state
        self.people: list[dict] = []
        self.face_crops: dict = {}
        self.keypoints_rel: dict = {}
        self.frame_keypoints_by_vid: dict = {}
        self.box_norm_by_vid: dict = {}
        self._rawframe_cache_jpg = None
        self._rawframe_cache_mono = 0.0
        self.geom_samples: list = []
        self.latest_frame = None
        self.last_scene_ms = 0
        self.frames_read = 0
        self.scene_detects = 0
        self.track_ticks = 0
        self.track_cfg = dict(settings.get("tracking") or {}) if isinstance(settings.get("tracking"), Mapping) else {}
        self.tracking_enabled = bool(self.track_cfg.get("enabled", True))
        self.track_interval_s = max(0.2, min(5.0, float(self.track_cfg.get("tick_interval_s", 0.8))))
        self._last_track_mono = 0.0
        self._track_buffer = None
        if self.tracking_enabled:
            from .person_tracking import TrackingBucketBuffer

            self._track_buffer = TrackingBucketBuffer(
                vote_ratio=float(self.track_cfg.get("bucket_present_vote", 0.5)),
                backfill_max_s=int(self.track_cfg.get("bucket_backfill_max_s", 1)),
            )

        # VLM state
        self.vlm_client = None
        self.map_key = "" if disable_cloud else load_map_personal_key()
        self.vlm_enabled = bool(self.map_key) and not disable_cloud
        self.vlm_model = settings["vlm"]["model_fast"] if settings["vlm"].get("active_model", "fast") == "fast" else settings["vlm"]["model_quality"]
        self.vlm_in_flight = False
        self.vlm_calls = 0
        self.vlm_ok = 0
        self.vlm_fail_streak = 0
        self.vlm_circuit_until_mono = 0.0
        self.vlm_latency_ms = None
        self.vlm_status = "正常" if self.vlm_enabled else "本地模式（未配个人 Key）"
        self.last_vlm_done_mono = 0.0
        self.vlm_done_q: queue.Queue = queue.Queue(maxsize=8)

        # Agent / tool / highlight state
        self.profile = "normal"
        self.highlight_index: int | None = None
        self.agent_busy = False
        self.agent_done_q: queue.Queue = queue.Queue(maxsize=4)
        self.last_agent_answer = ""
        self.activity_log = deque(maxlen=40)
        self.last_vlm_raw = ""
        self._preview_cache_jpg = None
        self._preview_cache_mono = 0.0
        self._ev_buffer: list[str] = []
        self._geom_by_sec: dict[int, list] = {}
        self.event_log_path = self.data_dir / f"events_{self.session_id}.jsonl"
        self._ev_flushed_lines = 0
        self.note = "正在启动测量…"
        self.agent_runs = 0
        self.tool_calls_executed = 0
        self.export_count = 0
        self.preset_idx = 0
        self.preset_questions = [
            "现在大家看得认真吗？说说在场人数和面向电视的情况",
            "请把采样档位切到 ad_focus 重点观察广告，并高亮区间 0",
            "把采样档位切回 normal 常规档",
            "请导出当前的观众秒级数据 CSV 报告",
        ]
        self.custom_sample_interval_s: float | None = None
        self.custom_vlm_interval_s: float | None = None
        self._manual_override_until_mono = 0.0
        self.supervisor_audit_path = self.data_dir / "agent_decisions.jsonl"
        from .agent_supervisor import AgentSupervisor

        self.agent_supervisor = AgentSupervisor(settings, model_name=str(settings.get("agent", {}).get("model_fast", "MiniCPM5-2B")))

        # Dark-mode AI ISP (weak light auto-on, bright light original ISP + full NPU; MiniCPM5 tunable)
        from .vision_front import AiIspFileController, normalize_ai_isp_mode

        isp_cfg = settings.get("ai_isp") if isinstance(settings.get("ai_isp"), Mapping) else {}
        mode_raw = isp_cfg.get("mode", settings.get("camera", {}).get("ai_isp", "auto"))
        self.ai_isp_mode = normalize_ai_isp_mode(mode_raw) or "auto"
        self.ai_isp_active = False
        self.ai_isp_cooldown_s = max(30.0, float(isp_cfg.get("cooldown_s", 120.0)))
        self.ai_isp_exp_on_us = max(5000.0, float(isp_cfg.get("exp_on_threshold_us", 35000.0)))
        self.ai_isp_exp_off_us = max(2000.0, min(self.ai_isp_exp_on_us - 2000.0, float(isp_cfg.get("exp_off_threshold_us", 22000.0))))
        self.ai_isp_luma_on = max(10.0, min(200.0, float(isp_cfg.get("luma_on_threshold", 75.0))))
        self.ai_isp_luma_off = max(self.ai_isp_luma_on + 5.0, min(240.0, float(isp_cfg.get("luma_off_threshold", 100.0))))
        self.ai_isp_auto_hold_s = max(5.0, min(120.0, float(isp_cfg.get("auto_hold_s", 15.0))))
        self.ai_isp_switch_timeout_s = max(5.0, min(60.0, float(isp_cfg.get("switch_timeout_s", 30.0))))
        self.ai_isp_restore_on_exit = bool(isp_cfg.get("restore_on_exit", True))
        self._ai_isp_last_switch_mono = -1e9
        self._ai_isp_luma_ema: float | None = None
        self._ai_isp_exp_ema_us: float | None = None
        self._ai_isp_auto_cand: bool | None = None
        self._ai_isp_auto_since = 0.0
        self._ai_isp_last_light_check_mono = 0.0
        self.ai_isp_switches = 0
        self.ai_isp_last_switch_ms: int | None = None
        self.ai_isp_last_error = ""
        self._ai_isp_req_lock = threading.Lock()
        self._ai_isp_pending_req: dict | None = None
        self._ai_isp_applying = False
        self._main_loop_running = False
        self._ai_isp_file_ctrl = AiIspFileController(backup_dir=self.data_dir / "ai_isp_baseline")

        self._ai_isp_override_path = self.data_dir / "ai_isp_mode_override.json"
        try:
            if self._ai_isp_override_path.is_file():
                ov = json.loads(self._ai_isp_override_path.read_text(encoding="utf-8"))
                m_ov = normalize_ai_isp_mode(ov.get("mode")) if isinstance(ov, Mapping) else None
                if m_ov in ("off", "auto", "on"):
                    self.ai_isp_mode = m_ov
        except Exception:
            pass
        self._ai_isp_startup_target = False
        self._ai_isp_auto_suggested: bool | None = None
        self._ai_isp_auto_last_path = self.data_dir / "ai_isp_auto_last.json"

        # Optional IMU tilt monitoring (default OFF) and battery/power monitoring
        from .imu_monitor import ImuMonitor
        from .power_monitor import PowerMonitor

        imu_cfg = dict(settings.get("imu") or {})
        self.imu_enabled_cfg = bool(imu_cfg.get("enabled", False))
        self.imu_monitor = ImuMonitor(
            enabled=False,
            tilt_warn_deg=float(imu_cfg.get("tilt_warn_deg", 8.0)),
            hold_s=float(imu_cfg.get("hold_s", 3.0)),
            hfov_deg=float(settings.get("camera", {}).get("hfov_deg", 87.0)),
            on_event=self._on_imu_monitor_event,
        )
        try:
            self.enricher.tilt_depth_adjuster = self.imu_monitor.adjust_depth
        except Exception:
            pass

        pwr_cfg = dict(settings.get("power") or {})
        self.power_monitor = PowerMonitor(
            enabled=bool(pwr_cfg.get("enabled", True)),
            warn_soc=float(pwr_cfg.get("warn_soc", 20.0)),
            shutdown_soc=float(pwr_cfg.get("shutdown_soc", 8.0)),
            hold_s=float(pwr_cfg.get("hold_s", 20.0)),
            poll_interval_s=float(pwr_cfg.get("poll_interval_s", 2.0)),
            poweroff_after_exit=bool(pwr_cfg.get("poweroff_after_exit", True)),
            on_event=self._on_power_monitor_event,
        )
        self._power_flush_requested = False
        self._request_poweroff_after_exit = False
        self._ablation_running = False
        self._ablation_result: dict[str, Any] | None = None
        self.tool_ctx = self._make_tool_context()

        self.storage = None
        self.web_server: EmbeddedWebServer | None = None
        self.req_web_port = int(web_port if web_port is not None else settings.get("toolsd", {}).get("port", 8790))
        self.http_host = str(web_host if web_host is not None else settings.get("toolsd", {}).get("host", "127.0.0.1"))
        self.web_auth_token = resolve_web_auth_token(settings, web_token)
        self.cloud_agent = None
        self.cloud_thread = None
        self.audio_thread: threading.Thread | None = None
        self.started_wall_ms = int(time.time() * 1000)

        # Stats config
        self.storage_cfg = settings["storage"]
        self.vlm_cfg = settings["vlm"]
        self._apply_fusion_cadence()
        self.silence_threshold = float(settings["audio"]["silence_rms_threshold"])
        self.silence_timeout_ms = int(float(settings["audio"]["silence_timeout_s"]) * 1000)
        self.batch_commit_s = float(st_cfg.get("batch_commit_s", 5.0))

    # ---------------- Sampling profile & fusion content ----------------

    def _log_event(self, text: str) -> None:
        from .config import redact_text
        self.activity_log.append({"t": time.strftime("%H:%M:%S", time.localtime()), "text": redact_text(str(text))[:110]})

    def _current_sample_interval_s(self) -> float:
        normal_s = float(self.sampling_cfg.get("interval_normal_s", 5.0))
        ad_s = float(self.sampling_cfg.get("interval_ad_focus_s", 2.5))
        eco_s = float(self.sampling_cfg.get("interval_eco_s", 8.0))
        if self.profile == "ad_focus":
            return max(1.0, ad_s)
        if self.profile == "eco":
            return max(3.0, eco_s)
        if self.profile == "custom" and self.custom_sample_interval_s is not None:
            return float(self.custom_sample_interval_s)
        return max(1.0, normal_s)

    def _current_vlm_interval_s(self) -> float:
        if self.profile == "custom" and self.custom_vlm_interval_s is not None:
            return float(self.custom_vlm_interval_s)
        return self._current_sample_interval_s()

    def _apply_fusion_cadence(self) -> None:
        iv_geom = self._current_sample_interval_s()
        iv_vlm = self._current_vlm_interval_s()
        iv = max(iv_geom, iv_vlm)
        c = self.fusion.cfg
        # TTLs follow VLM cadence (labels refresh at vlm_interval_s), while hold window also respects geom cadence.
        self.fusion.cfg = dataclasses.replace(
            c,
            gaze_ttl_ms=int((iv_vlm + 2.0) * 1000),
            posture_ttl_ms=int((iv_vlm * 1.8 + 1.5) * 1000),
            expression_ttl_ms=int((iv_vlm * 1.8 + 2.0) * 1000),
            posture_hold_ttl_ms=int((iv_vlm * 3.5 + 3.0) * 1000),
            expression_hold_ttl_ms=int((iv_vlm * 2.5 + 4.0) * 1000),
            presence_hold_ms=int((iv + 2.0) * 1000),
            backfill_window_s=max(int(c.backfill_window_s), int(iv * 2 + 3)),
        )
        # bridge_s must exceed one sampling interval so a single missed 5s detection does not
        # instantly set allow_vlm=False while state is still active.
        self.dwell_gate.bridge_s = max(float(self.sampling_cfg.get("dwell_bridge_s", 2.0)), float(iv_geom) + 1.0)

    def _content_for_second(self, sound_label: str, sound_active: bool | None = None, content_type: str | None = None, audio_state_code: str | None = None) -> dict:
        sa = self.sound_activity or {}
        is_sound = bool(sound_active) if sound_active is not None else bool(sa.get("sound_active", sound_label != "静音"))
        with self.lock:
            snap = self.content_segmenter.status_snapshot()
        seg_state = snap.get("audio_state")
        active_seg = snap.get("active_segment")
        if seg_state == self._seg_silent_state:
            return {
                "channel_id": None,
                "content_type": "silent",
                "creative_id": None,
                "audio_state": seg_state,
            }
        ch_id = snap.get("channel_id")
        if self.lcd_enabled and ch_id:
            seg_ctype = (active_seg or {}).get("content_type") or "program"
            return {
                "channel_id": ch_id,
                "content_type": seg_ctype,
                "creative_id": (active_seg or {}).get("creative_id"),
                "audio_state": seg_state or "CHANNEL_LOCKED_PROGRAM",
            }
        return {
            "channel_id": ch_id,
            "content_type": content_type or sa.get("content_type") or ("local_sound_active" if is_sound else "silent"),
            "creative_id": None,
            "audio_state": audio_state_code or sa.get("audio_state_code") or ("LOCAL_SOUND" if is_sound else "SILENT_MUTED"),
        }

    # ---------------- Tool context (real Python side effects) ----------------

    def _recent_seconds_rows(self, minutes: int) -> list[dict]:
        now_ts = int(time.time())
        min_ts = now_ts - max(1, int(minutes)) * 60
        with self.lock:
            return [dict(r) for (ts, _vk), r in self.recent_rows_cache.items() if ts >= min_ts]

    def _summarize_rows(self, rows: list[dict], label: str) -> dict:
        by_ts: dict[int, list[dict]] = {}
        for r in rows:
            by_ts.setdefault(int(r["ts_sec"]), []).append(r)
        present_counts = []
        facing_counts = []
        posture_count: dict[str, int] = {}
        gaze_count: dict[str, int] = {}
        for ts, rs in by_ts.items():
            ps = [r for r in rs if r.get("present")]
            present_counts.append(len(ps))
            facing_counts.append(sum(1 for r in ps if r.get("facing_tv")))
            for r in ps:
                po = str(r.get("posture") or "unclear")
                gz = str(r.get("gaze_target") or "unclear")
                posture_count[po] = posture_count.get(po, 0) + 1
                gaze_count[gz] = gaze_count.get(gz, 0) + 1
        n_bins = len(by_ts)
        return {
            "label": label,
            "seconds_buckets": n_bins,
            "avg_present_people": round(sum(present_counts) / n_bins, 2) if n_bins else 0.0,
            "avg_facing_tv_people": round(sum(facing_counts) / n_bins, 2) if n_bins else 0.0,
            "posture_distribution": posture_count,
            "gaze_distribution": gaze_count,
            "note": "未接音频指纹云（本地人数与视线统计，非广告识别分段）",
        }

    def _record_event(self, obj: Mapping[str, Any]) -> None:
        try:
            self._ev_buffer.append(json.dumps(dict(obj), ensure_ascii=False, separators=(",", ":")))
        except Exception:
            pass

    def _flush_event_log(self) -> None:
        if not self._ev_buffer:
            return
        lines = self._ev_buffer[:]
        try:
            self.event_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.event_log_path, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self._ev_flushed_lines += len(lines)
            self._ev_buffer = []
        except Exception:
            pass

    def _compute_formal_window_report(self, minutes: int, label: str) -> dict:
        from .fusion import compute_ad_report

        rows = self._recent_seconds_rows(minutes)
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - max(1, int(minutes)) * 60 * 1000
        seg = {
            "start_ts_ms": start_ms,
            "end_ts_ms": now_ms,
            "creative_id": None,
            "title": label,
            "brand": None,
            "channel_id": None,
            "content_type": "local_attention_window",
        }
        rep = compute_ad_report(seg, rows)
        rep["window_label"] = label
        rep["row_count"] = len(rows)
        rep["viewer_count_distinct"] = len(rep.get("viewers", {}))
        rep["metrics_note"] = "未接音频指纹云；基于本地人数/视线/表情融合秒桶计算，非广告分段归因。"
        try:
            from .industry_metrics import compute_industry_metrics
            extra_rows = []
            if self.storage is not None:
                extra_rows = self.storage.fetch_viewer_extra(
                    session_id=self.session_id,
                    start_ts=int(start_ms // 1000) - 1,
                    end_ts=int(now_ms // 1000) + 1,
                )
            rep["industry_metrics"] = compute_industry_metrics(rows, extra_rows, near_threshold_m=self.near_threshold_m)
        except Exception:
            pass
        return rep

    @staticmethod
    def _window_report_md(rep: Mapping[str, Any]) -> str:
        q = rep.get("quality", {})
        lines = [
            f"### {rep.get('window_label', '窗口指标')}",
            "",
            f"- 时长 {rep.get('duration_s')} 秒，记录行数 {rep.get('row_count', 0)}，观众编号数 {rep.get('viewer_count_distinct', 0)}",
            f"- {rep.get('metrics_note', '')}",
            "",
            "| 指标 | 值 |",
            "|---|---|",
            f"| 平均/峰值在场人数 | {rep.get('avg_present_count')} / {rep.get('peak_present_count')} |",
            f"| 平均注意力占比 attention_rate_est | {rep.get('attention_rate_est')} |",
            f"| ≥2s 注意占比（严格/宽松） | {rep.get('attentive_ge2s_share_strict')} / {rep.get('attentive_ge2s_share_loose')} |",
            f"| 共同观看率 | {rep.get('co_viewing_rate')} |",
            f"| 手机总秒数 / 拿起手机次数 | {rep.get('phone_seconds_total')} / {rep.get('phone_pickup_count')} |",
            f"| VLM 覆盖率 / 几何兜底占比 | {q.get('vlm_coverage_pct')} / {q.get('geometry_fallback_pct')} |",
            "",
        ]
        for vk, m in sorted((rep.get("viewers") or {}).items()):
            lines.append(f"- {vk}：在场比例 {m.get('presence_pct')}，注意占比 {m.get('attention_rate_est')}，手机 {m.get('phone_s')}s，拿起手机 {m.get('phone_pickup_count')} 次")
        im = rep.get("industry_metrics") or {}
        if im:
            lines.append("")
            lines.append("行业同源补充指标：")
            lines.append(f"- MRC 连续≥2秒注意秒占比：{im.get('mrc_attention_2s_seconds_share')}，平均观看人数 VPVH：{im.get('vpvh_avg')}")
            lines.append(f"- 平均观看距离：{im.get('mean_distance_m')} 米（样本 {im.get('distance_sample_count')}）")
            for ml, mm in (im.get("member_attention") or {}).items():
                lines.append(f"- 成员 {ml}：在场 {mm.get('present_seconds')}s，注意占比 {mm.get('attention_rate_est')}，平均距离 {mm.get('mean_distance_m')}m")
        return "\n".join(lines) + "\n"

    def _tool_build_report(self, minutes: int) -> dict:
        rep = self._compute_formal_window_report(int(minutes), f"最近{int(minutes)}分钟正式注意力汇总")
        # Compact agent-facing view (keeps numbers Python-computed and concise)
        slim_viewers = {
            vk: {
                "presence_pct": m.get("presence_pct"),
                "attention_rate_est": m.get("attention_rate_est"),
                "phone_s": m.get("phone_s"),
                "phone_pickup_count": m.get("phone_pickup_count"),
                "reaction_moments": m.get("reaction_moments", [])[:3],
            }
            for vk, m in (rep.get("viewers") or {}).items()
        }
        return {
            "duration_s": rep["duration_s"],
            "avg_present_count": rep["avg_present_count"],
            "peak_present_count": rep["peak_present_count"],
            "attention_rate_est": rep["attention_rate_est"],
            "attentive_ge2s_share_strict": rep["attentive_ge2s_share_strict"],
            "co_viewing_rate": rep["co_viewing_rate"],
            "phone_seconds_total": rep["phone_seconds_total"],
            "phone_pickup_count": rep["phone_pickup_count"],
            "vlm_coverage_pct": rep["quality"]["vlm_coverage_pct"],
            "industry_brief": {
                k: (rep.get("industry_metrics") or {}).get(k)
                for k in ("mrc_attention_2s_seconds_share", "vpvh_avg", "mean_distance_m", "median_distance_m")
            },
            "per_viewer": slim_viewers,
            "note": rep["metrics_note"],
        }

    def _make_tool_context(self):
        from .agent_tools import ToolContext

        return ToolContext(
            live_status_fn=self._tool_live_status,
            recent_ads_fn=lambda n: {"note": "未接音频指纹云，返回最近时间窗统计", "window": self._summarize_rows(self._recent_seconds_rows(min(10, n * 3)), "最近窗口")},
            ad_detail_fn=lambda args: {"note": "未接音频指纹云，无广告分段详情", "window": self._summarize_rows(self._recent_seconds_rows(10), "最近10秒")},
            compare_ads_fn=lambda mode, cid: {"note": "未接音频指纹云，暂不支持广告对比", "window": self._summarize_rows(self._recent_seconds_rows(15), "最近15秒")},
            build_report_fn=self._tool_build_report,
            timeline_fn=self._tool_content_timeline,
            set_sampling_fn=lambda p: self._tool_set_sampling(p, source="manual"),
            tune_sampling_fn=lambda params: self._tool_tune_sampling(params, source="agent"),
            highlight_fn=self._tool_highlight,
            export_fn=self._do_export,
        )

    def _tool_live_status(self) -> dict:
        with self.lock:
            viewers = self._live_viewers_locked()
            return {
                "running": not self.stop_event.is_set(),
                "paused": self.paused,
                "sampling_profile": self.profile,
                "vlm_interval_s": round(self._current_vlm_interval_s(), 2),
                "sample_interval_s": round(self._current_sample_interval_s(), 2),
                "ai_isp": self.ai_isp_mode,
                "ai_isp_active": bool(self.ai_isp_active),
                "sound_label": self.sound_label,
                "channel_name": self.content_segmenter.channel_name if self.lcd_enabled else None,
                "channel_id": self.content_segmenter.channel_id if self.lcd_enabled else None,
                "content_note": (f"当前频道：{self.content_segmenter.channel_name}" if (self.lcd_enabled and self.content_segmenter.channel_name) else ("频道识别中（暂未锁定频道）" if self.lcd_enabled else "本地声场监测（未接音频指纹云）")),
                "vlm_status": self.vlm_status,
                "viewers": [
                    {
                        "id": r.get("viewer_key"),
                        "present": bool(r.get("present")),
                        "facing_tv": bool(r.get("facing_tv")),
                        "gaze_target": r.get("gaze_target"),
                        "posture": r.get("posture"),
                        "expression": r.get("expression"),
                    }
                    for r in viewers
                ],
            }

    def _tool_set_sampling(self, profile: str, source: str = "manual") -> dict:
        with self.lock:
            self.profile = str(profile)
            self.custom_sample_interval_s = None
            self.custom_vlm_interval_s = None
            if source != "supervisor":
                self._manual_override_until_mono = time.monotonic() + float(self.agent_supervisor.cfg.get("manual_override_s", 180.0))
            self._apply_fusion_cadence()
            iv = round(self._current_sample_interval_s(), 2)
            iv_v = round(self._current_vlm_interval_s(), 2)
            self.note = f"采样档位已切换为 {self.profile}（本地 {iv}s / VLM {iv_v}s）"
            self._log_event(f"{'MiniCPM5主动' if source == 'supervisor' else '工具'}切换档位 -> {self.profile}")
            return {"ok": True, "profile": self.profile, "sample_interval_s": iv, "vlm_interval_s": iv_v, "source": source}

    def _tool_tune_sampling(self, params: dict, source: str = "agent") -> dict:
        """Apply validated tuning (numeric cadence fields + optional ai_isp mode)."""
        params = dict(params or {})
        has_freq = ("sample_interval_s" in params) or ("vlm_interval_s" in params)
        has_num = has_freq or ("dwell_s" in params)
        has_isp = "ai_isp" in params and params.get("ai_isp") is not None

        with self.lock:
            if has_num:
                cur_s = self._current_sample_interval_s()
                cur_v = self._current_vlm_interval_s()
                cur_d = float(self.dwell_gate.dwell_normal_s)
                new_s = float(params.get("sample_interval_s", cur_s))
                new_v = float(params.get("vlm_interval_s", cur_v))
                if "sample_interval_s" in params and "vlm_interval_s" not in params and self.profile != "custom":
                    new_v = max(new_v, new_s)
                new_v = max(new_v, new_s)
                new_d = float(params.get("dwell_s", cur_d))
                if has_freq:
                    self.profile = "custom"
                    self.custom_sample_interval_s = round(max(2.0, min(15.0, new_s)), 2)
                    self.custom_vlm_interval_s = round(max(3.0, min(30.0, new_v)), 2)
                self.dwell_gate.set_normal_dwell(new_d)
                self.dwell_snap = self.dwell_gate.snapshot(profile=self.profile)
                if source != "supervisor":
                    self._manual_override_until_mono = time.monotonic() + float(self.agent_supervisor.cfg.get("manual_override_s", 180.0))
                self._apply_fusion_cadence()
                self.note = f"调参已生效（{'MiniCPM5主动' if source == 'supervisor' else '工具'}）：本地 {self._current_sample_interval_s():.2f}s / MiniCPM-V {self._current_vlm_interval_s():.2f}s / 驻留 {self.dwell_gate.target_dwell_s(self.profile):.2f}s"
                self._log_event(self.note)
            elif has_isp and source != "supervisor":
                self._manual_override_until_mono = time.monotonic() + float(self.agent_supervisor.cfg.get("manual_override_s", 180.0))

            res_num = {
                "ok": True, "profile": self.profile, "sample_interval_s": round(self._current_sample_interval_s(), 2),
                "vlm_interval_s": round(self._current_vlm_interval_s(), 2),
                "dwell_before_vlm_s": round(float(self.dwell_gate.target_dwell_s(self.profile)), 2), "source": source,
            }

        if not has_isp:
            return res_num

        from .vision_front import normalize_ai_isp_mode

        m = normalize_ai_isp_mode(params.get("ai_isp"))
        if m is None:
            return {**res_num, "ok": False, "error": "ai_isp 只能是 off / auto / on 之一"}
        sw = self._do_ai_isp_switch(
            m == "on",
            reason=f"{source} 调参 ai_isp={m}",
            source=source,
            desired_mode=m,
        )
        if source != "supervisor":
            self._manual_override_until_mono = time.monotonic() + float(self.agent_supervisor.cfg.get("manual_override_s", 180.0))
        with self.lock:
            self.note = sw["note"]
        return {**res_num, **sw}


    # ---------------- IMU / Power monitor hooks ----------------

    def _on_imu_monitor_event(self, ev: dict) -> None:
        # Never acquire self.lock or monitor locks here (called from monitor thread)
        try:
            self._log_event(str(ev.get("text") or ev.get("type") or ""))
        except Exception:
            pass

    def _on_power_monitor_event(self, ev: dict) -> None:
        # Only set plain flags and append event log; main thread / finally do actual IO and poweroff
        try:
            self._log_event(str(ev.get("text") or ev.get("type") or ""))
            if ev.get("flush_data"):
                self._power_flush_requested = True
            if ev.get("type") == "low_battery_protect":
                self.exit_reason = "low_battery_protect"
                self._request_poweroff_after_exit = bool(ev.get("poweroff_after_exit", True))
                self.stop_event.set()
        except Exception:
            pass

    # ---------------- Dark-mode AI ISP pipeline switching (main-loop owned) ----------------

    def ai_isp_state_dict(self) -> dict[str, Any]:
        return {
            "mode": self.ai_isp_mode,
            "active": bool(self.ai_isp_active),
            "startup_target_on": bool(self._ai_isp_startup_target),
            "startup_only_note": "ai_isp 启动定档一次生效，运行中修改仅保存到下次启动",
            "exposure_us": round(self._ai_isp_exp_ema_us, 0) if self._ai_isp_exp_ema_us is not None else None,
            "ambient_luma": round(self._ai_isp_luma_ema, 1) if self._ai_isp_luma_ema is not None else None,
            "switches": self.ai_isp_switches,
            "last_switch_ms": self.ai_isp_last_switch_ms,
            "last_error": self.ai_isp_last_error,
            "cooldown_s": self.ai_isp_cooldown_s,
            "exp_on_threshold_us": self.ai_isp_exp_on_us,
            "exp_off_threshold_us": self.ai_isp_exp_off_us,
        }

    def _prepare_ai_isp_for_startup(self) -> None:
        """Once-per-process AI ISP startup mode selection BEFORE camera open & first NPU model load.

        VNPU slicing is process-global in the board middleware. Official night-vision apps also set
        maix_npu_ai_isp before opening camera/loading models. In-process hot close/reload of NPU models
        was proven on board (2026-12-31) to mismatch model NPU slice vs active AI ISP and cause segfault,
        so startup sets official config once and never reloads models mid-run.
        """
        try:
            from .vision_front import refresh_sys_config_cache

            mode = self.ai_isp_mode if self.ai_isp_mode in ("off", "auto", "on") else "auto"
            if mode == "on":
                target = True
            elif mode == "off":
                target = False
            else:
                target = False
                pre_info: dict[str, Any] | None = None
                if hasattr(self.vision, "precheck_light_for_startup"):
                    try:
                        info = self.vision.precheck_light_for_startup(n_frames=12)
                        if isinstance(info, dict):
                            pre_info = info
                    except Exception:
                        pre_info = None
                if pre_info is not None:
                    exp_us = pre_info.get("exp_us")
                    luma = pre_info.get("luma")
                    if exp_us is not None and 100.0 <= float(exp_us) <= 500000.0:
                        self._ai_isp_exp_ema_us = float(exp_us)
                        target = self._decide_auto_startup_from_exposure(float(exp_us))
                    elif luma is not None:
                        self._ai_isp_luma_ema = float(luma)
                        target = float(luma) < self.ai_isp_luma_on
                if mode == "auto":
                    self._save_last_auto_choice(bool(target))

            self._ai_isp_startup_target = bool(target)
            self._ai_isp_file_ctrl.apply_enabled(bool(target))
            refresh_sys_config_cache()
        except Exception as exc:
            self.ai_isp_last_error = f"startup_cfg:{type(exc).__name__}"

    def _load_last_auto_choice(self) -> bool | None:
        try:
            p = getattr(self, "_ai_isp_auto_last_path", None)
            if p is None or not p.is_file():
                return None
            d = json.loads(p.read_text(encoding="utf-8"))
            v = d.get("auto_on") if isinstance(d, Mapping) else None
            return bool(v) if isinstance(v, bool) else None
        except Exception:
            return None

    def _save_last_auto_choice(self, on: bool) -> None:
        try:
            p = getattr(self, "_ai_isp_auto_last_path", None)
            if p is None:
                return
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"auto_on": bool(on), "ts_ms": int(time.time() * 1000)}))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except Exception:
            pass

    def _decide_auto_startup_from_exposure(self, exp_us: float) -> bool:
        """Startup hysteresis: >= exp_on opens, <= exp_off closes, middle band keeps last auto choice (first time off)."""
        if exp_us >= self.ai_isp_exp_on_us:
            return True
        if exp_us <= self.ai_isp_exp_off_us:
            return False
        prev = self._load_last_auto_choice()
        return bool(prev) if prev is not None else False

    def _persist_ai_isp_mode_override(self, mode: str) -> None:
        try:
            p = self._ai_isp_override_path
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            payload = json.dumps({"mode": mode, "saved_at_ms": int(time.time() * 1000)}, ensure_ascii=False)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except Exception as exc:
            self.ai_isp_last_error = f"override_save:{type(exc).__name__}"

    def _do_ai_isp_switch(self, target_on: bool, reason: str = "", now_mono: float | None = None, desired_mode: str | None = None, source: str = "agent") -> dict:
        """Record AI ISP mode for NEXT startup only; NEVER reopen camera or reload NPU models mid-run."""
        from .vision_front import normalize_ai_isp_mode

        m = normalize_ai_isp_mode(desired_mode) if desired_mode is not None else ("on" if target_on else "off")
        if m not in ("off", "auto", "on"):
            m = "on" if target_on else "off"
        with self.lock:
            self.ai_isp_mode = m
            self._ai_isp_auto_cand = None
        self._persist_ai_isp_mode_override(m)
        note = (
            f"AI ISP 档位已设为 {m} 并保存（下次启动生效；当前运行保持{'开启' if self.ai_isp_active else '关闭'}，"
            "不在运行中重开相机/切换 NPU 切片以保证稳定）"
        )
        self._log_event(note)
        next_on = (True if m == "on" else (False if m == "off" else None))
        return {
            "ok": True,
            "ai_isp": m,
            "ai_isp_active": bool(self.ai_isp_active),
            "changed": False,
            "deferred_to_next_start": True,
            "next_start_ai_isp_on": next_on,
            "note": note,
        }

    def request_ai_isp(self, target_on: bool, reason: str = "", source: str = "agent", desired_mode: str | None = None) -> dict:
        return self._do_ai_isp_switch(target_on, reason=reason, desired_mode=desired_mode)

    def _service_ai_isp_requests(self) -> None:
        # Runtime AI ISP requests are handled synchronously without touching the pipeline; kept as a no-op hook.
        with self._ai_isp_req_lock:
            req = self._ai_isp_pending_req
            self._ai_isp_pending_req = None
        if req is not None and (req.get("event") is None or not req["event"].is_set()):
            res = self._do_ai_isp_switch(bool(req.get("target_on")), reason=str(req.get("reason") or ""))
            req["result"] = res
            if req.get("event") is not None:
                req["event"].set()

    def _service_ai_isp_auto(self, now_mono: float) -> None:
        """Track exposure/luma EMA for display & suggestion only; NEVER hot-switch AI ISP mid-run."""
        if (now_mono - self._ai_isp_last_light_check_mono) >= 1.5:
            self._ai_isp_last_light_check_mono = now_mono
            exp_us = None
            if hasattr(self.vision, "get_exposure_us"):
                try:
                    exp_us = self.vision.get_exposure_us()
                except Exception:
                    exp_us = None
            if exp_us is not None and 100.0 <= float(exp_us) <= 500000.0:
                self._ai_isp_exp_ema_us = float(exp_us) if self._ai_isp_exp_ema_us is None else (0.7 * self._ai_isp_exp_ema_us + 0.3 * float(exp_us))
            frame = self.latest_frame
            if frame is not None and hasattr(frame, "to_bytes"):
                try:
                    import numpy as np

                    w, h = int(frame.width()), int(frame.height())
                    raw = frame.to_bytes()
                    if raw and len(raw) >= w * h * 3:
                        arr = np.frombuffer(raw, dtype=np.uint8)[: w * h * 3].reshape(h, w, 3)[::8, ::8].astype(np.float32)
                        luma = float((0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).mean())
                        self._ai_isp_luma_ema = luma if self._ai_isp_luma_ema is None else (0.75 * self._ai_isp_luma_ema + 0.25 * luma)
                except Exception:
                    pass

        # Suggested next-start auto decision (informational only, no pipeline switch)
        cand: bool | None = None
        if self._ai_isp_exp_ema_us is not None:
            if self._ai_isp_exp_ema_us >= self.ai_isp_exp_on_us:
                cand = True
            elif self._ai_isp_exp_ema_us <= self.ai_isp_exp_off_us:
                cand = False
            else:
                cand = bool(self.ai_isp_active)
        elif self._ai_isp_luma_ema is not None:
            cand = self._ai_isp_luma_ema < self.ai_isp_luma_on
        self._ai_isp_auto_suggested = cand

    def _supervisor_tool_exec(self, tool_name: str, tool_args: dict, source: str = "supervisor"):
        from .agent_tools import execute_tool, validate_and_clamp

        if tool_name == "tune_sampling":
            clean = validate_and_clamp("tune_sampling", tool_args, caller="measurement_agent")
            return self._tool_tune_sampling(clean, source=source)
        if tool_name == "control_sampling":
            clean = validate_and_clamp("control_sampling", tool_args, caller="measurement_agent")
            return self._tool_set_sampling(clean["profile"], source=source)
        if tool_name == "highlight_timeline":
            return execute_tool("highlight_timeline", tool_args, self.tool_ctx, caller="measurement_agent")
        raise RuntimeError(f"主动决策不允许调用工具: {tool_name}")

    def _supervisor_llm_call(self, messages: list[dict[str, Any]]) -> tuple[str, float]:
        from .http_util import post_json

        url = str(self.vlm_cfg["base_url"]).rstrip("/") + "/chat/completions"
        headers = {"Authorization": "Bearer " + str(self.map_key)} if self.map_key else {}
        payload = {
            "model": self.agent_supervisor.model_name,
            "messages": messages,
            "temperature": 0.2,
            # MiniCPM5-2B is a reasoning model on MAP: reasoning tokens consume max_tokens first.
            # 240 truncated JSON to empty/partial content (measured 231-240 reasoning tokens); 1024 verified stop.
            "max_tokens": 1024,
            "stream": False,
            # MAP supports disabling thinking on MiniCPM5-2B: measured ~0.41s and ~28 output tokens vs seconds & hundreds of thinking tokens.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        t0 = time.monotonic()
        resp = post_json(url, payload, headers=headers, timeout=20.0, transport=self.transport)
        lat_ms = (time.monotonic() - t0) * 1000.0
        choices = resp.get("choices") if isinstance(resp, Mapping) else None
        if not choices or not isinstance(choices[0], Mapping):
            raise RuntimeError("MiniCPM5 返回缺少 choices")
        msg = choices[0].get("message")
        if not isinstance(msg, Mapping):
            raise RuntimeError("MiniCPM5 返回 message 异常")
        return str(msg.get("content") or ""), lat_ms

    def _supervisor_build_context(self) -> tuple[list[dict], dict]:
        win_s = int(self.agent_supervisor.cfg.get("window_seconds", 120))
        now_ts = int(time.time())
        with self.lock:
            rows = [dict(r) for (ts, _vk), r in self.recent_rows_cache.items() if ts >= now_ts - win_s]
            sa = dict(self.sound_activity or {})
            profile = self.profile
        summary = self._summarize_rows(rows, f"最近{win_s}秒")
        pres = [r for r in rows if r.get("present")]
        summary_person_s = len(pres)
        facing_s = sum(1 for r in pres if r.get("facing_tv"))
        phone_s = sum(1 for r in pres if r.get("gaze_target") == "phone")
        mo_until = self._manual_override_until_mono
        nm = time.monotonic()
        mo_text = f"人工接管保护中（剩余 {int(max(0.0, mo_until - nm))}s）" if nm < mo_until else "无人工接管（自动调参生效中）"
        vlm_brief = f"累计成功 {self.vlm_ok}/{self.vlm_calls}（当前状态：{self.vlm_status}）"
        ctx = {
            "present_person_s": summary_person_s,
            "facing_tv_person_s": facing_s,
            "phone_person_s": phone_s,
            "sound_label": self.sound_label,
            "vad_active": bool(sa.get("vad_active")),
            "profile": profile,
            "sample_interval_s": round(self._current_sample_interval_s(), 2),
            "vlm_interval_s": round(self._current_vlm_interval_s(), 2),
            "dwell_s": round(float(self.dwell_gate.target_dwell_s(profile)), 2),
            "ai_isp": self.ai_isp_mode,
            "ai_isp_active": bool(self.ai_isp_active),
            "ambient_luma": round(self._ai_isp_luma_ema, 1) if self._ai_isp_luma_ema is not None else None,
            "exposure_ms": round(self._ai_isp_exp_ema_us / 1000.0, 1) if self._ai_isp_exp_ema_us is not None else None,
            "dwell_state": (self.dwell_snap or {}).get("state"),
            "allow_vlm": (self.dwell_snap or {}).get("allow_vlm"),
            "vlm_brief": vlm_brief,
            "manual_override_text": mo_text,
            "manual_override_until_mono": mo_until,
            "recent_decisions": self.agent_supervisor.decisions[-3:],
        }
        return rows, ctx

    def _supervisor_loop(self) -> None:
        while not self.stop_event.is_set():
            nm = time.monotonic()
            wait_s = min(2.0, max(0.2, self.agent_supervisor.next_due_mono - nm))
            if self.stop_event.wait(wait_s):
                break
            nm = time.monotonic()
            if nm < self.agent_supervisor.next_due_mono:
                continue
            if not self.agent_supervisor.enabled or not self.map_key:
                self.agent_supervisor.next_due_mono = nm + self.agent_supervisor.interval_s
                continue
            if self.paused:
                self.agent_supervisor.skipped_paused += 1
                self.agent_supervisor.next_due_mono = nm + self.agent_supervisor.interval_s
                continue
            try:
                rows, ctx = self._supervisor_build_context()
                if int(ctx["present_person_s"]) <= 0:
                    self.agent_supervisor.record_skip("no_viewer", nm)
                    continue
                entry = self.agent_supervisor.execute_step(
                    summary=self._summarize_rows(rows, f"最近{int(self.agent_supervisor.cfg.get('window_seconds', 120))}秒"),
                    ctx=ctx,
                    llm_fn=self._supervisor_llm_call,
                    tool_exec_fn=self._supervisor_tool_exec,
                    now_mono=nm,
                )
                try:
                    rec = dict(entry)
                    rec["session_id"] = self.session_id
                    with open(self.supervisor_audit_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                except Exception:
                    pass
                act_txt = entry.get("action")
                if entry.get("executed_action"):
                    self._log_event(f"MiniCPM5主动决策执行 {entry.get('tool_name')} {entry.get('applied_args')}（{entry.get('reason_zh')}）")
                else:
                    self._log_event(f"MiniCPM5主动决策：{act_txt}（{entry.get('reason_zh', '')[:40]}）")
            except Exception as exc:
                self.agent_supervisor.last_error = f"{type(exc).__name__}: {str(exc)[:80]}"
                self.agent_supervisor.next_due_mono = nm + self.agent_supervisor.interval_s

    def _run_ablation_async(self, minutes: float | None) -> dict:
        with self.lock:
            if self._ablation_running:
                return {"ok": True, "started": False, "message": "贡献度对比正在计算中，请稍候"}
            self._ablation_running = True
        self._ablation_minutes = minutes
        threading.Thread(target=self._run_ablation_worker, daemon=True).start()
        return {"ok": True, "started": True, "message": "已开始对录制事件做本地回放对比（不消耗云端调用）"}

    def _run_ablation_worker(self) -> None:
        from .fusion import compute_vlm_contribution

        try:
            lines: list[str] = []
            if self.event_log_path.is_file():
                lines = self.event_log_path.read_text(encoding="utf-8").splitlines()
            with self.lock:
                lines.extend(list(self._ev_buffer))
            minutes = getattr(self, "_ablation_minutes", None)
            now_ts = time.time()
            events: list[dict[str, Any]] = []
            for ln in lines:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    e = json.loads(ln)
                except Exception:
                    continue
                if e.get("type") not in ("geom", "vlm"):
                    continue
                if minutes is not None and float(minutes) > 0:
                    t_sec = float(e["ts_sec"]) if e.get("type") == "geom" else float(e.get("target_ms", 0.0)) / 1000.0
                    if t_sec < now_ts - float(minutes) * 60.0:
                        continue
                events.append(e)
            label = f"最近{int(minutes)}分钟" if minutes and float(minutes) > 0 else "当前 session 全部录制事件"
            res = compute_vlm_contribution(events, cfg=self.fusion.cfg)
            res["window_label"] = label
            res["computed_at"] = time.strftime("%H:%M:%S")
            res["session_id"] = self.session_id
            with self.lock:
                self._ablation_result = res
        except Exception as exc:
            with self.lock:
                self._ablation_result = {"ok": False, "error": f"回放计算异常：{type(exc).__name__}: {str(exc)[:100]}"}
        finally:
            with self.lock:
                self._ablation_running = False

    def _tool_highlight(self, ad_index: int) -> dict:
        with self.lock:
            self.highlight_index = int(ad_index)
            self.note = f"已高亮标记本地时间轴区间 #{self.highlight_index}"
            return {"ok": True, "highlight_ad_index": self.highlight_index, "note": "本地时间轴区间高亮"}

    def _do_export(self, scope: str) -> dict:
        export_dir = self.data_dir / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        ts_tag = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        files = []
        total_rows = 0
        with self.lock:
            if scope in ("viewer_seconds", "segments", "ad_reports"):
                # Always export real viewer_seconds CSV + summary JSON (ACR segment table empty)
                csv_path = export_dir / f"viewer_seconds_{ts_tag}.csv"
                # Export current session rows (exporting all historical sessions on A53 takes 15s+ CPU)
                n = self.storage.export_csv("viewer_seconds", csv_path, session_id=self.session_id)
                files.append(str(csv_path))
                total_rows += int(n)
            summary_path = export_dir / f"session_summary_{scope}_{ts_tag}.json"
            live = self._tool_live_status()
            window = self._summarize_rows(self._recent_seconds_rows(30), "最近30秒")
            payload = {
                "session_id": self.session_id,
                "exported_at_ms": int(time.time() * 1000),
                "scope": scope,
                "note": "导出当前 session 的秒级指标与最近 10 分钟汇总（含行业同源补充指标）；未接音频指纹云",
                "live_status": live,
                "window_summary": window,
            }
            tmp = summary_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, summary_path)
            files.append(str(summary_path))
            try:
                rep = self._compute_formal_window_report(10, "导出时刻最近10分钟注意力指标汇总")
                rep_json = summary_path.parent / f"window_metrics_{ts_tag}.json"
                rep_md = summary_path.parent / f"window_metrics_{ts_tag}.md"
                rep_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
                rep_md.write_text(self._window_report_md(rep), encoding="utf-8")
                files.extend([str(rep_json), str(rep_md)])
            except Exception:
                pass
            self.export_count += 1
            self._log_event(f"导出数据与指标报告文件 {len(files)} 个")
            self.note = f"已导出数据文件（{len(files)} 个），观众秒级行累计已写入 {self.rows_written}"
        return {"ok": True, "scope": scope, "files": files, "viewer_rows_in_csv": total_rows}

    # ---------------- Audio capture thread (passive only, never speaker) ----------------

    def _audio_loop(self) -> None:
        sr = int(self.settings["audio"]["capture_rate"])
        while not self.stop_event.is_set():
            try:
                raw, frames = self.audio.read_available_chunk(max_ms=50)
                if raw and frames > 0:
                    with self.ring_lock:
                        self.ring.write(bytes(raw))
                    self.audio_frames_total += int(frames)
                    rms = self._rms_amp(bytes(raw))
                    now_mono_ms = time.monotonic() * 1000.0
                    sa = self.sound_monitor.feed(bytes(raw), now_mono_ms / 1000.0)
                    with self.lock:
                        scode = str(sa.get("label") or "")
                        if self._last_audio_label is not None and scode != self._last_audio_label:
                            self._sound_novelty = True
                        self._last_audio_label = scode
                        self.content_segmenter.on_audio_level(float(sa.get("rms", rms)), now_mono_ms, int(time.time() * 1000))
                    with self.ring_lock:
                        self.audio_rms = round(rms, 1)
                        self.sound_activity = sa
                        self.sound_label = sa["label"]
                        self.sound_active = bool(sa["sound_active"])
                        if self.sound_active:
                            self._last_audible_mono_ms = now_mono_ms
                else:
                    time.sleep(0.02)
            except Exception:
                self.audio_errors += 1
                time.sleep(0.05)

    # ---------------- Live Channel Detection worker (mic ring -> LCD -> segmenter) ----------------

    def _channel_status_locked(self) -> dict:
        snap = self.content_segmenter.status_snapshot()
        seg = snap.get("active_segment") or {}
        now_w = int(time.time() * 1000)
        last_ok_w = self._last_lcd_ok_wall_ms
        return {
            "enabled": self.lcd_enabled,
            "locked": bool(snap.get("channel_id")),
            "channel_id": snap.get("channel_id"),
            "channel_name": snap.get("channel_name"),
            "ambiguous": bool(snap.get("channel_ambiguous")),
            "audio_state": snap.get("audio_state"),
            "segment": {
                "segment_id": seg.get("segment_id"),
                "start_ts_ms": seg.get("start_ts_ms"),
                "content_type": seg.get("content_type"),
                "title": seg.get("title"),
            } if seg else None,
            "last_ok_age_s": round(max(0.0, (now_w - last_ok_w) / 1000.0), 1) if last_ok_w else None,
            "stats": dict(self.acr_stats),
        }

    def _public_channel_status(self) -> dict:
        with self.lock:
            return self._channel_status_locked()

    def _acr_step_once(self) -> bool:
        """Run at most one scheduled LCD query. Network call never holds self.lock."""
        from .acr_client import pcm_to_wav_bytes, downsample_48k_to_16k

        if self.stop_event.is_set() or self.paused or not self.lcd_enabled or self.acr_lcd_client is None:
            return False

        window_s = float(self.settings["audio"].get("window_seconds", 7.5))
        min_buffer_s = min(3.5, window_s)
        with self.ring_lock:
            buffered_s = self.ring.retained_seconds
        with self.lock:
            self.acr_stats["ring_buffered_s"] = round(buffered_s, 2)
        if buffered_s < min_buffer_s:
            with self.lock:
                self.acr_stats["last_msg"] = "缓冲麦克风音频中"
            return False

        now_mono_ms = time.monotonic() * 1000.0
        with self.lock:
            novelty = bool(self._sound_novelty)
            self._sound_novelty = False
            plan = self.content_segmenter.tick(now_mono_ms, novelty=novelty)

        if not plan.wants_lcd:
            with self.lock:
                self.acr_stats["last_msg"] = f"按间隔等待（{plan.reason}）"
            return False

        win_ms = max(3000, int(round(float(plan.window_seconds) * 1000.0)))
        with self.ring_lock:
            _, pcm_cap = self.ring.last_n_ms_samples(win_ms)
        cap_rate = int(self.settings["audio"]["capture_rate"])
        q_rate = int(self.settings["audio"]["query_rate"])
        try:
            if cap_rate == 48000 and q_rate == 16000:
                pcm_q = downsample_48k_to_16k(pcm_cap)
            elif cap_rate == q_rate:
                pcm_q = pcm_cap
            else:
                # Generic integer stride fallback for non-standard rates
                step = max(1, int(round(cap_rate / float(q_rate))))
                from array import array as _arr
                import sys as _sys
                a = _arr("h")
                a.frombytes(pcm_cap[: len(pcm_cap) - (len(pcm_cap) % 2)])
                if _sys.byteorder != "little":
                    a.byteswap()
                b = _arr("h", a[::step])
                if _sys.byteorder != "little":
                    b.byteswap()
                pcm_q = b.tobytes()
            wav_bytes = pcm_to_wav_bytes(pcm_q, sample_rate=q_rate)
        except Exception as exc:
            with self.lock:
                self.acr_stats["errors"] += 1
                self.acr_stats["last_msg"] = f"PCM 转换异常: {type(exc).__name__}"
            return False

        t0 = time.monotonic()
        with self.lock:
            self.acr_stats["calls"] += 1
            self.acr_stats["last_msg"] = "识别中"
        try:
            outcome = self.acr_lcd_client.identify(wav_bytes, data_type="audio")
        except Exception as exc:
            with self.lock:
                self.acr_stats["errors"] += 1
                self.acr_stats["last_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                self.acr_stats["last_msg"] = f"网络异常: {type(exc).__name__}"
            return True

        dt_ms = round((time.monotonic() - t0) * 1000.0, 1)
        now_w_ms = int(time.time() * 1000)
        with self.lock:
            self.acr_stats["last_ms"] = dt_ms
            self.acr_stats["last_code"] = outcome.status_code
            self.content_segmenter.on_lcd_result(now_w_ms, outcome)
            closed = self.content_segmenter.pop_closed_segments()
            if closed:
                self._pending_closed_segments.extend(closed)
                for seg in closed:
                    self.recent_channel_segments.append(dict(seg))
            if outcome.ok and outcome.channels:
                self.acr_stats["ok"] += 1
                self._last_lcd_ok_wall_ms = now_w_ms
                self.acr_stats["last_msg"] = f"已识别 {outcome.channels[0].title}"
            elif outcome.status_code in (1001, 2004):
                self.acr_stats["no_match"] += 1
                self.acr_stats["last_msg"] = "未匹配（环境声/库外内容）" if outcome.status_code == 1001 else "声音过弱或过短，未提取到有效指纹"
            else:
                self.acr_stats["errors"] += 1
                self.acr_stats["last_msg"] = f"接口返回 {outcome.status_code}: {str(outcome.status_msg)[:24]}"
        return True

    def _acr_loop(self) -> None:
        while not self.stop_event.is_set():
            did = False
            try:
                did = self._acr_step_once()
            except Exception as exc:
                from .config import redact_text
                with self.lock:
                    self.acr_stats["errors"] += 1
                    self.acr_stats["last_msg"] = f"识台循环异常: {type(exc).__name__}"
                    self.acr_stats["last_exc"] = redact_text(str(exc)[:160])
                self.stop_event.wait(1.0)
            self.stop_event.wait(0.25 if did else 0.5)

    def _flush_acr_segments(self, now_mono: float) -> None:
        """Persist closed and current open segments from main thread (never touches closed storage)."""
        if self.storage is None:
            return
        with self.lock:
            closed = self._pending_closed_segments
            self._pending_closed_segments = []
            active_seg = self.content_segmenter.status_snapshot().get("active_segment")
            do_active = active_seg is not None and (now_mono - self._last_active_seg_upsert_mono) >= 10.0
            if do_active:
                self._last_active_seg_upsert_mono = now_mono
        batch = list(closed)
        if active_seg is not None and do_active:
            batch.append(dict(active_seg))
        if batch:
            try:
                self.storage.upsert_segments(batch, session_id=self.session_id)
            except Exception:
                pass

    def _tool_content_timeline(self, minutes: int) -> dict:
        minutes = max(1, min(180, int(minutes)))
        if not self.lcd_enabled:
            return {"note": "未接音频指纹云，播放频道时间轴未开启", "window": self._summarize_rows(self._recent_seconds_rows(minutes), "最近窗口")}
        cutoff_ms = int(time.time() * 1000) - minutes * 60000
        with self.lock:
            segs = [
                dict(s) for s in self.recent_channel_segments
                if int(s.get("end_ts_ms") or s.get("start_ts_ms") or 0) >= cutoff_ms
            ]
            active = self.content_segmenter.status_snapshot().get("active_segment")
            if active and int(active.get("start_ts_ms") or 0) >= cutoff_ms - 600000:
                segs.append(dict(active))
            ch_name = self.content_segmenter.channel_name
        slim = [
            {
                "channel_name": s.get("channel_name") or ch_name,
                "channel_id": s.get("channel_id"),
                "content_type": s.get("content_type"),
                "start_ts_ms": s.get("start_ts_ms"),
                "end_ts_ms": s.get("end_ts_ms"),
                "end_reason": s.get("end_reason"),
                "ongoing": s.get("end_ts_ms") is None,
            }
            for s in segs
        ]
        return {"channel_now": ch_name, "segments": slim[-30:], "note": "直播频道识别分段（识台结果，非广告创意归因）"}

    # ---------------- MiniCPM-V worker (single-in-flight) ----------------

    def _vlm_worker(self, job: dict) -> None:
        from .contact_sheet import compose_contact_sheet_jpeg
        from .vlm_client import VlmClient, parse_vlm_content
        from .fusion import VlmRecord
        from .config import redact_text

        t0 = time.monotonic()
        try:
            jpg = compose_contact_sheet_jpeg(job["frame"], job["people"], job["face_crops"])
            content, meta = self.vlm_client.verify_audience(
                jpg,
                job["prompt_text"],
                extra_context_text=job["extra_context"],
            )
            allowed = [p["id"] for p in job["people"]]
            try:
                parsed = parse_vlm_content(content, allowed_ids=allowed)
            except Exception as pexc:
                raise RuntimeError(f"解析失败({type(pexc).__name__}: {pexc}) raw=" + repr(content[:160])) from None
            records = []
            for item in parsed.items.values():
                records.append(
                    VlmRecord(
                        viewer_key=item.viewer_key,
                        target_mono_ms=float(job["capture_wall_ms"]),
                        gaze_target=item.gaze_target,
                        posture=item.posture,
                        activity=item.activity,
                        expression=item.expression,
                        confidence=item.confidence,
                        present=True,
                    )
                )
            latency = (time.monotonic() - t0) * 1000.0
            self.vlm_done_q.put(
                ("ok", {
                    "records": records,
                    "count": len(records),
                    "latency_ms": round(latency, 1),
                    "capture_wall_ms": job["capture_wall_ms"],
                    "meta": meta,
                    "raw": content,
                })
            )
        except Exception as exc:
            latency = (time.monotonic() - t0) * 1000.0
            msg = redact_text(str(exc))[:80]
            self.vlm_done_q.put(
                ("err", {
                    "error": msg,
                    "error_type": type(exc).__name__,
                    "latency_ms": round(latency, 1),
                    "capture_wall_ms": job["capture_wall_ms"],
                })
            )
        finally:
            with self.lock:
                self.vlm_in_flight = False
            job["frame"] = None
            job["face_crops"] = {}

    def _maybe_schedule_vlm(self, now_wall_ms: int) -> None:
        if not self.vlm_enabled or self.paused or self.vlm_in_flight:
            return
        mono_now = time.monotonic()
        if mono_now < self.vlm_circuit_until_mono:
            self.vlm_status = "熔断冷却中"
            return
        interval = self._current_vlm_interval_s()
        if (mono_now - self.last_vlm_done_mono) < interval:
            return
        ds = self.dwell_snap or {}
        if not ds.get("allow_vlm", False):
            if (mono_now - self._last_gate_count_mono) >= max(2.0, interval * 0.5):
                self.gated_vlm_skips += 1
                self._last_gate_count_mono = mono_now
            if ds.get("state") == "accumulating":
                self.vlm_status = f"驻留确认{ds.get('present_acc_s', 0):.0f}/{ds.get('target_dwell_s', 0):.0f}s"
            elif ds.get("state") == "active":
                self.vlm_status = "宽限暂离（本地监测）"
            else:
                self.vlm_status = "无人待机（本地监测）"
            return
        with self.lock:
            if self.latest_frame is None or self.vlm_in_flight:
                return
            people_snap = [dict(p) for p in self.people[:4]]
            # If local tracker found nobody, send wide-only frame with no face slots
            face_snap = dict(self.face_crops)
            frame_copy = self.latest_frame.copy()
            ids = [p["id"] for p in people_snap]
            extra = (
                "当前画面编号观众列表: " + (", ".join(ids) if ids else "未检出编号观众，请仅返回空 viewers 数组") + "。"
                + (f"当前电视频道: {self.content_segmenter.channel_name}。" if (self.lcd_enabled and self.content_segmenter.channel_name) else f"本地声场状态: {self.sound_label}（电视声音未接指纹云）。")
            )
            self.vlm_in_flight = True
            self.vlm_calls += 1
            self.last_vlm_done_mono = mono_now
            self.vlm_status = "调用中"

        job = {
            "frame": frame_copy,
            "people": people_snap,
            "face_crops": face_snap,
            "capture_wall_ms": int(now_wall_ms),
            "prompt_text": load_prompt_text("audience_verify_zh", "只输出 JSON 格式观众状态 viewers 数组"),
            "extra_context": extra,
        }
        th = threading.Thread(target=self._vlm_worker, args=(job,), daemon=True)
        th.start()

    def _drain_vlm_done(self) -> None:
        while True:
            try:
                kind, payload = self.vlm_done_q.get_nowait()
            except queue.Empty:
                break
            if kind == "ok":
                self.vlm_ok += 1
                self.vlm_fail_streak = 0
                self.vlm_latency_ms = payload["latency_ms"]
                self.vlm_status = f"正常 {payload['latency_ms']}ms"
                self.last_vlm_raw = str(payload.get("raw") or "")[:450]
                self._log_event(f"MiniCPM-V 返回 {payload['count']} 人（{payload['latency_ms']:.0f}ms）")
                affected = self.fusion.ingest_vlm(payload["records"])
                for rec in payload["records"]:
                    self._record_event({
                        "type": "vlm", "target_ms": rec.target_mono_ms, "viewer_key": rec.viewer_key,
                        "gaze_target": rec.gaze_target, "posture": rec.posture, "activity": rec.activity,
                        "expression": rec.expression, "confidence": rec.confidence, "present": rec.present,
                    })
                with self.lock:
                    self.note = f"MiniCPM-V 已更新 {payload['count']} 人状态（{payload['latency_ms']:.0f}ms）"
                # Persist backfilled rows for affected bins
                rows_all = self.fusion.collect_rows()
                aff_rows = [r for r in rows_all if (affected and int(r["ts_sec"]) in affected) or not affected]
                self._persist_rows(aff_rows)
            else:
                self.vlm_fail_streak += 1
                self.vlm_status = payload["error"][:24] or "调用异常"
                if "raw=" in payload["error"]:
                    self.last_vlm_raw = payload["error"].split("raw=", 1)[1][:400]
                self.note = "MiniCPM-V 调用未成功，稍后自动重试（本地监测继续）"
                self._log_event(f"VLM 失败: {payload['error'][:60]}")
                max_fail = int(self.vlm_cfg.get("circuit_failures", 3))
                if self.vlm_fail_streak >= max_fail:
                    cool_s = float(self.vlm_cfg.get("circuit_seconds", 60.0))
                    self.vlm_circuit_until_mono = time.monotonic() + cool_s
            try:
                self.storage.record_model_call(
                    {
                        "ts_ms": int(time.time() * 1000),
                        "target_capture_ms": payload.get("capture_wall_ms"),
                        "model_id": self.vlm_model,
                        "kind": "vlm_audience",
                        "trigger_reason": "interval",
                        "latency_ms": payload.get("latency_ms"),
                        "ok": (kind == "ok"),
                        "error_type": None if kind == "ok" else payload.get("error_type"),
                        "tokens_in": (payload.get("meta") or {}).get("tokens_in") if kind == "ok" else None,
                        "tokens_out": (payload.get("meta") or {}).get("completion_tokens") if kind == "ok" else None,
                    }
                )
            except Exception:
                pass

    # ---------------- Agent MiniCPM5 worker ----------------

    def _run_agent_sync(self, question: str) -> dict:
        from .agent_tools import local_fallback_answer, run_http_tool_agent
        from .config import redact_text

        self.agent_runs += 1
        try:
            if not self.map_key or self.disable_cloud:
                preset_action_map = {
                    self.preset_questions[1]: [("control_sampling", {"profile": "ad_focus"}), ("highlight_timeline", {"ad_index": 0})],
                    self.preset_questions[2]: [("control_sampling", {"profile": "normal"})],
                    self.preset_questions[3]: [("export_report", {"scope": "viewer_seconds"})],
                }
                from .agent_tools import execute_tool
                ran_tools = []
                for tname, targs in preset_action_map.get(question, []):
                    execute_tool(tname, targs, self.tool_ctx, caller="measurement_agent")
                    ran_tools.append(tname)
                if ran_tools:
                    res = local_fallback_answer(self.tool_ctx, question)
                    res["tool_names"] = ran_tools + res.get("tool_names", [])
                    res["text"] = f"已执行本地工具 {', '.join(ran_tools)}；" + res["text"]
                else:
                    res = local_fallback_answer(self.tool_ctx, question)
            else:
                res = run_http_tool_agent(
                    question,
                    ctx=self.tool_ctx,
                    base_url=str(self.vlm_cfg["base_url"]),
                    model=str(self.settings["agent"]["model_fast"]),
                    api_key=self.map_key,
                    max_rounds=int(self.settings["agent"].get("max_tool_rounds", 4)),
                    timeout_s=25.0,
                    transport=self.transport,
                )
        except Exception as exc:
            res = {"text": f"报告助手调用失败：{redact_text(str(exc))[:60]}", "tool_names": [], "error": type(exc).__name__}
        self.tool_calls_executed += len(res.get("tool_names") or [])
        self._log_event(f"报告助手完成（工具 {res.get('tool_names') or []}）")
        self.last_agent_answer = str(res.get("text") or "")
        names = res.get("tool_names") or []
        if names:
            self.note = f"已调用工具 {', '.join(names[:3])}：" + self.last_agent_answer
        else:
            self.note = self.last_agent_answer
        return res

    def _start_agent_async(self, question: str) -> None:
        with self.lock:
            if self.agent_busy:
                self.note = "报告助手正在回答上一题，请稍候"
                return
            self.agent_busy = True
            self.note = "MiniCPM5 / 本地报告助手正在处理…"

        def work():
            try:
                self._run_agent_sync(question)
            finally:
                with self.lock:
                    self.agent_busy = False

        threading.Thread(target=work, daemon=True).start()

    # ---------------- Storage & snapshot helpers ----------------

    def _persist_rows(self, rows: list[Mapping[str, Any]]) -> None:
        if not rows:
            return
        self.storage.upsert_viewer_seconds(rows, session_id=self.session_id)
        self.rows_written += len(rows)
        for r in rows:
            self.recent_rows_cache[(int(r["ts_sec"]), str(r["viewer_key"]))] = dict(r)
        # Prune cache > 15 minutes
        min_ts = int(time.time()) - 900
        for k in [k for k in self.recent_rows_cache if k[0] < min_ts]:
            del self.recent_rows_cache[k]

    def _persist_extra_rows(self, ts_values, extra_snap: dict, activity_label: str) -> None:
        if self.storage is None:
            return
        rows = []
        for ts in ts_values:
            for vk, e in extra_snap.items():
                if not isinstance(e, dict):
                    continue
                rows.append({
                    "ts_sec": int(ts),
                    "viewer_key": str(vk),
                    "member_label": e.get("member_label"),
                    "distance_m": e.get("distance_m"),
                    "sound_activity": activity_label,
                })
        if rows:
            try:
                self.storage.upsert_viewer_extra(rows, session_id=self.session_id)
            except Exception:
                pass

    def _live_viewers_locked(self) -> list[dict]:
        out_map: dict[str, dict] = {}
        for vid, r in self.last_closed_rows.items():
            out_map[vid] = dict(r)
        # Overlay live geometry presence ONLY for viewers confirmed present in the latest geometry sample.
        # Never force present=True from stale tracker boxes (avoids "model idle / KPI 1 person / ghost skeleton" mismatch).
        present_vids = {str(getattr(g, "viewer_key", "")) for g in self.geom_samples if bool(getattr(g, "present", False))}
        for vid in present_vids:
            if vid in out_map:
                out_map[vid]["present"] = True
            else:
                out_map[vid] = {
                    "viewer_key": vid,
                    "present": True,
                    "facing_tv": False,
                    "posture": "unclear",
                    "gaze_target": "unclear",
                    "expression": "unclear",
                    "confidence": 0.0,
                }
        for vid, row in out_map.items():
            ex = self.viewer_extra_by_vid.get(vid) or {}
            if ex.get("member_label"):
                row["member_label"] = ex["member_label"]
            if ex.get("distance_m") is not None:
                row["distance_m"] = ex["distance_m"]
        return [out_map[k] for k in sorted(out_map.keys())]

    def _dashboard_payload(self) -> dict:
        imu_snap = self.imu_monitor.snapshot()
        power_snap = self.power_monitor.snapshot()
        with self.lock:
            live = self._tool_live_status()
            live["viewers"] = self._live_viewers_locked()
            seg_snap = self.content_segmenter.status_snapshot()
            seg_active = seg_snap.get("active_segment") or {}
            active = {
                "title": (f"{seg_snap['channel_name']}（直播频道）" if (self.lcd_enabled and seg_snap.get("channel_name")) else f"本地声场监测（{self.sound_label}，{'已开识台' if self.lcd_enabled else '未接音频指纹云'}）"),
                "content_type": (seg_active.get("content_type") if (self.lcd_enabled and seg_active.get("content_type")) else ("local_sound_active" if self.sound_label != "静音" else "silent")),
                "channel_id": seg_snap.get("channel_id") if self.lcd_enabled else None,
            }
            summary = self._summarize_rows(self._recent_seconds_rows(10), "最近10秒")
            recent_reports = [
                {
                    "window": summary["label"],
                    "avg_present_people": summary["avg_present_people"],
                    "avg_facing_tv_people": summary["avg_facing_tv_people"],
                    "note": summary["note"],
                }
            ]
            if self.last_agent_answer:
                recent_reports.insert(0, {"agent_answer": self.last_agent_answer[:240]})
            return {
                "running": (not self.stop_event.is_set()) and (not self.paused),
                "live": {
                    "channel_name": (seg_snap.get("channel_name") or "识台中（暂未锁定频道）") if self.lcd_enabled else (live.get("channel_name") or "未接频道云（本地声场监测）"),
                    "active_segment": active,
                    "viewers": live["viewers"],
                    "sound_label": self.sound_label,
                    "sampling_profile": self.profile,
                    "highlight": self.highlight_index,
                },
                "recent_ads": recent_reports,
                "agent": {
                    "busy": self.agent_busy,
                    "last_answer": self.last_agent_answer,
                },
                "imu_state": imu_snap,
                "power_state": power_snap,
            }

    def _control_web(self, body: dict) -> dict:
        action = str((body or {}).get("action") or "")[:32]
        allowed = {
            "toggle_pause", "pause", "resume", "ask", "export", "quit", "set_profile", "highlight",
            "set_dwell", "enroll_face", "list_faces", "remove_face", "clear_faces", "calibrate_distance",
            "set_supervisor", "run_ablation", "set_ai_isp", "set_imu",
        }
        if action not in allowed:
            return {"ok": False, "error": f"不支持的操作: {action}"}
        if action == "set_imu":
            cur_on = bool(self.imu_monitor.snapshot().get("enabled"))
            en = bool(body.get("enabled")) if body.get("enabled") is not None else cur_on
            reset_base = bool(body.get("reset_baseline", en))
            self.imu_monitor.set_enabled(en)
            if en and reset_base:
                self.imu_monitor.recalibrate_baseline()
            self._log_event(f"IMU 机位倾斜监测与倾角补偿已{'开启' if en else '关闭'}（后台开关，默认关闭）")
            return {"ok": True, "enabled": en, "imu_state": self.imu_monitor.snapshot()}
        if action == "set_profile":
            from .agent_tools import execute_tool
            prof = str(body.get("profile") or "")
            try:
                res = execute_tool("control_sampling", {"profile": prof}, self.tool_ctx, caller="measurement_agent")
                return {"ok": True, **res}
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:80]}
        if action == "highlight":
            from .agent_tools import execute_tool
            try:
                idx = int(body.get("ad_index") or 0)
            except Exception:
                idx = 0
            res = execute_tool("highlight_timeline", {"ad_index": max(0, min(200, idx))}, self.tool_ctx, caller="measurement_agent")
            return {"ok": True, **res}
        if action == "set_dwell":
            try:
                v = float(body.get("dwell_s"))
            except Exception:
                return {"ok": False, "error": "dwell_s 需为数字（秒）"}
            nv = self.dwell_gate.set_normal_dwell(v)
            self.dwell_snap = self.dwell_gate.snapshot(profile=self.profile)
            self._log_event(f"设置 VLM 驻留门槛为 {nv:.0f}s")
            return {"ok": True, "dwell_s": nv, "dwell": self.dwell_snap}
        if action == "enroll_face":
            lbl = str(body.get("label") or "").strip()
            res = self.enricher.request_enroll(lbl, replace=bool(body.get("replace", True)))
            if res.get("ok"):
                self._log_event(f"请求本地录入人脸：{lbl}（仅本地保存）")
            return {**res, "enrichment": self.enricher.status_dict()}
        if action == "list_faces":
            return {"ok": True, **self.enricher.status_dict()}
        if action == "remove_face":
            r = self.enricher.remove_label(str(body.get("label") or ""))
            return {**r, "enrichment": self.enricher.status_dict()}
        if action == "clear_faces":
            r = self.enricher.clear_all()
            self._log_event("清空板端本地人脸库（仅本地）")
            return {**r, "enrichment": self.enricher.status_dict()}
        if action == "calibrate_distance":
            if body.get("pairs") is not None:
                r = self.enricher.fit_calib_pairs(body.get("pairs"))
            elif body.get("true_distance_m") is not None:
                try:
                    if getattr(self.enricher, "last_center_raw_m", None) is None and hasattr(self.enricher, "measure_center_raw_m"):
                        with self.lock:
                            fref_c = self.latest_frame
                        self.enricher.measure_center_raw_m(fref_c)
                    r = self.enricher.calibrate_to_true(float(body.get("true_distance_m")))
                except Exception:
                    r = {"ok": False, "error": "true_distance_m 需为数字"}
            else:
                r = {"ok": False, "error": "请提供 true_distance_m 或 pairs"}
            return {**r, "enrichment": self.enricher.status_dict()}
        if action == "set_ai_isp":
            from .agent_tools import execute_tool

            mode_raw = body.get("mode", body.get("ai_isp"))
            try:
                r = execute_tool("tune_sampling", {"ai_isp": mode_raw}, self.tool_ctx, caller="measurement_agent")
                return {"ok": bool(r.get("ok", True)), **r}
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:80]}
        if action == "set_supervisor":
            en = body.get("enabled")
            iv = body.get("interval_s")
            try:
                iv_f = float(iv) if iv is not None else None
            except Exception:
                return {"ok": False, "error": "interval_s 需为数字"}
            snap = self.agent_supervisor.set_enabled(bool(self.agent_supervisor.enabled if en is None else en), iv_f)
            self._log_event(f"MiniCPM5主动调参已{'开启' if snap['enabled'] else '关闭'}（每 {snap['interval_s']}s 决策）")
            return {"ok": True, "action": action, "supervisor": snap}
        if action == "run_ablation":
            m_raw = body.get("minutes", 0)
            try:
                m_f = float(m_raw or 0.0)
            except Exception:
                m_f = 0.0
            if m_f < 0:
                m_f = 0.0
            if m_f > 0:
                m_f = max(1.0, min(60.0, m_f))
            return self._run_ablation_async(m_f if m_f > 0 else None)
        if action == "ask":
            q = str(body.get("question") or "").strip()[:200]
            if q:
                self._start_agent_async(q)
                self._log_event(f"网页提问: {q[:40]}")
            else:
                self._handle_ui_action("ask")
            return {"ok": True, "action": "ask"}
        self._handle_ui_action(action)
        return {"ok": True, "action": action}

    def _raw_frame_jpeg(self):
        with self.lock:
            if self.latest_frame is None:
                return None
            now_mono = time.monotonic()
            if self._rawframe_cache_jpg is not None and (now_mono - self._rawframe_cache_mono) < 0.4:
                return self._rawframe_cache_jpg
            frame = self.latest_frame.copy()
        try:
            scaled = frame.resize(640, 360)
            if scaled is None:
                return None
            jpg = bytes(scaled.to_jpeg(70).to_bytes())
            with self.lock:
                self._rawframe_cache_jpg = jpg
                self._rawframe_cache_mono = time.monotonic()
            return jpg
        except Exception:
            return None

    def _preview_jpeg(self):
        with self.lock:
            if self.latest_frame is None:
                return None
            now_mono = time.monotonic()
            if self._preview_cache_jpg is not None and (now_mono - self._preview_cache_mono) < 0.6:
                return self._preview_cache_jpg
            frame = self.latest_frame.copy()
            people = [dict(p) for p in self.people]
            fcrops = dict(self.face_crops)
        try:
            from .contact_sheet import compose_contact_sheet_jpeg

            jpg = compose_contact_sheet_jpeg(frame, people, fcrops, quality=78)
            with self.lock:
                self._preview_cache_jpg = jpg
                self._preview_cache_mono = time.monotonic()
            return jpg
        except Exception:
            return None

    def _read_sys_stats(self) -> dict:
        mem_mb = None
        load_1m = None
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for ln in f:
                    if ln.startswith("MemAvailable:"):
                        mem_mb = round(int(ln.split()[1]) / 1024.0, 1)
                        break
        except Exception:
            pass
        try:
            with open("/proc/loadavg", "r", encoding="utf-8") as f:
                load_1m = float(f.read().split()[0])
        except Exception:
            pass
        return {"mem_available_mb": mem_mb, "load_1m": load_1m}

    def _replay_payload(self, query: dict) -> dict:
        if self.storage is None:
            return {"ok": False, "error": "storage not ready"}
        mode = str((query or {}).get("mode") or "sessions")
        if mode == "sessions":
            return {"ok": True, "sessions": self.storage.replay_sessions(limit=20)}
        if mode == "data":
            sid = str(query.get("session_id") or "").strip()
            if not sid or len(sid) > 80:
                return {"ok": False, "error": "invalid session_id"}
            try:
                lim = int(float(query.get("limit") or 1800))
            except Exception:
                lim = 1800
            lim = max(1, min(3600, lim))
            return self.storage.replay_session_rows(sid, limit=lim)
        return {"ok": False, "error": "unsupported mode"}

    def _state_payload(self) -> dict:
        import math

        imu_snap = self.imu_monitor.snapshot()
        power_snap = self.power_monitor.snapshot()
        with self.lock:
            viewers = self._live_viewers_locked()
            sysst = self._read_sys_stats()
            rms = float(self.audio_rms)
            dbfs = round(20.0 * math.log10(rms / 32768.0), 1) if rms > 1e-6 else -120.0
            mono_now = time.monotonic()
            circuit_left = max(0.0, round(self.vlm_circuit_until_mono - mono_now, 1)) if self.vlm_circuit_until_mono > mono_now else 0.0
            summary = self._summarize_rows(self._recent_seconds_rows(30), "最近30秒")
            return {
                "ts_ms": int(time.time() * 1000),
                "running": not self.stop_event.is_set(),
                "paused": self.paused,
                "uptime_s": round((time.time() * 1000 - self.started_wall_ms) / 1000.0, 1),
                "sample_interval_s": round(self._current_sample_interval_s(), 2),
                "session_id": self.session_id,
                "sound_label": self.sound_label,
                "sound_active": self.sound_active,
                "sound_activity": dict(self.sound_activity or {}),
                "dwell": {**(self.dwell_snap or {}), "gated_vlm_skips": self.gated_vlm_skips},
                "enrichment": self.enricher.status_dict(),
                "audio_rms": round(rms, 1),
                "audio_dbfs": dbfs,
                "audio_samples": self.audio_frames_total,
                "audio_errors": self.audio_errors,
                "profile": self.profile,
                "highlight_index": self.highlight_index,
                "effective_params": {
                    "profile": self.profile,
                    "sample_interval_s": round(self._current_sample_interval_s(), 2),
                    "vlm_interval_s": round(self._current_vlm_interval_s(), 2),
                    "dwell_s": round(float(self.dwell_gate.target_dwell_s(self.profile)), 2),
                    "ai_isp": self.ai_isp_mode,
                },
                "ai_isp_state": self.ai_isp_state_dict(),
                "imu_state": imu_snap,
                "power_state": power_snap,
                "supervisor": {**self.agent_supervisor.snapshot(), "manual_override_left_s": max(0, int(round(self._manual_override_until_mono - time.monotonic())))},
                "ablation": {"running": self._ablation_running, "result": self._ablation_result},
                "viewers": [
                    {
                        "viewer_key": v.get("viewer_key"),
                        "present": bool(v.get("present")),
                        "facing_tv": bool(v.get("facing_tv")),
                        "posture": v.get("posture"),
                        "gaze_target": v.get("gaze_target"),
                        "expression": v.get("expression"),
                        "confidence": v.get("confidence"),
                        "evidence_source": v.get("evidence_source"),
                        "keypoints_rel": self.keypoints_rel.get(v.get("viewer_key")),
                        "frame_keypoints": self.frame_keypoints_by_vid.get(v.get("viewer_key")),
                        "box_norm": self.box_norm_by_vid.get(v.get("viewer_key")),
                        "activity": v.get("activity"),
                        "member_label": v.get("member_label"),
                        "distance_m": v.get("distance_m"),
                    }
                    for v in viewers
                ],
                "window_summary": summary,
                "vlm": {
                    "enabled": self.vlm_enabled,
                    "model": self.vlm_model if self.vlm_enabled else None,
                    "status": self.vlm_status,
                    "interval_s": round(self._current_vlm_interval_s(), 2),
                    "sample_interval_s": round(self._current_sample_interval_s(), 2),
                    "calls": self.vlm_calls,
                    "ok": self.vlm_ok,
                    "fail_streak": self.vlm_fail_streak,
                    "latency_ms": self.vlm_latency_ms,
                    "circuit_open_s_left": circuit_left,
                    "last_raw": self.last_vlm_raw,
                },
                "agent": {
                    "busy": self.agent_busy,
                    "last_answer": self.last_agent_answer,
                    "tool_calls_executed": self.tool_calls_executed,
                    "runs": self.agent_runs,
                },
                "note": self.note[:200],
                "activity_log": list(self.activity_log)[-30:],
                "system": {
                    "camera_wh": [int(self.vision.width), int(self.vision.height)] if hasattr(self.vision, "width") else None,
                    "screen_wh": [int(self.screen.w), int(self.screen.h)] if self.screen is not None else None,
                    "npu_ready": bool(getattr(self.vision, "npu_ready", False)),
                    "track_ticks": self.track_ticks,
                    "tracking_enabled": bool(self.tracking_enabled and hasattr(self.vision, "track_step")),
                    "npu_errors": list(getattr(self.vision, "npu_errors", [])),
                    "frames_read": self.frames_read,
                    "scene_detects": self.scene_detects,
                    "rows_written": self.rows_written,
                    "seconds_closed": self.seconds_closed,
                    "export_count": self.export_count,
                    "web_port": self.web_server.actual_port if self.web_server is not None else None,
                    **sysst,
                },
                "content_note": ("电视频道识别（" + (self.content_segmenter.channel_name or "确认中") + "）") if self.lcd_enabled else "本地声场监测",
                "channel": self._channel_status_locked(),
            }

    def _write_live_state_snapshot(self) -> None:
        try:
            p = self.live_state_path
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self._dashboard_payload(), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass

    # ---------------- Screen model ----------------

    def _screen_model(self) -> dict:
        with self.lock:
            viewers = self._live_viewers_locked()
            present_n = sum(1 for v in viewers if v.get("present"))
            facing_n = sum(1 for v in viewers if v.get("present") and v.get("facing_tv"))
            vlm_line = f"VLM: {self.vlm_status}" if self.vlm_enabled else "VLM: 本地模式（未配个人 Key）"
            return {
                "title": "收视洞察",
                "paused": self.paused,
                "sound_label": self.sound_label,
                "profile": self.profile,
                "content_label": (f"频道: {self.content_segmenter.channel_name}" if (self.lcd_enabled and self.content_segmenter.channel_name) else ("识台中…" if self.lcd_enabled else "本地声场（未接指纹云）")),
                "present_n": present_n,
                "facing_n": facing_n,
                "vlm_line": vlm_line[:28],
                "viewers": viewers,
                "highlight": self.highlight_index,
                "note": self.note[:180],
            }

    def _handle_ui_action(self, action: str) -> None:
        if action in ("exit", "quit"):
            self.stop_event.set()
            self.exit_reason = "touch_quit"
            return
        if action in ("pause", "toggle_pause"):
            self.paused = not self.paused
            self.note = "测量已暂停（按继续恢复）" if self.paused else "已继续测量"
            self._log_event(self.note)
            return
        if action == "resume":
            self.paused = False
            self.note = "已继续测量"
            self._log_event(self.note)
            return
        if action == "ask":
            q = self.preset_questions[self.preset_idx % len(self.preset_questions)]
            self.preset_idx += 1
            self._start_agent_async(q)
            return
        if action == "export":
            try:
                r = self._do_export("viewer_seconds")
                self.note = f"导出完成：{len(r['files'])} 个文件已保存到数据目录"
            except Exception as exc:
                self.note = f"导出失败：{type(exc).__name__}"

    # ---------------- Main lifecycle ----------------

    def run(self) -> dict:
        from .storage import Storage

        with BusyGuard(self.busy_path):
            self.storage = Storage(self.db_path)
            audio_opened = False
            vision_opened = False
            screen_opened = False
            started_mono = time.monotonic()
            try:
                self.storage.insert_session(self.session_id, self.started_wall_ms, consent_ack=True, app_version="0.1.0", note="local_sound_no_acr_v3")

                self._prepare_ai_isp_for_startup()
                self.vision.open()
                vision_opened = True
                if hasattr(self.vision, "open_local_npu"):
                    try:
                        self.vision.open_local_npu(load_emotion=True)
                    except Exception:
                        pass
                npu_ok = bool(getattr(self.vision, "npu_ready", False))
                if hasattr(self.vision, "is_aiisp_running"):
                    try:
                        self.ai_isp_active = bool(self.vision.is_aiisp_running())
                    except Exception:
                        self.ai_isp_active = bool(self._ai_isp_startup_target)
                else:
                    self.ai_isp_active = bool(self._ai_isp_startup_target)
                self._ai_isp_last_switch_mono = time.monotonic()

                if self.imu_enabled_cfg:
                    self.imu_monitor.set_enabled(True)
                self.power_monitor.start()

                self.audio.open()
                audio_opened = True
                self.audio_thread = threading.Thread(target=self._audio_loop, daemon=True)
                self.audio_thread.start()

                threading.Thread(target=self._supervisor_loop, name="minicpm-supervisor", daemon=True).start()
                if self.lcd_enabled and self.acr_lcd_client is not None:
                    self._acr_thread = threading.Thread(target=self._acr_loop, name="acr-lcd-worker", daemon=True)
                    self._acr_thread.start()

                if self.screen is not None:
                    self.screen.open()
                    screen_opened = True
                try:
                    # Re-assert after lazy `maix` hardware modules loaded (they may hook SIGINT themselves)
                    install_sigterm_handler()
                except ValueError:
                    pass

                if self.use_web:
                    self.web_server = EmbeddedWebServer(self.http_host, self.req_web_port, self._dashboard_payload, agent_fn=self._run_agent_sync, state_fn=self._state_payload, control_fn=self._control_web, preview_fn=self._preview_jpeg, raw_frame_fn=self._raw_frame_jpeg, auth_token=self.web_auth_token, replay_fn=self._replay_payload)
                    self.web_server.start()

                try:
                    from .cloud_sync import CloudSyncAgent, load_cloud_config

                    cloud_cfg = load_cloud_config(self.settings)
                    if cloud_cfg["enabled"]:
                        self.cloud_agent = CloudSyncAgent(
                            self.db_path,
                            cloud_cfg["base_url"],
                            cloud_cfg["device_id"],
                            cloud_cfg["device_secret"],
                            heartbeat_interval_s=cloud_cfg["heartbeat_interval_s"],
                            sync_interval_s=cloud_cfg["sync_interval_s"],
                            batch_max_rows=cloud_cfg["batch_max_rows"],
                            lag_seconds=cloud_cfg["lag_seconds"],
                            timeout_s=cloud_cfg["timeout_s"],
                            app_version=cloud_cfg["app_version"],
                            max_backoff_s=cloud_cfg["max_backoff_s"],
                            jitter_ratio=cloud_cfg["jitter_ratio"],
                            max_batches_per_cycle=cloud_cfg["max_batches_per_cycle"],
                            sync_time_budget_s=cloud_cfg["sync_time_budget_s"],
                        )
                        self.cloud_thread = threading.Thread(target=self.cloud_agent.run_forever, args=(self.stop_event,), name="cloud-sync", daemon=True)
                        self.cloud_thread.start()
                        self._log_event("云同步已启用: " + cloud_cfg["base_url"])
                except Exception as exc:
                    self._log_event(f"云同步启用失败: {type(exc).__name__}")

                if self.vlm_enabled:
                    from .vlm_client import VlmClient

                    self.vlm_client = VlmClient(
                        base_url=str(self.vlm_cfg["base_url"]),
                        model=self.vlm_model,
                        api_key=self.map_key,
                        timeout_s=float(self.vlm_cfg.get("timeout_s", 8.0)),
                        max_tokens=int(self.vlm_cfg.get("max_tokens", 380)),
                        transport=self.transport,
                    )
                    self.vlm_status = "就绪"
                    self.note = f"测量中（MiniCPM-V {self.vlm_model} 已就绪）"
                    self._log_event(f"应用启动，MiniCPM-V {self.vlm_model} 就绪，Web 端口 {self.web_server.actual_port if self.web_server else None}")
                else:
                    self.note = "测量中（本地模式：未配个人 Key，NPU 取景与声场运行中）"
                    self._log_event("应用启动：本地 NPU + 声场模式（未配个人 MAP Key，未开启云端识台）")

                self.last_closed_ts = int(time.time()) - 1
                last_screen_sig = None
                last_screen_draw_mono = 0.0
                last_commit_mono = started_mono
                last_snap_mono = started_mono
                cs_tested = False
                self._main_loop_running = True
                from .fusion import GeometrySample as _GS

                while not self.stop_event.is_set():
                    if _EXTERNAL_STOP:
                        self.stop_event.set()
                        self.exit_reason = "signal_stop"
                        break
                    if self.app_need_exit():
                        self.stop_event.set()
                        self.exit_reason = "app_need_exit"
                        break
                    now_mono = time.monotonic()
                    if self.run_seconds is not None and (now_mono - started_mono) >= float(self.run_seconds):
                        self.stop_event.set()
                        self.exit_reason = "run_seconds_done"
                        break

                    now_wall_ms = int(time.time() * 1000)
                    # Auto test/scheduled actions (timed verification hook)
                    elapsed_s = now_mono - started_mono
                    while self._auto_done_idx < len(self.auto_actions) and elapsed_s >= float(self.auto_actions[self._auto_done_idx].get("at_s", 0)):
                        act = str(self.auto_actions[self._auto_done_idx].get("action") or "")
                        self._auto_done_idx += 1
                        if act:
                            self._handle_ui_action(act)

                    # AI ISP light-adaptive auto mode & queued switching (owned by main loop thread)
                    try:
                        self._service_ai_isp_requests()
                        self._service_ai_isp_auto(now_mono)
                    except Exception as exc:
                        self.ai_isp_last_error = f"service:{type(exc).__name__}"

                    # 1) Camera read
                    try:
                        frame = self.vision.read_frame_copy()
                        if frame is not None:
                            self.frames_read += 1
                            with self.lock:
                                self.latest_frame = frame
                            if not cs_tested and elapsed_s >= 1.0:
                                cs_tested = True
                                try:
                                    from .contact_sheet import compose_contact_sheet_jpeg

                                    jpg_probe = compose_contact_sheet_jpeg(frame, self.people, self.face_crops)
                                    self.contact_sheet_jpeg_test_bytes = len(jpg_probe)
                                    self.contact_sheet_jpeg_ok = jpg_probe[:2] == b"\xff\xd8" and jpg_probe[-2:] == b"\xff\xd9"
                                except Exception as e:
                                    self.contact_sheet_jpeg_ok = False
                                    self.npu_errors_extra = type(e).__name__
                    except Exception as exc:
                        self.note = f"相机读取异常：{type(exc).__name__}"

                    # 2) Local NPU: decoupled fast tracking (fixed tick) + slow heavy enrichment (cadence)
                    iv_sample = self._current_sample_interval_s()
                    idle_iv = min(iv_sample, float(self.sampling_cfg.get("idle_geom_interval_s", 1.0)))
                    geom_interval = 0.0 if self.scene_detects == 0 else (idle_iv if (self.dwell_snap.get("state") != "active" or not self.dwell_snap.get("allow_vlm", False)) else iv_sample)
                    use_track_pipeline = bool(self.tracking_enabled and self._track_buffer is not None and hasattr(self.vision, "track_step"))
                    with self.lock:
                        fref = self.latest_frame

                    if use_track_pipeline:
                        # 2a) Lightweight tracking tick at fixed tick_interval_s (independent of MiniCPM5 sampling cadence)
                        if not self.paused and fref is not None and (now_mono - self._last_track_mono) >= self.track_interval_s:
                            self._last_track_mono = now_mono
                            try:
                                t_people, gaze_hint = self.vision.track_step(fref, int(now_mono * 1000))
                                t_samples = [
                                    _GS(
                                        viewer_key=str(p["id"]),
                                        present=True,
                                        posture="unclear",
                                        head_toward_tv=gaze_hint.get(str(p["id"])),
                                        emotion_label=None,
                                        emotion_conf=0.0,
                                    )
                                    for p in t_people
                                ]
                                active_vids = {str(p["id"]) for p in t_people}
                                ts_sec_t = int(now_wall_ms // 1000)
                                any_person_t = bool(active_vids)
                                with self.lock:
                                    self.people = t_people
                                    self.face_crops = {k: v for k, v in self.face_crops.items() if k in active_vids}
                                    self.keypoints_rel = {k: v for k, v in self.keypoints_rel.items() if k in active_vids}
                                    self.frame_keypoints_by_vid = {k: v for k, v in self.frame_keypoints_by_vid.items() if k in active_vids}
                                    self.box_norm_by_vid = {k: v for k, v in self.box_norm_by_vid.items() if k in active_vids}
                                    self.viewer_extra_by_vid = {k: v for k, v in self.viewer_extra_by_vid.items() if k in active_vids}
                                    self.geom_samples = t_samples
                                    self._track_buffer.record(ts_sec_t, t_samples, extra=self.viewer_extra_by_vid)
                                    self.dwell_snap = self.dwell_gate.update(time.monotonic(), any_person_t, profile=self.profile, paused=self.paused)
                                self.track_ticks += 1
                            except Exception as exc:
                                self.note = f"本地跟踪异常：{type(exc).__name__}"

                        # 2b) Heavy enrichment at original cadence (depth, face_rec, landmarks/emotion), attached to tracked IDs
                        if not self.paused and fref is not None and (now_mono - self.last_scene_ms) >= geom_interval:
                            self.last_scene_ms = now_mono
                            with self.lock:
                                cur_people = list(self.people)
                            try:
                                try:
                                    people, fcrops, samples = self.vision.detect_scene(fref, now_wall_ms, people_override=cur_people)
                                except TypeError:
                                    people, fcrops, samples = self.vision.detect_scene(fref, now_wall_ms)
                                extra_out = {}
                                if hasattr(self.enricher, "process_frame"):
                                    try:
                                        extra_out = self.enricher.process_frame(fref, people, time.monotonic()) or {}
                                    except Exception:
                                        extra_out = {}
                                pids = {str(p["id"]) for p in people}
                                extra_clean = {k: v for k, v in (extra_out or {}).items() if k in pids} if extra_out else {}
                                with self.lock:
                                    self.people = people
                                    self.face_crops = fcrops
                                    self.keypoints_rel = dict(getattr(self.vision, "keypoints_rel", {}) or {})
                                    self.frame_keypoints_by_vid = dict(getattr(self.vision, "frame_keypoints_by_vid", {}) or {})
                                    self.box_norm_by_vid = dict(getattr(self.vision, "box_norm_by_vid", {}) or {})
                                    if samples:
                                        self.geom_samples = samples
                                    self.viewer_extra_by_vid = extra_clean
                                    self._track_buffer.record(int(now_wall_ms // 1000), samples, extra=extra_clean)
                                self.scene_detects += 1
                            except Exception as exc:
                                self.note = f"本地视觉前端异常：{type(exc).__name__}"
                    else:
                        # Legacy path (tracking disabled or adapter without track_step)
                        if not self.paused and (now_mono - self.last_scene_ms) >= geom_interval:
                            self.last_scene_ms = now_mono
                            with self.lock:
                                fref = self.latest_frame
                            if fref is not None and hasattr(self.vision, "detect_scene"):
                                try:
                                    people, fcrops, samples = self.vision.detect_scene(fref, now_wall_ms)
                                    any_person_present = any(bool(getattr(g, "present", True)) for g in samples) or bool(people)
                                    extra_out = {}
                                    if hasattr(self.enricher, "process_frame"):
                                        try:
                                            extra_out = self.enricher.process_frame(fref, people, time.monotonic()) or {}
                                        except Exception:
                                            extra_out = {}
                                    with self.lock:
                                        self.people = people
                                        self.face_crops = fcrops
                                        self.keypoints_rel = dict(getattr(self.vision, "keypoints_rel", {}) or {})
                                        self.frame_keypoints_by_vid = dict(getattr(self.vision, "frame_keypoints_by_vid", {}) or {})
                                        self.box_norm_by_vid = dict(getattr(self.vision, "box_norm_by_vid", {}) or {})
                                        self.geom_samples = samples
                                        self.viewer_extra_by_vid = extra_out
                                        self.dwell_snap = self.dwell_gate.update(time.monotonic(), any_person_present, profile=self.profile, paused=self.paused)
                                    self.scene_detects += 1
                                except Exception as exc:
                                    self.note = f"本地视觉前端异常：{type(exc).__name__}"

                    # 3) Geometry ingest + close elapsed seconds (unless paused)
                    ts_now = now_wall_ms // 1000
                    if self.paused:
                        self.last_closed_ts = ts_now - 1
                    else:
                        with self.lock:
                            geom_snap = list(self.geom_samples)
                            sound_snap = self.sound_label
                            sa_snap = dict(self.sound_activity or {})
                            extra_snap = dict(self.viewer_extra_by_vid)
                        if self.last_closed_ts is not None and ts_now > self.last_closed_ts:
                            start_close = self.last_closed_ts + 1
                            if ts_now - start_close > 20:
                                start_close = ts_now - 20  # cap catch-up burst
                            for s in range(start_close, ts_now):
                                if use_track_pipeline:
                                    # Per-second bucket voting (not zero-order hold from one stale snapshot)
                                    s_geom = self._track_buffer.samples_for_second(s)
                                    self.fusion.ingest_geometry(s, s_geom, replace=True)
                                else:
                                    s_geom = geom_snap
                                    self.fusion.ingest_geometry(s, s_geom)
                                content_s = self._content_for_second(
                                    sound_snap,
                                    sa_snap.get("sound_active"),
                                    sa_snap.get("content_type"),
                                    sa_snap.get("audio_state_code"),
                                )
                                self.fusion.close_second(s, content_s)
                                self.seconds_closed += 1
                                for g in s_geom:
                                    self._record_event({
                                        "type": "geom", "ts_sec": s,
                                        "viewer_key": g.viewer_key, "present": bool(g.present),
                                        "posture": g.posture, "head_toward_tv": g.head_toward_tv,
                                        "emotion_label": g.emotion_label, "emotion_conf": g.emotion_conf,
                                        "content": content_s,
                                    })
                                if use_track_pipeline:
                                    present_ids_s = {g.viewer_key for g in s_geom if g.present}
                                    raw_extra_s = self._track_buffer.extra_for_second(s)
                                    extra_s = {k: v for k, v in raw_extra_s.items() if k in present_ids_s}
                                    self._persist_extra_rows([s], extra_s, sa_snap.get("label", sound_snap))
                            if use_track_pipeline:
                                self.fusion.ingest_geometry(ts_now, self._track_buffer.samples_for_second(ts_now), replace=True)
                            else:
                                self.fusion.ingest_geometry(ts_now, geom_snap)
                            self.fusion.mark_sealed_up_to(ts_now - int(self.settings["fusion"]["backfill_window_s"]))
                            self.last_closed_ts = ts_now - 1
                            all_rows = self.fusion.collect_rows(up_to_ts_exclusive=ts_now)
                            # Update last closed snapshot map for display
                            latest_by_vid: dict[str, dict] = {}
                            for r in all_rows:
                                if int(r["ts_sec"]) >= ts_now - 5:
                                    latest_by_vid[str(r["viewer_key"])] = dict(r)
                            with self.lock:
                                if latest_by_vid:
                                    self.last_closed_rows = latest_by_vid
                            self._persist_rows([r for r in all_rows if int(r["ts_sec"]) >= ts_now - 6])
                            if not use_track_pipeline:
                                self._persist_extra_rows(range(start_close, ts_now), extra_snap, sa_snap.get("label", sound_snap))

                    # 4) VLM schedule & drain
                    self._drain_vlm_done()
                    self._maybe_schedule_vlm(now_wall_ms)

                    # 5) Periodic commit + snapshot (flush immediately on external power loss)
                    power_flush = bool(self._power_flush_requested)
                    if power_flush:
                        self._power_flush_requested = False
                    if power_flush or (now_mono - last_commit_mono) >= max(1.0, min(self.batch_commit_s, 5.0)):
                        last_commit_mono = now_mono
                        try:
                            self._persist_rows(self.fusion.collect_rows(up_to_ts_exclusive=ts_now + 1)[-200:])
                        except Exception:
                            pass
                        self._flush_acr_segments(now_mono)
                        self._flush_event_log()
                    if (now_mono - last_snap_mono) >= 1.0:
                        last_snap_mono = now_mono
                        self._write_live_state_snapshot()

                    # 6) Touch UI
                    if self.screen is not None and screen_opened:
                        action = self.screen.read_input()
                        if action:
                            self._handle_ui_action(action)
                        if not self.stop_event.is_set():
                            sm = self._screen_model()
                            sig = (
                                sm["paused"], sm["sound_label"], sm["profile"], sm["present_n"], sm["facing_n"],
                                sm["vlm_line"], sm["highlight"], sm["note"],
                                tuple((v.get("viewer_key"), v.get("gaze_target"), v.get("posture")) for v in sm["viewers"]),
                            )
                            if sig != last_screen_sig or (now_mono - last_screen_draw_mono) >= 0.5:
                                last_screen_sig = sig
                                last_screen_draw_mono = now_mono
                                self.screen.show(sm)

                    time.sleep(0.02)

                return self._finalize_and_get_summary()
            except SystemExit as se:
                self.stop_event.set()
                if se.code in (0, None):
                    # MaixPy's own signal handler exits via sys.exit(0); treat as clean signal stop and save summary
                    self.exit_reason = "signal_exit_0"
                    summary = self._finalize_and_get_summary()
                    return summary
                self.exit_reason = "error_or_signal"
                trace_txt = ""
                try:
                    import traceback
                    trace_txt = traceback.format_exc()[-1500:]
                    (Path("/run/tv_ratings")).mkdir(parents=True, exist_ok=True)
                    (Path("/run/tv_ratings") / "last_exit_debug.txt").write_text(f"SystemExit({se.code})\n{trace_txt}", encoding="utf-8")
                except Exception:
                    pass
                raise
            except BaseException as exc:
                import traceback
                self.stop_event.set()
                self.exit_reason = "error_or_signal"
                trace_txt = traceback.format_exc()[-2000:]
                try:
                    dbg_dir = Path("/run/tv_ratings")
                    dbg_dir.mkdir(parents=True, exist_ok=True)
                    (dbg_dir / "last_exit_debug.txt").write_text(
                        f"exception_type={type(exc).__name__} repr={repr(exc)[:300]}\nexit_reason={self.exit_reason}\n{trace_txt}",
                        encoding="utf-8",
                    )
                except Exception:
                    pass
                print("TV_RATINGS_TRACE " + trace_txt[-1200:].replace("\n", " | "), flush=True)
                raise
            finally:
                self.stop_event.set()
                self._main_loop_running = False
                with contextlib.suppress(Exception):
                    self.imu_monitor.close()
                with contextlib.suppress(Exception):
                    self.power_monitor.close()
                # Join audio capture thread first so no recorder reads happen during close
                if self.audio_thread is not None:
                    self.audio_thread.join(timeout=2.0)
                    self.audio_thread = None
                if audio_opened:
                    with contextlib.suppress(Exception):
                        self.audio.close()
                if vision_opened:
                    with contextlib.suppress(Exception):
                        self.vision.close()
                if self.web_server is not None:
                    self.web_server.close()
                    self.web_server = None
                if screen_opened and self.screen is not None:
                    self.screen.close()
                if getattr(self, "cloud_thread", None) is not None:
                    with contextlib.suppress(Exception):
                        self.cloud_thread.join(timeout=3.0)
                    self.cloud_thread = None
                if hasattr(self, "storage") and self.storage is not None:
                    with contextlib.suppress(Exception):
                        self.storage.end_session(self.session_id, int(time.time() * 1000))
                    with contextlib.suppress(Exception):
                        self.storage.close()
                gc.collect()
                # Restore system files AFTER camera/models are fully released, then refresh C++ sys_conf cache
                # so any late MaixPy config flush writes the restored value (never stale ai_isp=1).
                if self.ai_isp_restore_on_exit:
                    with contextlib.suppress(Exception):
                        from .vision_front import refresh_sys_config_cache

                        self._ai_isp_file_ctrl.restore_baseline()
                        refresh_sys_config_cache()
                # Power protection poweroff ONLY after clean exit restore has completed
                if getattr(self, "_request_poweroff_after_exit", False):
                    with contextlib.suppress(Exception):
                        import subprocess as _sp

                        self._log_event("数据与系统配置已保护还原，执行安全关机保护电池")
                        _sp.Popen(["systemctl", "poweroff"], stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, start_new_session=True)

    def _finalize_and_get_summary(self) -> dict:
        self._flush_event_log()
        summary = self._build_summary()
        try:
            self._persist_rows(self.fusion.collect_rows())
            summary["viewer_rows_written"] = self.rows_written
        except Exception:
            pass
        try:
            (Path("/run/tv_ratings")).mkdir(parents=True, exist_ok=True)
            (Path("/run/tv_ratings") / "last_summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        return summary

    def _build_summary(self) -> dict:
        return {
            "session_id": self.session_id,
            "exit_reason": self.exit_reason,
            "wall_elapsed_s": round((time.time() * 1000 - self.started_wall_ms) / 1000.0, 2),
            "frames_read": self.frames_read,
            "scene_detects": self.scene_detects,
            "track_ticks": self.track_ticks,
            "tracking_enabled": bool(self.tracking_enabled and hasattr(self.vision, "track_step")),
            "npu_ready": bool(getattr(self.vision, "npu_ready", False)),
            "npu_errors": list(getattr(self.vision, "npu_errors", [])),
            "audio_samples": self.audio_frames_total,
            "audio_errors": self.audio_errors,
            "sound_label_end": self.sound_label,
            "seconds_closed": self.seconds_closed,
            "viewer_rows_written": self.rows_written,
            "map_key_configured": bool(self.map_key),
            "vlm_enabled": self.vlm_enabled,
            "vlm_calls": self.vlm_calls,
            "vlm_ok": self.vlm_ok,
            "agent_runs": self.agent_runs,
            "tool_calls_executed": self.tool_calls_executed,
            "export_count": self.export_count,
            "profile_end": self.profile,
            "web_port": self.web_server.actual_port if self.web_server is not None else None,
            "camera_wh": [int(self.vision.width), int(self.vision.height)] if hasattr(self.vision, "width") else None,
            "screen_wh": [int(self.screen.w), int(self.screen.h)] if self.screen is not None else None,
            "contact_sheet_jpeg_ok": self.contact_sheet_jpeg_ok,
            "contact_sheet_jpeg_bytes": self.contact_sheet_jpeg_test_bytes,
            "event_log_path": str(self.event_log_path),
            "event_log_lines": self._ev_flushed_lines,
            "db_path": str(self.db_path),
            "live_state_path": str(self.live_state_path),
        }


# ---------------- Fake hardware adapters for Mac self-test & offline tests ----------------


class _FakeFrame:
    def __init__(self, w=640, h=480):
        self._w, self._h = w, h

    def width(self):
        return self._w

    def height(self):
        return self._h

    def copy(self):
        return self

    def resize(self, w, h):
        return self


class FakeVisionAdapter:
    def __init__(self, width=640, height=480):
        self.w, self.h = width, height
        self.opened = False
        self.closed = False
        self.npu_ready = True
        self.npu_errors = []

    def open(self):
        self.opened = True
        self.closed = False

    def open_local_npu(self, load_emotion=False):
        self.npu_ready = True

    def read_frame_copy(self):
        if self.closed:
            raise RuntimeError("closed")
        time.sleep(0.005)
        return _FakeFrame(self.w, self.h)

    def detect_scene(self, frame, now_wall_ms, max_people_for_sheet=4):
        from .fusion import GeometrySample

        return (
            [{"id": "V1", "box": (200, 100, 120, 220), "score": 0.9}],
            {},
            [GeometrySample(viewer_key="V1", present=True, posture="sitting", head_toward_tv=True)],
        )

    def close(self):
        self.closed = True


class FakeAudioAdapter:
    def __init__(self, sample_rate=48000, amp=1200):
        self.sample_rate = sample_rate
        self.amp = amp
        self.opened = False
        self.closed = False

    def open(self):
        self.opened = True

    def read_available_chunk(self, max_ms=50):
        if self.closed:
            return b"", 0
        n = int(self.sample_rate * max_ms / 1000)
        # Sine wave PCM so RMS > 0
        import math, struct

        pcm = bytearray()
        t0 = getattr(self, "_pcm_t", 0.0)
        for i in range(n):
            t = t0 + i / float(self.sample_rate)
            env = 0.55 + 0.45 * math.sin(2 * math.pi * 3.2 * t)
            v = int(self.amp * 1.6 * env * math.sin(i * 0.16 + t0 * 0.2))
            pcm += struct.pack("<h", v)
        self._pcm_t = t0 + n / float(self.sample_rate)
        time.sleep(max_ms / 1000.0 * 0.5)
        return bytes(pcm), n

    def close(self):
        self.closed = True


def run_board_runtime(settings: dict, **kwargs) -> dict:
    """Run the foreground runtime with real board hardware (or injected test adapters)."""
    engine = RuntimeEngine(settings, **kwargs)
    return engine.run()


def _run_self_test() -> dict:
    from .config import load_settings

    tmp = Path(tempfile.mkdtemp(prefix="tv_ratings_selftest_"))
    settings = load_settings()
    summary = run_board_runtime(
        settings,
        vision=FakeVisionAdapter(),
        audio=FakeAudioAdapter(),
        screen=None,
        db_path=tmp / "data" / "ratings.db",
        live_state_path=tmp / "run" / "live_state.json",
        busy_path=tmp / "run" / "busy",
        run_seconds=2.3,
        disable_cloud=True,
        use_web=True,
        web_port=0,
    )
    db_exists = Path(summary["db_path"]).is_file()
    snap_exists = Path(summary["live_state_path"]).is_file()
    ok = bool(
        summary["frames_read"] > 10
        and summary["audio_samples"] > 1000
        and summary["seconds_closed"] >= 1
        and summary["viewer_rows_written"] > 0
        and db_exists
        and snap_exists
    )
    summary["self_test_ok"] = ok
    shutil_clean(tmp)
    return summary


def shutil_clean(p: Path) -> None:
    import shutil

    shutil.rmtree(p, ignore_errors=True)


def main() -> None:
    install_sigterm_handler()

    if "--self-test" in sys.argv:
        summary = _run_self_test()
        print("TV_RATINGS_SUMMARY " + json.dumps(summary, ensure_ascii=False))
        if not summary.get("self_test_ok"):
            raise SystemExit(1)
        return

    if importlib.util.find_spec("maix") is None:
        print("tv_ratings requires PineaCAM board runtime (maix module not present on this host).")
        raise SystemExit(2)

    from .config import load_settings, redact_text
    from .http_util import Notice

    try:
        override = Path("/root/tv_ratings/settings.json")
        settings = load_settings(override_path=override if override.exists() else None)

        # Development overrides from tmpfs (used for timed automated board verification)
        run_seconds = None
        db_path = None
        web_port = None
        web_host = None
        web_token = None
        disable_cloud = False
        auto_actions = None
        if DEV_OVERRIDE_PATH.is_file() and not DEV_OVERRIDE_PATH.is_symlink():
            try:
                ov = json.loads(DEV_OVERRIDE_PATH.read_text(encoding="utf-8"))
                if isinstance(ov, dict):
                    if ov.get("run_seconds") is not None:
                        rs = float(ov["run_seconds"])
                        if 1.0 <= rs <= 300.0:
                            run_seconds = rs
                    if ov.get("db_path"):
                        db_path = str(ov["db_path"])
                    if ov.get("web_port") is not None:
                        web_port = int(ov["web_port"])
                    if isinstance(ov.get("web_host"), str) and ov["web_host"].strip():
                        web_host = ov["web_host"].strip()
                    if isinstance(ov.get("web_token"), str) and ov["web_token"].strip():
                        web_token = ov["web_token"].strip()
                    disable_cloud = bool(ov.get("disable_cloud", False))
                    if isinstance(ov.get("auto_actions"), list):
                        auto_actions = ov["auto_actions"][:20]
            except Exception:
                pass

        from .vision_front import MaixVisionFront
        from .audio_capture import MaixAudioSource
        from .screen_ui import MaixScreen

        cam_w = int(settings["camera"].get("width", 1280))
        cam_h = int(settings["camera"].get("height", 720))
        vision = MaixVisionFront(width=cam_w, height=cam_h, fps=int(settings["camera"].get("fps", 15)), tracking_cfg=settings.get("tracking"))
        audio = MaixAudioSource(sample_rate=int(settings["audio"]["capture_rate"]), volume=80)
        screen = MaixScreen()

        need_exit_fn = None
        try:
            from maix import app  # type: ignore

            need_exit_fn = lambda: bool(app.need_exit())
        except Exception:
            need_exit_fn = lambda: False

        summary = run_board_runtime(
            settings,
            vision=vision,
            audio=audio,
            screen=screen,
            db_path=db_path,
            run_seconds=run_seconds,
            disable_cloud=disable_cloud,
            use_web=True,
            web_port=web_port,
            web_host=web_host,
            web_token=web_token,
            app_need_exit=need_exit_fn,
            auto_actions=auto_actions,
            busy_path=BUSY_DEFAULT,
        )
        print("TV_RATINGS_SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
        return
    except SystemExit as exc:
        import traceback
        if exc.code not in (0, None):
            try:
                (Path("/run/tv_ratings") / "last_exit_debug.txt").write_text(
                    f"SystemExit code={exc.code}\n" + traceback.format_exc()[-1500:], encoding="utf-8"
                )
            except Exception:
                pass
            print(f"TV_RATINGS_SYSTEM_EXIT code={exc.code}", flush=True)
        raise
    except BaseException as exc:
        import traceback
        trace_txt = traceback.format_exc()[-1800:]
        try:
            (Path("/run/tv_ratings") / "last_exit_debug.txt").write_text(
                f"Main BaseException {type(exc).__name__}\n{trace_txt}", encoding="utf-8"
            )
        except Exception:
            pass
        print("TV_RATINGS_MAIN_TRACE " + trace_txt[-1000:].replace("\n", " | "), flush=True)
        raise
    except Notice as exc:
        print("TV_RATINGS_NOTICE " + str(exc)[:120], flush=True)
        raise SystemExit(2) from None
    except Exception as exc:
        print("TV_RATINGS_ERROR " + redact_text(f"{type(exc).__name__}: {str(exc)[:120]}"), flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
