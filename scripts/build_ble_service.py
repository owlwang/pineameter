#!/usr/bin/env python3
"""Build standalone single-file BLE maintenance daemon for MaixCAM2 boards.

Bundles board/src/ble_gatt.py, power_monitor.py and ble_maintenance.py into one self-contained
`ble_maintaind.py` that runs on the board with stdlib Python + BlueZ (no python-dbus needed) and
does NOT require the measurement app to be running.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_bundle import find_forbidden_secrets  # noqa: E402

BLE_MODULE_ORDER = ["ble_gatt", "power_monitor", "ble_maintenance"]


def build_ble_service(out_path: str | Path, root: Path = ROOT) -> dict:
    src_dir = Path(root) / "board" / "src"
    module_sources = {}
    combined = ""
    for name in BLE_MODULE_ORDER:
        src = (src_dir / f"{name}.py").read_text(encoding="utf-8")
        compile(src, f"ble_bundle/{name}.py", "exec")
        module_sources[name] = src
        combined += src + "\n"

    hits = find_forbidden_secrets(combined)
    if hits:
        raise RuntimeError(f"BLE bundle contains forbidden secret patterns: {hits}")

    loader_lines = [
        "# Auto-generated standalone BLE maintenance daemon by scripts/build_ble_service.py. Do not edit.",
        "from __future__ import annotations",
        "import sys",
        "import types",
        "",
        "_PKG = 'pinea_ble_maint'",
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
        "    mod.__file__ = '<ble-bundle>/' + name + '.py'",
        "    sys.modules[fullname] = mod",
        "    setattr(_pkg, name, mod)",
        "    exec(compile(source_code, mod.__file__, 'exec'), mod.__dict__)",
        "    return mod",
        "",
        f"_SOURCES = {module_sources!r}",
        "for _name in " + repr(BLE_MODULE_ORDER) + ":",
        "    _load_submodule(_name, _SOURCES[_name])",
        "",
        'if __name__ == "__main__":',
        "    from pinea_ble_maint.ble_maintenance import main_cli",
        "    raise SystemExit(main_cli())",
        "",
    ]
    main_src = "\n".join(loader_lines)
    compile(main_src, "ble_maintaind.py", "exec")

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(main_src, encoding="utf-8")
    raw = main_src.encode("utf-8")
    return {
        "path": str(out),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "modules": list(BLE_MODULE_ORDER),
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default=str(ROOT / "dist" / "ble_maintaind.py"))
    args = p.parse_args()
    info = build_ble_service(args.out)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
