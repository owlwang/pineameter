from __future__ import annotations

"""MiniCPM-V response extraction, strict schema validation and HTTP client."""

from dataclasses import dataclass, field
import json
import time
from typing import Any, Callable, Mapping

from .http_util import Notice, Transport, friendly_http_error, post_json

GAZE_TARGETS = {"tv", "phone", "person", "away", "unclear"}
POSTURES = {"sitting", "standing", "lying", "leaving", "unclear"}
ACTIVITIES = {"watching_tv", "using_phone", "talking", "eating", "leaving", "resting", "other"}
EXPRESSIONS = {"neutral", "happy", "surprised", "frown", "sad", "unclear"}


class VlmSchemaError(Exception):
    pass


@dataclass(frozen=True)
class VlmItem:
    viewer_key: str
    gaze_target: str
    posture: str
    activity: str
    expression: str
    confidence: float


@dataclass
class VlmParseResult:
    items: dict[str, VlmItem] = field(default_factory=dict)
    dropped_ids: list[str] = field(default_factory=list)
    coerced_fields: int = 0


_ZERO_WIDTH_CHARS = str.maketrans("", "", "\u200b\u200c\u200d\ufeff")


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract first balanced JSON object using raw_decode, stripping invisible zero-width chars.

    Verified on real MiniCPM-V-4.7-1B responses: model occasionally emits a zero-width char
    (e.g. inside the key name "viewers"), which looks identical in print() but breaks dict.get().
    """
    if not isinstance(text, str):
        raise VlmSchemaError("模型返回为空")
    cleaned = text.translate(_ZERO_WIDTH_CHARS)
    if not cleaned.strip():
        raise VlmSchemaError("模型返回为空")
    decoder = json.JSONDecoder()
    stripped = cleaned.strip()
    try:
        obj, _ = decoder.raw_decode(stripped)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    for idx, ch in enumerate(stripped):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(stripped[idx:])
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            return obj
        # Small-model delimiter repair: close unclosed '[' / '{' brackets outside string literals.
        repaired = _close_unclosed_delimiters(stripped[idx:])
        if repaired is not None:
            try:
                obj = json.loads(repaired)
                if isinstance(obj, dict):
                    return obj
            except (json.JSONDecodeError, ValueError):
                pass

    # Last-resort typographic normalization (only reached when ASCII JSON attempts all failed):
    # fullwidth quotes “ ” and fullwidth colon ： sometimes emitted by Chinese-capable small models.
    alt = stripped.translate(str.maketrans({"\u201c": '"', "\u201d": '"', "\uff1a": ":"}))
    if alt != stripped:
        try:
            obj, _ = decoder.raw_decode(alt)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        for idx, ch in enumerate(alt):
            if ch != "{":
                continue
            try:
                obj, _ = decoder.raw_decode(alt[idx:])
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict):
                return obj
            repaired = _close_unclosed_delimiters(alt[idx:])
            if repaired is not None:
                try:
                    obj = json.loads(repaired)
                    if isinstance(obj, dict):
                        return obj
                except (json.JSONDecodeError, ValueError):
                    pass
    raise VlmSchemaError("返回内容中找不到合法 JSON 对象")


def _close_unclosed_delimiters(fragment: str) -> str | None:
    """Return fragment + exact closing brackets for unclosed { [ (outside strings), or None.

    Never rewrites string contents; returns None if inside an unterminated string or braces over-closed.
    """
    stack: list[str] = []
    in_str = False
    escape = False
    for ch in fragment:
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
    if in_str or not stack or len(stack) > 3:
        return None
    # Cut at the last complete string/closing point before incomplete trailing tokens if needed
    return fragment.rstrip().rstrip(",") + "".join(reversed(stack))


def _enum_or(val: Any, allowed: set[str], fallback: str) -> tuple[str, bool]:
    if isinstance(val, str) and val in allowed:
        return val, False
    return fallback, True


def _confidence(val: Any) -> tuple[float, bool]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0.5, True
    f = float(val)
    if f < 0.0:
        return 0.0, True
    if f > 1.0:
        return 1.0, True
    return f, False


def validate_viewers_payload(
    data: Mapping[str, Any],
    allowed_ids: list[str] | set[str],
    id_map: Mapping[str, str] | None = None,
) -> VlmParseResult:
    if not isinstance(data, Mapping):
        raise VlmSchemaError("VLM JSON 根节点不是对象")
    obj_norm = dict(data)
    if "viewers" not in obj_norm:
        for k in list(obj_norm.keys()):
            if isinstance(k, str) and k.strip().lower() == "viewers":
                obj_norm["viewers"] = obj_norm.pop(k)
                break
    viewers = obj_norm.get("viewers")
    if isinstance(viewers, dict):
        # Tolerate model returning {"V1": {...}} mapping form
        converted = []
        for vk, vv in viewers.items():
            if isinstance(vv, Mapping):
                entry = dict(vv)
                entry.setdefault("id", str(vk))
                converted.append(entry)
        viewers = converted
    if not isinstance(viewers, list):
        raise VlmSchemaError("VLM JSON 缺少 viewers 数组")

    allowed = set(allowed_ids)
    mapping = dict(id_map) if id_map is not None else {i: i for i in allowed}
    result = VlmParseResult()

    for entry in viewers:
        if not isinstance(entry, Mapping):
            result.coerced_fields += 1
            continue
        raw_vid = entry.get("id")
        vid = str(raw_vid).strip() if raw_vid is not None and not isinstance(raw_vid, bool) else ""
        if vid not in allowed and vid:
            # Tolerate small model returning "1" / "v1" / 1 for "V1", only if target in allowed whitelist
            stripped_v = vid.lstrip("Vv")
            cand = "V" + stripped_v if stripped_v else ""
            if cand in allowed:
                vid = cand
            elif vid.upper() in allowed:
                vid = vid.upper()
        if not vid or vid not in allowed:
            result.dropped_ids.append(str(raw_vid))
            continue
        viewer_key = mapping.get(vid, vid)

        gaze, c1 = _enum_or(entry.get("gaze_target"), GAZE_TARGETS, "unclear")
        posture, c2 = _enum_or(entry.get("posture"), POSTURES, "unclear")
        activity, c3 = _enum_or(entry.get("activity"), ACTIVITIES, "other")
        expr, c4 = _enum_or(entry.get("expression"), EXPRESSIONS, "unclear")
        conf, c5 = _confidence(entry.get("confidence"))

        item = VlmItem(
            viewer_key=viewer_key,
            gaze_target=gaze,
            posture=posture,
            activity=activity,
            expression=expr,
            confidence=conf,
        )
        prev = result.items.get(viewer_key)
        # Deterministic handling of duplicate IDs: keep higher confidence
        if prev is None or item.confidence >= prev.confidence:
            result.items[viewer_key] = item
        result.coerced_fields += int(c1) + int(c2) + int(c3) + int(c4) + int(c5)

    return result


def parse_vlm_content(
    content: str,
    allowed_ids: list[str] | set[str],
    id_map: Mapping[str, str] | None = None,
) -> VlmParseResult:
    obj = extract_json_object(content)
    return validate_viewers_payload(obj, allowed_ids=allowed_ids, id_map=id_map)


class VlmClient:
    """Minimal OpenAI-compatible client for MiniCPM-V (stream=False)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | Callable[[], str],
        timeout_s: float = 8.0,
        max_tokens: int = 380,
        transport: Transport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._api_key = api_key
        self.timeout_s = float(timeout_s)
        self.max_tokens = int(max_tokens)
        self._transport = transport

    def _key(self) -> str:
        key = self._api_key() if callable(self._api_key) else self._api_key
        if not key:
            raise Notice("未配置 MAP 个人 API Key")
        return key

    def verify_audience(
        self,
        jpg_bytes: bytes,
        prompt_text: str,
        extra_context_text: str = "",
        model_override: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if not (jpg_bytes[:2] == b"\xff\xd8" and jpg_bytes[-2:] == b"\xff\xd9"):
            raise VlmSchemaError("输入不是有效 JPEG 字节")
        if len(jpg_bytes) > 4 * 1024 * 1024:
            raise VlmSchemaError("JPEG 超过 4MB 上限")

        import base64

        text = prompt_text if not extra_context_text else (prompt_text + "\n\n补充上下文：\n" + extra_context_text)
        payload: dict[str, Any] = {
            "model": model_override or self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": text},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/jpeg;base64," + base64.b64encode(jpg_bytes).decode("ascii")
                            },
                        },
                    ],
                }
            ],
            "max_tokens": self.max_tokens,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        url = self.base_url + "/chat/completions"
        t0 = time.monotonic()
        try:
            resp = post_json(
                url,
                payload,
                headers={"Authorization": "Bearer " + self._key()},
                timeout=self.timeout_s,
                transport=self._transport,
                max_response_bytes=4 * 1024 * 1024,
            )
        except Exception as exc:
            raise Notice(friendly_http_error(exc)) from None
        latency_ms = (time.monotonic() - t0) * 1000.0

        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise VlmSchemaError("VLM 响应缺少 choices")
        message = choices[0].get("message")
        if not isinstance(message, Mapping) or not isinstance(message.get("content"), str) or not message["content"].strip():
            raise VlmSchemaError("VLM 响应 content 为空")
        usage = resp.get("usage") if isinstance(resp.get("usage"), Mapping) else {}
        meta = {
            "latency_ms": latency_ms,
            "model": payload["model"],
            "tokens_in": usage.get("prompt_tokens"),
            "tokens_out": usage.get("completion_tokens"),
        }
        return str(message["content"]), meta
