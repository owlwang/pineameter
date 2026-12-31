#!/usr/bin/env python3
"""Build the board application into an official-style 3-file bundle.

Output directory contains ONLY:
  main.py   - self-contained Python module loader + entrypoint
  app.yaml  - first line `id: tv_ratings`, includes `icon: icon.png`
  icon.png  - valid PNG copied from board/assets

Works offline on Mac (Python >= 3.10, stdlib only).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import struct
import sys
import zlib

ROOT = Path(__file__).resolve().parents[1]

# Explicit topological load order (dependencies before dependents).
MODULE_ORDER = [
    "config",
    "clock",
    "ring_pcm",
    "sound_activity",
    "dwell_gate",
    "http_util",
    "acr_client",
    "audio_state",
    "vlm_client",
    "fusion",
    "person_tracking",
    "local_enrich",
    "industry_metrics",
    "storage",
    "agent_tools",
    "agent_supervisor",
    "audio_capture",
    "vision_front",
    "contact_sheet",
    "screen_ui",
    "cloud_sync",
    "ble_gatt",
    "power_monitor",
    "imu_monitor",
    "ble_maintenance",
    "app_main",
]

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"Bearer\s+sk-[A-Za-z0-9_\-]{12,}", re.IGNORECASE),
)


class BuildError(Exception):
    pass


def find_forbidden_secrets(text: str, extra_forbidden: list[str] | tuple[str, ...] = ()) -> list[str]:
    hits: list[str] = []
    for pat in _SECRET_PATTERNS:
        for m in pat.finditer(text):
            hits.append(f"pattern:{pat.pattern[:24]}")
    for s in extra_forbidden:
        if s and len(s) >= 6 and s in text:
            hits.append("extra_secret_literal")
    return sorted(set(hits))


def validate_png(png: bytes) -> tuple[int, int]:
    if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise BuildError("icon.png is not a valid PNG file")
    w, h = struct.unpack(">II", png[16:24])
    if w == 0 or h == 0:
        raise BuildError("icon.png has zero width or height")
    return w, h


def validate_app_yaml(text: str, app_id: str) -> None:
    lines = text.splitlines()
    if not lines or lines[0] != f"id: {app_id}":
        raise BuildError(f"app.yaml first line must be 'id: {app_id}'")
    id_lines = [ln for ln in lines if ln.strip().startswith("id:")]
    if len(id_lines) != 1:
        raise BuildError("app.yaml must contain exactly one id: line")
    if "icon: icon.png" not in lines:
        raise BuildError("app.yaml must include 'icon: icon.png'")


def build_bundle(
    out_dir: str | Path,
    root: Path = ROOT,
    app_id: str = "tv_ratings",
    extra_forbidden: list[str] | tuple[str, ...] = (),
) -> dict:
    src_dir = root / "board" / "src"
    actual_modules = {p.stem for p in src_dir.glob("*.py") if p.name != "__init__.py"}
    if actual_modules != set(MODULE_ORDER):
        missing_in_order = sorted(actual_modules - set(MODULE_ORDER))
        missing_on_disk = sorted(set(MODULE_ORDER) - actual_modules)
        raise BuildError(
            f"MODULE_ORDER out of sync with board/src: not_in_order={missing_in_order}, missing_files={missing_on_disk}"
        )

    settings = json.loads((root / "configs" / "settings.example.json").read_text(encoding="utf-8"))
    prompts = {
        p.stem: p.read_text(encoding="utf-8")
        for p in sorted((root / "configs" / "prompts").glob("*.txt"))
    }
    web_assets: dict[str, str] = {}
    web_dir = src_dir / "web_assets"
    if web_dir.is_dir():
        for f in sorted(web_dir.iterdir()):
            if f.is_file() and f.suffix in (".html", ".js", ".css"):
                web_assets[f.name] = f.read_text(encoding="utf-8")

    module_sources: dict[str, str] = {}
    combined_for_scan = ""
    for name in MODULE_ORDER:
        src = (src_dir / f"{name}.py").read_text(encoding="utf-8")
        # Compile-check each source individually (catches syntax and 3.10 syntax issues early)
        compile(src, f"tv_board/{name}.py", "exec")
        module_sources[name] = src
        combined_for_scan += src + "\n"

    combined_for_scan += json.dumps(settings, ensure_ascii=False) + "\n"
    combined_for_scan += "\n".join(prompts.values()) + "\n"
    combined_for_scan += "\n".join(web_assets.values())
    hits = find_forbidden_secrets(combined_for_scan, extra_forbidden=extra_forbidden)
    if hits:
        raise BuildError(f"bundle contains forbidden secret patterns: {hits}")

    embedded_literal = (
        "import json as _json\n"
        f"DEFAULT_SETTINGS = _json.loads({json.dumps(json.dumps(settings, ensure_ascii=False), ensure_ascii=True)})\n"
        f"PROMPTS = _json.loads({json.dumps(json.dumps(prompts, ensure_ascii=False), ensure_ascii=True)})\n"
        f"WEB_ASSETS = _json.loads({json.dumps(json.dumps(web_assets, ensure_ascii=False), ensure_ascii=True)})\n"
    )

    # Build self-contained main.py loader (no filesystem dependencies at import time)
    loader_lines = [
        "# Auto-generated single-file bundle by scripts/build_bundle.py. Do not edit directly.",
        "from __future__ import annotations",
        "import sys",
        "import types",
        "",
        f"_PKG = {'tv_board'!r}",
        "if _PKG not in sys.modules:",
        "    _pkg = types.ModuleType(_PKG)",
        "    _pkg.__package__ = _PKG",
        "    _pkg.__path__ = []",
        "    sys.modules[_PKG] = _pkg",
        "else:",
        "    _pkg = sys.modules[_PKG]",
        "",
        "def _load_submodule(name, source_code):",
        "    fullname = _PKG + '.' + name",
        "    mod = types.ModuleType(fullname)",
        "    mod.__package__ = _PKG",
        "    mod.__file__ = '<bundle>/' + name + '.py'",
        "    sys.modules[fullname] = mod",
        "    setattr(_pkg, name, mod)",
        "    exec(compile(source_code, mod.__file__, 'exec'), mod.__dict__)",
        "    return mod",
        "",
        f"_EMBEDDED_SRC = {embedded_literal!r}",
        "_load_submodule('_embedded', _EMBEDDED_SRC)",
    ]

    sources_literal = {name: module_sources[name] for name in MODULE_ORDER}
    loader_lines.append(f"_SOURCES = {sources_literal!r}")
    loader_lines.append("for _name in " + repr(MODULE_ORDER) + ":")
    loader_lines.append("    _load_submodule(_name, _SOURCES[_name])")
    loader_lines.append("")
    loader_lines.append('if __name__ == "__main__":')
    loader_lines.append("    from tv_board.app_main import main as _board_main")
    loader_lines.append("    _board_main()")
    loader_lines.append("")
    main_src = "\n".join(loader_lines)
    compile(main_src, "main.py", "exec")

    yaml_template = (root / "board" / "assets" / "app_template.yaml").read_text(encoding="utf-8")
    if app_id != "tv_ratings":
        yaml_lines = yaml_template.splitlines()
        yaml_lines[0] = f"id: {app_id}"
        yaml_text = "\n".join(yaml_lines) + "\n"
    else:
        yaml_text = yaml_template
    validate_app_yaml(yaml_text, app_id)

    icon_bytes = (root / "board" / "assets" / "icon.png").read_bytes()
    w, h = validate_png(icon_bytes)

    out = Path(out_dir)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    main_path = out / "main.py"
    main_path.write_text(main_src, encoding="utf-8")
    (out / "app.yaml").write_text(yaml_text, encoding="utf-8")
    (out / "icon.png").write_bytes(icon_bytes)

    produced = sorted(p.name for p in out.iterdir() if p.is_file())
    if produced != ["app.yaml", "icon.png", "main.py"]:
        raise BuildError(f"bundle must contain exactly 3 files, got {produced}")

    return {
        "out_dir": str(out),
        "files": produced,
        "main_py_bytes": len(main_src.encode("utf-8")),
        "module_count": len(MODULE_ORDER),
        "web_assets": sorted(web_assets.keys()),
        "prompts": sorted(prompts.keys()),
        "icon_size": [w, h],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build tv_ratings 3-file board bundle")
    parser.add_argument("--out", default=str(ROOT / "dist" / "board_app"), help="output directory (recreated)")
    parser.add_argument("--root", default=str(ROOT), help="project root override (for tests)")
    args = parser.parse_args(argv)
    info = build_bundle(args.out, root=Path(args.root))
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
