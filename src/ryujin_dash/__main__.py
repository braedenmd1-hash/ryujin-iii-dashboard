"""Module entry point: C:\\Python314\\python.exe -m ryujin_dash"""

from __future__ import annotations

import sys

from ryujin_dash.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
