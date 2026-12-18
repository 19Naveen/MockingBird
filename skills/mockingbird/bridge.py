#!/usr/bin/env python3
"""Entry point for mockingbird. The implementation lives in src/mockingbird/."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Installed: src/ sits beside this file. Source checkout: this file lives in skills/mockingbird/, src/ is at the root.
sys.path.insert(0, str(next(p for p in (HERE / "src", HERE.parents[1] / "src") if p.is_dir())))
from mockingbird.cli import main

if __name__ == "__main__":
    sys.exit(main())
