from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_all_board_modules_import_on_mac_without_importing_maix():
    """Pure-logic offline guarantee: importing any board.src module never imports maix."""
    code = """
import importlib, sys
names = [
    'config', 'clock', 'ring_pcm', 'http_util', 'acr_client', 'audio_state', 'vlm_client',
    'fusion', 'storage', 'agent_tools', 'audio_capture', 'vision_front', 'contact_sheet',
    'screen_ui', 'app_main',
]
for n in names:
    importlib.import_module('board.src.' + n)
maix_loaded = [m for m in sys.modules if m == 'maix' or m.startswith('maix.')]
assert not maix_loaded, f'maix imported at module import time: {maix_loaded}'
print('ALL_MODULES_MAC_SAFE_NO_MAIX')
"""
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "ALL_MODULES_MAC_SAFE_NO_MAIX" in r.stdout
