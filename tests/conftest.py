import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from board.src.config import load_default_settings  # noqa: E402


@pytest.fixture()
def settings() -> dict:
    return load_default_settings()
