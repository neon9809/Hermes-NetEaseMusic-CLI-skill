#!/usr/bin/env python3
"""Launcher for ncm-web (the code lives in the ncm_web/ package next to this file's parent)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ncm_web.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
