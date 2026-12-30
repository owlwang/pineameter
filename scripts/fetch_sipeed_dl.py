#!/usr/bin/env python3
"""Downloader for Sipeed official dl.sipeed.com public directory files.

Implements the same public client protocol used by dl.sipeed.com's official web UI:
1. GET {API}/_api/pow -> {algorithm, challenge, maxNumber, salt, signature}
2. Find integer n in [0, maxNumber] with SHA256(salt + str(n)).hexdigest() == challenge
3. verify_code = base64url(json.dumps({algorithm, challenge, number, salt, signature}, compact)) without '='
4. GET {API}/file/download?verify_code=<code>&file_url=<path>

Includes pure offline functions (solve_pow_challenge / encode_verify_code) unit-testable on Mac.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.dl.sipeed.com"


class PowError(Exception):
    pass


def solve_pow_challenge(challenge_info: Mapping[str, Any]) -> int:
    alg = str(challenge_info.get("algorithm", "")).upper()
    if alg != "SHA-256":
        raise PowError(f"unsupported PoW algorithm: {alg}")
    salt = str(challenge_info["salt"])
    target = str(challenge_info["challenge"]).lower()
    max_n = int(challenge_info["maxNumber"])
    for n in range(max_n + 1):
        digest = hashlib.sha256((salt + str(n)).encode("utf-8")).hexdigest()
        if digest == target:
            return n
    raise PowError("no PoW number found within maxNumber")


def encode_verify_code(challenge_info: Mapping[str, Any], number: int) -> str:
    obj = {
        "algorithm": challenge_info["algorithm"],
        "challenge": challenge_info["challenge"],
        "number": int(number),
        "salt": challenge_info["salt"],
        "signature": challenge_info["signature"],
    }
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def build_download_url(file_path: str, verify_code: str, api_base: str = API_BASE) -> str:
    return f"{api_base}/file/download?verify_code={urllib.parse.quote(verify_code, safe='=')}&file_url={urllib.parse.quote(file_path, safe='/')}"


def fetch_json(url: str, timeout: float = 20.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "PineaCAM-Project-ReferenceFetcher/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_tree(root_path: str, api_base: str = API_BASE) -> list[dict[str, Any]]:
    dirs = [root_path]
    visited: set[str] = set()
    files: list[dict[str, Any]] = []
    while dirs:
        p = dirs.pop(0)
        if p in visited:
            continue
        visited.add(p)
        url = f"{api_base}/_api/list?path=" + urllib.parse.quote(p, safe="")
        data = fetch_json(url)
        for e in data.get("entries", []):
            if e.get("dir"):
                dirs.append(str(e["path"]))
            else:
                files.append(e)
        time.sleep(0.1)
    return sorted(files, key=lambda f: str(f["path"]))


def download_file(file_path: str, out_path: Path, expected_size: int | None = None, api_base: str = API_BASE) -> dict[str, Any]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for attempt in range(5):
        ci = fetch_json(f"{api_base}/_api/pow")
        n = solve_pow_challenge(ci)
        code = encode_verify_code(ci, n)
        url = build_download_url(file_path, code, api_base=api_base)
        tmp = out_path.with_suffix(out_path.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "PineaCAM-Project-ReferenceFetcher/1.0"})
        try:
            h = hashlib.sha256()
            written = 0
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
            if expected_size is not None and written != int(expected_size):
                raise RuntimeError(f"size mismatch for {file_path}: expected {expected_size}, got {written}")
            tmp.replace(out_path)
            return {
                "path": file_path,
                "local_path": str(out_path),
                "bytes": written,
                "sha256": h.hexdigest(),
            }
        except urllib.error.HTTPError as exc:
            last_err = exc
            if tmp.exists():
                tmp.unlink()
            if exc.code != 429:
                raise
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            try:
                wait_s = float(retry_after) if retry_after else (20.0 * (attempt + 1))
            except ValueError:
                wait_s = 20.0 * (attempt + 1)
            wait_s = max(10.0, min(wait_s, 90.0))
            print(f"  429 rate-limited, sleeping {wait_s:.0f}s before retry {attempt + 1}/5 ...", flush=True)
            time.sleep(wait_s)
    raise RuntimeError(f"failed after retries for {file_path}: {last_err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download public Sipeed dl.sipeed.com directory files with checksums")
    parser.add_argument("--remote-root", default="MaixCAM/MaixCAM2", help="Sipeed DL directory path")
    parser.add_argument("--out-dir", required=True, help="Local directory root for downloaded tree")
    parser.add_argument("--catalog-json", help="Optional output catalog JSON with sha256 records")
    parser.add_argument("--skip-existing", action="store_true", help="Skip files already downloaded with matching size")
    args = parser.parse_args(argv)

    files = list_tree(args.remote_root)
    out_root = Path(args.out_dir)
    records = []
    for f in files:
        remote_path = str(f["path"])
        rel = remote_path[len(args.remote_root) :].lstrip("/")
        local = out_root / rel
        expected = int(f.get("size", 0))
        if args.skip_existing and local.exists() and local.stat().st_size == expected:
            data = local.read_bytes()
            rec = {"path": remote_path, "local_path": str(local), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "skipped_download": True}
        else:
            print(f"Downloading {remote_path} ({expected / 1024:.0f} KiB) ...", flush=True)
            rec = download_file(remote_path, local, expected_size=expected)
            rec["skipped_download"] = False
            time.sleep(3.0)  # polite pacing between files so public server rate limit is respected
        rec["remote_mtime"] = f.get("time")
        rec["remote_size"] = expected
        records.append(rec)

    if args.catalog_json:
        cpath = Path(args.catalog_json)
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(
            json.dumps({"remote_root": args.remote_root, "api_base": API_BASE, "files": records}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    print(f"Completed {len(records)} files, total {sum(r['bytes'] for r in records) / (1024*1024):.2f} MiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
