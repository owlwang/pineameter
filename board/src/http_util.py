from __future__ import annotations

"""Safe HTTPS helpers (no redirects, TLS verify on, bounded reads) and key-file checks.

Pure stdlib and Mac-safe: no maix imports and no network performed at import time.
"""

import json
import os
from pathlib import Path
import ssl
import urllib.error
import urllib.request
from typing import Any, Callable


class Notice(Exception):
    """Short, user-displayable message safe to show on screen or logs."""


class HttpStatusError(Exception):
    def __init__(self, code: int, body_snippet: bytes = b""):
        super().__init__(f"HTTP {code}")
        self.code = code
        self.body_snippet = body_snippet[:512]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


# Injected transport signature: (url, body_bytes, headers, timeout_seconds) -> (http_status, response_bytes)
Transport = Callable[[str, bytes, dict[str, str], float], tuple[int, bytes]]


def default_urllib_transport(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read(16 * 1024 * 1024)  # bounded 16 MiB hard cap
            return int(getattr(resp, "status", 200)), data
    except urllib.error.HTTPError as exc:
        try:
            snippet = exc.read(65536)
        except Exception:
            snippet = b""
        raise HttpStatusError(int(exc.code), snippet) from None


def get_json(url: str, headers: dict[str, str] | None = None, timeout: float = 10.0, max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any]:
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise HttpStatusError(int(exc.code), b"") from None
    if len(raw) > max_bytes:
        raise Notice("响应过大，已拒绝读取")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Notice("返回不是合法 JSON") from None
    if not isinstance(obj, dict):
        raise Notice("返回 JSON 根节点不是对象")
    return obj


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    transport: Transport | None = None,
    max_response_bytes: int = 4 * 1024 * 1024,
) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    if transport is not None:
        status, raw = transport(url, body, hdrs, timeout)
        if status >= 300:
            raise HttpStatusError(status, raw[:512])
    else:
        status, raw = default_urllib_transport(url, body, hdrs, timeout)
    if len(raw) > max_response_bytes:
        raise Notice("响应超过大小上限")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Notice("返回不是合法 JSON") from None
    if not isinstance(data, dict):
        raise Notice("返回 JSON 根节点不是对象")
    return data


def friendly_http_error(exc: BaseException) -> str:
    """Classify network errors without leaking URLs, query params or credentials."""
    if isinstance(exc, Notice):
        return str(exc)
    code = None
    if isinstance(exc, HttpStatusError):
        code = exc.code
    elif isinstance(exc, urllib.error.HTTPError):
        code = exc.code
    if code is not None:
        if code in (401, 403):
            return "请检查个人 Key 和模型权限（HTTP 401/403）"
        if code == 429:
            return "额度不足或请求频率超限（HTTP 429），请稍后再试"
        if code in (301, 302, 303, 307, 308):
            return "请求被重定向，请换免认证网络"
        if code >= 500:
            return f"模型服务暂时异常（HTTP {code}），稍后自动重试"
        return f"服务返回 HTTP {code}"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ssl.SSLError, ConnectionError, OSError)):
        return "网络异常或超时，请检查热点、网络与设备时间"
    return "请求处理异常，请查看脱敏日志"


def read_key_file(path: str | Path) -> str:
    """Read a 0600 ASCII API key file with symlink and permission checks (official pattern)."""
    p = Path(path)
    try:
        st = p.lstat()
    except OSError:
        raise Notice("密钥文件不存在，请先配置个人 Key") from None
    import stat as stat_mod

    if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
        raise Notice("密钥路径异常（不允许符号链接）")
    if (st.st_mode & 0o077) != 0:
        raise Notice("密钥文件权限过宽，请设为 0600 后重试")
    try:
        raw = p.read_bytes()
    except OSError:
        raise Notice("无法读取密钥文件") from None
    value = raw.decode("ascii", errors="ignore").strip() if all(32 <= b < 127 for b in raw.strip()) else ""
    if not value or not (1 <= len(value) <= 4096) or not all(33 <= ord(c) <= 126 for c in value):
        raise Notice("个人 Key 内容为空或格式不正确")
    return value
