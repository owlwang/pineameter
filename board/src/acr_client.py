from __future__ import annotations

"""Audio identification API helpers: signing, WAV/multipart, response parsing.

Pure logic (stdlib only) plus an injectable transport so Mac unit tests never touch network.
"""

from array import array
import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import io
import json
import math
import time
from typing import Any, Mapping
import uuid
import wave

from .http_util import HttpStatusError, Notice, Transport, default_urllib_transport


def build_signature(
    access_key: str,
    access_secret: str,
    data_type: str,
    timestamp: str | int,
    http_method: str = "POST",
    http_uri: str = "/v1/identify",
) -> str:
    string_to_sign = (
        f"{http_method}\n{http_uri}\n{access_key}\n{data_type}\n1\n{timestamp}"
    )
    digest = hmac.new(
        access_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def build_identify_fields(
    access_key: str,
    access_secret: str,
    sample_bytes_len: int,
    data_type: str = "audio",
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    return {
        "access_key": access_key,
        "sample_bytes": str(int(sample_bytes_len)),
        "timestamp": str(ts),
        "data_type": data_type,
        "signature_version": "1",
        "signature": build_signature(access_key, access_secret, data_type, ts),
    }


def encode_multipart(
    fields: Mapping[str, str],
    file_field: str = "sample",
    filename: str = "sample.wav",
    file_bytes: bytes = b"",
    content_type: str = "audio/wav",
    boundary: str | None = None,
) -> tuple[bytes, str]:
    b = boundary or ("----PineaRatings" + uuid.uuid4().hex)
    out = bytearray()
    for name, value in fields.items():
        out.extend(f"--{b}\r\n".encode("ascii"))
        out.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        out.extend(str(value).encode("utf-8"))
        out.extend(b"\r\n")
    safe_filename = filename.replace('"', "") or "sample.wav"
    out.extend(f"--{b}\r\n".encode("ascii"))
    out.extend(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_filename}"\r\n'.encode("utf-8")
    )
    out.extend(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    out.extend(file_bytes)
    out.extend(f"\r\n--{b}--\r\n".encode("ascii"))
    return bytes(out), f"multipart/form-data; boundary={b}"


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    if len(pcm_bytes) % 2 != 0:
        raise ValueError("S16LE PCM byte count must be even")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def downsample_48k_to_16k(pcm_48k_bytes: bytes, use_scipy: bool | None = None) -> bytes:
    """Downsample 48 kHz S16LE mono by 3 to 16 kHz with anti-aliasing.

    Prefers scipy.signal.resample_poly (preinstalled on MaixCAM2), then numpy convolution,
    then a small pure-Python FIR fallback for unit tests.
    """
    n = len(pcm_48k_bytes) // 2
    if n == 0:
        return b""
    arr = array("h")
    arr.frombytes(pcm_48k_bytes[: n * 2])
    import sys
    if sys.byteorder != "little":
        arr.byteswap()

    out_n = n // 3
    if out_n == 0:
        return b""

    if use_scipy is not False:
        try:
            import numpy as np  # type: ignore
            from scipy.signal import resample_poly  # type: ignore
        except ImportError:
            if use_scipy is True:
                raise Notice("scipy/numpy 不可用，无法做带抗混叠重采样")
        else:
            y = resample_poly(np.asarray(arr, dtype=np.float64), 1, 3)
            out = array("h", [int(max(-32768, min(32767, round(v)))) for v in y[:out_n]])
            if sys.byteorder != "little":
                out.byteswap()
            return out.tobytes()

    # Build 49-tap anti-alias lowpass cutoff ~ pi/3
    taps = 49
    cutoff = 1.0 / 3.0
    kernel: list[float] = []
    center = (taps - 1) / 2.0
    for i in range(taps):
        x = (i - center) * cutoff
        sinc = 1.0 if abs(x) < 1e-12 else math.sin(math.pi * x) / (math.pi * x)
        window = 0.54 - 0.46 * math.cos(2 * math.pi * i / (taps - 1))
        kernel.append(sinc * window)
    norm = sum(kernel)
    kernel = [k / norm for k in kernel]

    try:
        import numpy as np  # type: ignore
    except ImportError:
        np = None  # type: ignore[assignment]

    if np is not None:
        padded = np.pad(np.asarray(arr, dtype=np.float64), (center_i := taps // 2, taps - 1 - center_i), mode="edge")
        conv = np.convolve(padded, np.asarray(kernel, dtype=np.float64), mode="valid")
        picked = conv[::3][:out_n]
        out = array("h", [int(max(-32768, min(32767, round(float(v))))) for v in picked])
    else:
        out_list: list[int] = []
        src = list(arr)
        half = taps // 2
        for out_idx in range(out_n):
            pos = out_idx * 3
            acc = 0.0
            for k in range(taps):
                idx = pos + k - half
                if idx < 0:
                    idx = 0
                elif idx >= n:
                    idx = n - 1
                acc += src[idx] * kernel[k]
            out_list.append(int(max(-32768, min(32767, round(acc)))))
        out = array("h", out_list)

    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def _to_float(v: Any, default: float | None = None) -> float | None:
    if isinstance(v, bool) or v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return default
    return default


def _to_int(v: Any, default: int | None = None) -> int | None:
    f = _to_float(v, None)
    if f is None or not math.isfinite(f):
        return default
    return int(round(f))


@dataclass(frozen=True)
class ChannelMatch:
    title: str
    acrid: str
    score: float | None
    result_type: str
    timestamps_ms: int | None


@dataclass(frozen=True)
class CustomFileMatch:
    acrid: str
    audio_id: str
    title: str
    bucket_id: str
    score: float | None
    play_offset_ms: int | None = None
    db_begin_ms: int | None = None
    db_end_ms: int | None = None
    sample_begin_ms: int | None = None
    sample_end_ms: int | None = None

    def estimate_start_wall_ms(self, sample_start_wall_ms: int, sample_duration_ms: int) -> tuple[int, str]:
        if self.sample_begin_ms is not None and self.db_begin_ms is not None:
            est = sample_start_wall_ms + self.sample_begin_ms - self.db_begin_ms
            return int(round(est)), "db_sample_offsets"
        if self.play_offset_ms is not None:
            est = sample_start_wall_ms + sample_duration_ms - self.play_offset_ms
            return int(round(est)), "play_offset_from_sample_end"
        return int(round(sample_start_wall_ms)), "sample_start_fallback"


@dataclass
class IdentifyOutcome:
    http_status: int
    status_code: int | None
    status_msg: str
    channels: list[ChannelMatch] = field(default_factory=list)
    custom_files: list[CustomFileMatch] = field(default_factory=list)
    server_timestamp_utc: Any = None

    @property
    def ok(self) -> bool:
        return self.http_status == 200 and self.status_code == 0


class AcrResponseError(Exception):
    pass


def parse_identify_response(payload: bytes | str | Mapping[str, Any], http_status: int = 200) -> IdentifyOutcome:
    if int(http_status) != 200:
        raise HttpStatusError(int(http_status), b"")
    if isinstance(payload, (bytes, str)):
        try:
            data = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AcrResponseError("音频识别服务响应不是合法 JSON") from None
    elif isinstance(payload, Mapping):
        data = dict(payload)
    else:
        raise AcrResponseError("音频识别服务响应类型不正确")

    if not isinstance(data, dict):
        raise AcrResponseError("音频识别服务响应根节点不是对象")

    status = data.get("status") if isinstance(data.get("status"), Mapping) else {}
    code = _to_int(status.get("code"), -1)
    msg = str(status.get("msg", ""))
    if code != 0:
        # Business-level "no match" or non-fatal status: clean non-match outcome, never throw.
        return IdentifyOutcome(http_status=200, status_code=code, status_msg=msg)

    metadata = data.get("metadata") if isinstance(data.get("metadata"), Mapping) else {}

    raw_streams = metadata.get("custom_streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raw_streams = metadata.get("streams")
    if not isinstance(raw_streams, list):
        raw_streams = []

    channels_by_key: dict[str, ChannelMatch] = {}
    for item in raw_streams:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title", "") or "")
        acrid = str(item.get("acrid", item.get("acr_id", "")) or "")
        if not title and not acrid:
            continue
        cm = ChannelMatch(
            title=title,
            acrid=acrid or title,
            score=_to_float(item.get("score"), None),
            result_type=str(item.get("result_type", "live") or "live"),
            timestamps_ms=_to_int(item.get("timestamps_ms"), None),
        )
        key = cm.acrid
        prev = channels_by_key.get(key)
        if prev is None or (cm.score or 0) > (prev.score or 0):
            channels_by_key[key] = cm
    channels = sorted(channels_by_key.values(), key=lambda c: (c.score if c.score is not None else 0.0), reverse=True)

    raw_files = metadata.get("custom_files")
    if not isinstance(raw_files, list):
        raw_files = []
    custom_files: list[CustomFileMatch] = []
    for item in raw_files:
        if not isinstance(item, Mapping):
            continue
        custom_files.append(
            CustomFileMatch(
                acrid=str(item.get("acrid", "") or ""),
                audio_id=str(item.get("audio_id", "") or ""),
                title=str(item.get("title", "") or ""),
                bucket_id=str(item.get("bucket_id", "") or ""),
                score=_to_float(item.get("score"), None),
                play_offset_ms=_to_int(item.get("play_offset_ms"), None),
                db_begin_ms=_to_int(item.get("db_begin_time_offset_ms"), None),
                db_end_ms=_to_int(item.get("db_end_time_offset_ms"), None),
                sample_begin_ms=_to_int(item.get("sample_begin_time_offset_ms"), None),
                sample_end_ms=_to_int(item.get("sample_end_time_offset_ms"), None),
            )
        )
    custom_files.sort(key=lambda c: (c.score if c.score is not None else 100.0), reverse=True)

    return IdentifyOutcome(
        http_status=200,
        status_code=0,
        status_msg=msg or "Success",
        channels=channels,
        custom_files=custom_files,
        server_timestamp_utc=metadata.get("timestamp_utc"),
    )


class AcrIdentifyClient:
    """Minimal REST client for /v1/identify with injectable transport."""

    def __init__(self, creds: Mapping[str, str], timeout_s: float = 8.0, transport: Transport | None = None):
        self.host = str(creds["host"]).replace("https://", "").replace("http://", "").strip("/")
        self.access_key = str(creds["access_key"])
        self.access_secret = str(creds["access_secret"])
        self.timeout_s = float(timeout_s)
        self._transport = transport or default_urllib_transport

    def identify(self, wav_bytes: bytes, data_type: str = "audio", timestamp: int | None = None) -> IdentifyOutcome:
        fields = build_identify_fields(
            self.access_key, self.access_secret, len(wav_bytes), data_type=data_type, timestamp=timestamp
        )
        body, ctype = encode_multipart(fields, file_bytes=wav_bytes)
        url = f"https://{self.host}/v1/identify"
        headers = {"Content-Type": ctype}
        status, raw = self._transport(url, body, headers, self.timeout_s)
        return parse_identify_response(raw, http_status=status)
