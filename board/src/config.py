from __future__ import annotations

"""Settings loading, deep merge, validation and secret redaction (pure stdlib, no maix)."""

import copy
import json
import re
from pathlib import Path
from typing import Any, Mapping


class ConfigValidationError(ValueError):
    """Raised when settings are missing required sections or have unsafe values."""


_REQUIRED_SECTIONS = (
    "camera",
    "audio",
    "fingerprint",
    "vlm",
    "fusion",
    "agent",
    "storage",
)

_SECRET_PATTERNS = (
    re.compile(r"(Authorization\s*[:=]\s*Bearer\s+)[^\s'\"]+", re.IGNORECASE),
    re.compile(r"((?:access_secret|apiKey|api_key|access_key|local_tool_token)\s*['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+", re.IGNORECASE),
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
)


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge override into a deep copy of base without mutating either."""
    result = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = deep_merge(result[key], value)  # type: ignore[arg-type]
        else:
            result[key] = copy.deepcopy(value)
    return result


def validate_settings(cfg: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(cfg, Mapping):
        raise ConfigValidationError("settings root must be an object")
    for section in _REQUIRED_SECTIONS:
        if not isinstance(cfg.get(section), Mapping):
            raise ConfigValidationError(f"missing or invalid settings section: {section}")

    audio = cfg["audio"]
    cap_rate = float(audio.get("capture_rate", 0))
    query_rate = float(audio.get("query_rate", 0))
    ring_s = float(audio.get("ring_seconds", 0))
    win_s = float(audio.get("window_seconds", 0))
    bwin_s = float(audio.get("boundary_window_seconds", win_s))
    if cap_rate <= 0 or query_rate <= 0 or cap_rate % query_rate != 0:
        raise ConfigValidationError("capture_rate must be a positive integer multiple of query_rate")
    if ring_s <= 0 or not (0 < bwin_s <= 10.0) or not (0 < win_s <= 10.0) or max(win_s, bwin_s) >= ring_s:
        raise ConfigValidationError("audio windows must be >0, <=10s (ACR cap) and smaller than ring_seconds")
    if float(audio.get("silence_timeout_s", 0)) <= 0:
        raise ConfigValidationError("silence_timeout_s must be > 0")

    fp = cfg["fingerprint"]
    if int(fp.get("max_queries_per_minute", 0)) < 1:
        raise ConfigValidationError("max_queries_per_minute must be >= 1")
    for key in ("avr_search_interval_s", "avr_ad_active_interval_s", "lcd_steady_interval_s"):
        if float(fp.get(key, 0)) <= 0:
            raise ConfigValidationError(f"{key} must be > 0")
    if int(fp.get("channel_switch_hits", 0)) < 1:
        raise ConfigValidationError("channel_switch_hits must be >= 1")

    vlm = cfg["vlm"]
    if float(vlm.get("timeout_s", 0)) <= 0 or int(vlm.get("max_tokens", 0)) < 32:
        raise ConfigValidationError("vlm timeout_s must be > 0 and max_tokens >= 32")
    if int(vlm.get("circuit_failures", 0)) < 1 or float(vlm.get("max_rpm", 0)) <= 0:
        raise ConfigValidationError("vlm circuit_failures >= 1 and max_rpm > 0 required")

    fusion = cfg["fusion"]
    if int(fusion.get("non_tv_hysteresis_bins", 0)) < 1:
        raise ConfigValidationError("non_tv_hysteresis_bins must be >= 1")
    if int(fusion.get("backfill_window_s", 0)) < int(fusion["non_tv_hysteresis_bins"]) + 1:
        raise ConfigValidationError("backfill_window_s must exceed hysteresis bins by at least 1s")
    if not (0.0 <= float(fusion.get("min_vlm_confidence", -1)) <= 1.0):
        raise ConfigValidationError("min_vlm_confidence must be in [0,1]")
    return copy.deepcopy(dict(cfg))


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_default_settings() -> dict[str, Any]:
    """Load defaults from embedded bundle data or configs/settings.example.json on disk."""
    try:
        from . import _embedded  # type: ignore[attr-defined]
    except ImportError:
        _embedded = None  # type: ignore[assignment]
    if _embedded is not None and hasattr(_embedded, "DEFAULT_SETTINGS"):
        raw = copy.deepcopy(_embedded.DEFAULT_SETTINGS)
    else:
        path = _project_root() / "configs" / "settings.example.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
    return validate_settings(raw)


def load_settings(override_path: str | Path | None = None) -> dict[str, Any]:
    base = load_default_settings()
    if override_path is not None:
        p = Path(override_path)
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ConfigValidationError("override settings root must be a JSON object")
            base = deep_merge(base, data)
    return validate_settings(base)


def redact_text(text: str, extra_secrets: tuple[str, ...] | list[str] = ()) -> str:
    """Mask API keys, bearer tokens and provided secret strings before logging."""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: (m.group(1) + "***REDACTED***") if m.lastindex else "***REDACTED***", out)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "***REDACTED***")
    return out
