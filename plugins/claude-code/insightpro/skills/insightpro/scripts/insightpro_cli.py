#!/usr/bin/env python3
"""Standalone executable entry point for the InsightPro Core CLI (Python 3.9+ stdlib only)."""
from pathlib import Path
import sys

HERE = Path(__file__).resolve()
for candidate in (HERE.parent, HERE.parent.parent):
    if (candidate / 'insightpro_core').is_dir() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))
        break

from insightpro_core.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
