from __future__ import annotations

import os
from pathlib import Path
import stat

import pytest

from board.src.config import (
    ConfigValidationError,
    deep_merge,
    load_default_settings,
    redact_text,
    validate_settings,
)
from board.src.http_util import Notice, read_key_file
from scripts.setup_secrets import SecretsValidationError, validate_secrets_payload, write_secrets_local


def test_default_settings_valid_and_deep_merge(settings):
    assert settings["vlm"]["model_fast"] == "MiniCPM-V-4.7-1B"
    merged = deep_merge(settings, {"vlm": {"max_tokens": 512}, "audio": {"window_seconds": 6.0}})
    assert merged["vlm"]["max_tokens"] == 512
    assert merged["vlm"]["model_fast"] == "MiniCPM-V-4.7-1B"
    assert settings["vlm"]["max_tokens"] == 380  # base untouched


def test_settings_rejects_acr_oversize_window(settings):
    bad = deep_merge(settings, {"audio": {"window_seconds": 14.0}})
    with pytest.raises(ConfigValidationError):
        validate_settings(bad)
    bad2 = deep_merge(settings, {"audio": {"window_seconds": 18.0}})  # exceeds ring 16s too
    with pytest.raises(ConfigValidationError):
        validate_settings(bad2)


def test_redact_text_masks_bearer_and_sk_keys():
    raw = "Authorization: Bearer sk-" "live1234567890abcdef" " and apiKey='abcdef123456789' secret=myPlainSecret99"
    out = redact_text(raw, extra_secrets=["myPlainSecret99"])
    assert "sk-" + "live1234567890abcdef" not in out
    assert "abcdef123456789" not in out
    assert "myPlainSecret99" not in out
    assert "***REDACTED***" in out


def test_read_key_file_enforces_permissions_and_symlink(tmp_path: Path):
    key = tmp_path / "key"
    key.write_text("test_personal_key_123\n", encoding="utf-8")
    os.chmod(key, 0o600)
    assert read_key_file(key) == "test_personal_key_123"

    os.chmod(key, 0o644)
    with pytest.raises(Notice):
        read_key_file(key)

    os.chmod(key, 0o600)
    link = tmp_path / "key_link"
    link.symlink_to(key)
    with pytest.raises(Notice):
        read_key_file(link)


def test_secrets_payload_and_atomic_0600_write(tmp_path: Path):
    payload = {
        "map_api_key": "map-test-key-12345",
        "acr_avr": {"host": "identify-test.example.com", "access_key": "ak1", "access_secret": "sk1"},
        "acr_lcd": {"host": "identify-test.example.com", "access_key": "ak2", "access_secret": "sk2"},
        "local_tool_token": "0123456789abcdef0123456789abcdef",
    }
    clean = validate_secrets_payload(payload)
    out = tmp_path / "cfgdir" / "secrets.json"
    write_secrets_local(out, clean)
    mode = stat.S_IMODE(out.stat().st_mode)
    assert mode == 0o600
    assert out.parent.stat().st_mode & 0o077 == 0

    # Rewrite with pre-existing loose permission file -> still ends up 0600 atomically
    os.chmod(out, 0o644)
    write_secrets_local(out, clean)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600

    with pytest.raises(SecretsValidationError):
        bad = dict(payload, local_tool_token="short")
        validate_secrets_payload(bad)
