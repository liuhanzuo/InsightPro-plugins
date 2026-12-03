"""Run InsightPro Core CLI via `python3 -m insightpro_core`."""
import sys

from .cli import main

if __name__ == '__main__':
    sys.exit(main())
