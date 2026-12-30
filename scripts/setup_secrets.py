#!/usr/bin/env python3
"""Interactive secrets writer (local atomic 0600 write helpers unit-tested offline).

Users run remote secret deployment in their own terminal; secrets never transit chat.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping


class SecretsValidationError(ValueError):
    pass


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip()) and all(32 <= ord(c) <= 126 for c in v.strip())


def validate_secrets_payload(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise SecretsValidationError("secrets 根节点必须是对象")
    if not _nonempty_str(data.get("map_api_key")):
        raise SecretsValidationError("map_api_key 为空或含非法字符")
    for name in ("acr_avr", "acr_lcd"):
        section = data.get(name)
        if not isinstance(section, Mapping):
            raise SecretsValidationError(f"缺少 {name} 配置对象")
        for k in ("host", "access_key", "access_secret"):
            if not _nonempty_str(section.get(k)):
                raise SecretsValidationError(f"{name}.{k} 为空或含非法字符")
    token = data.get("local_tool_token")
    if not _nonempty_str(token) or len(token.strip()) < 16:
        raise SecretsValidationError("local_tool_token 长度至少 16 位")
    return {
        "map_api_key": str(data["map_api_key"]).strip(),
        "acr_avr": {k: str(data["acr_avr"][k]).strip() for k in ("host", "access_key", "access_secret")},
        "acr_lcd": {k: str(data["acr_lcd"][k]).strip() for k in ("host", "access_key", "access_secret")},
        "local_tool_token": token.strip(),
    }


def write_secrets_local(path: str | Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write JSON with 0600 mode (O_NOFOLLOW temp + os.replace)."""
    clean = validate_secrets_payload(payload)
    p = Path(path)
    parent_created = not p.parent.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    if parent_created:
        os.chmod(p.parent, 0o700)

    tmp = p.parent / (f".{p.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return p


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="写入 0600 权限本地 secrets.json（交互输入，不经聊天）")
    parser.add_argument("--out", required=True, help="本地输出路径，例如 ~/.config/tv_ratings/secrets.json")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        raise SystemExit("请在本人交互式终端运行。")
    import getpass
    import secrets

    map_key = getpass.getpass("MAP 个人 API Key: ").strip()
    avr_host = input("第三方识台 AVR host（填入识别服务域名）: ").strip()
    avr_ak = getpass.getpass("第三方识台 AVR access_key: ").strip()
    avr_sk = getpass.getpass("第三方识台 AVR access_secret: ").strip()
    lcd_host = input("第三方识台 LCD host: ").strip()
    lcd_ak = getpass.getpass("第三方识台 LCD access_key: ").strip()
    lcd_sk = getpass.getpass("第三方识台 LCD access_secret: ").strip()
    payload = {
        "map_api_key": map_key,
        "acr_avr": {"host": avr_host, "access_key": avr_ak, "access_secret": avr_sk},
        "acr_lcd": {"host": lcd_host, "access_key": lcd_ak, "access_secret": lcd_sk},
        "local_tool_token": secrets.token_urlsafe(32),
    }
    out = write_secrets_local(args.out, payload)
    print(f"已写入 {out}（权限 0600；本地工具 Token 已随机生成）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
