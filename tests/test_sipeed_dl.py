from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse

import pytest

from scripts.fetch_sipeed_dl import (
    PowError,
    build_download_url,
    encode_verify_code,
    solve_pow_challenge,
)


def _make_challenge(salt: str, target_n: int, max_n: int = 100000) -> dict:
    ch = hashlib.sha256((salt + str(target_n)).encode("utf-8")).hexdigest()
    return {
        "algorithm": "SHA-256",
        "challenge": ch,
        "maxNumber": max_n,
        "salt": salt,
        "signature": "deadbeef" * 8,
    }


def test_pow_solver_finds_exact_number():
    ci = _make_challenge("test_salt?expires=1798104535&", 12345, max_n=50000)
    n = solve_pow_challenge(ci)
    assert n == 12345
    assert hashlib.sha256((ci["salt"] + str(n)).encode()).hexdigest() == ci["challenge"]


def test_pow_solver_rejects_bad_algorithm_and_impossible_max():
    ci = _make_challenge("salt", 100, max_n=200)
    bad_alg = dict(ci, algorithm="MD5")
    with pytest.raises(PowError):
        solve_pow_challenge(bad_alg)
    too_small = dict(ci, maxNumber=50)
    with pytest.raises(PowError):
        solve_pow_challenge(too_small)


def test_verify_code_base64url_roundtrip_and_download_url_format():
    ci = _make_challenge("abc?expires=123&", 77)
    code = encode_verify_code(ci, 77)
    assert "=" not in code and "+" not in code and "/" not in code
    decoded = json.loads(base64.urlsafe_b64decode(code + "=" * (-len(code) % 4)).decode("utf-8"))
    assert decoded == {
        "algorithm": ci["algorithm"],
        "challenge": ci["challenge"],
        "number": 77,
        "salt": ci["salt"],
        "signature": ci["signature"],
    }
    url = build_download_url("MaixCAM/MaixCAM2/Hardware/file (1).pdf", code)
    assert url.startswith("https://api.dl.sipeed.com/file/download?verify_code=")
    # Official client keeps slashes unescaped in file_url while escaping spaces/parentheses safely
    assert "file_url=MaixCAM/MaixCAM2/Hardware/" in url
    assert "verify_code=" + code in url
