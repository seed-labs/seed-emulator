#!/usr/bin/env python3
"""Forward the original topology compilation command, keeping its local output default."""
from pathlib import Path
import runpy
import sys

if __name__ == "__main__":
    variant = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(variant.parent))
    sys.argv[1:1] = ["--output", str(variant / "output")]
    runpy.run_path(str(variant.parent / "large-internet.py"), run_name="__main__")
