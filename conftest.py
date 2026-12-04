"""Pytest bootstrap: make the ``src/`` layout importable without PYTHONPATH.

The project is a zero-dependency stdlib package shipped under ``src/`` and is
also installed editable by ``scripts/solo-dev.sh`` into ``.venv``. This
conftest keeps plain ``pytest`` invocations (system interpreter or CI) working
when the editable install / PYTHONPATH are not present.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
