"""Module entry point: python -m ryujin_dash"""

from __future__ import annotations

import sys

from ryujin_dash.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
