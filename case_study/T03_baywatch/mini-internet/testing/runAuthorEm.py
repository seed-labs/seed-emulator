#!/usr/bin/env python3
"""Fit the pinned BayWatch EM routine to local two-TTL audit records.

Run on the host with NumPy and the bundled upstream files. Read the audit and the
upstream Python source, verify the source digest, and write one offline JSON
report. No network probes or database access are involved.
"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "code"))
from authorEm import UPSTREAM, writeReport


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", default=UPSTREAM, type=Path, help="Root of the pinned BayWatch checkout")
    parser.add_argument("--audit", required=True, type=Path, help="List of phase/records batches")
    parser.add_argument("--output", required=True, type=Path, help="Destination for transition estimates")
    args = parser.parse_args()
    writeReport(args.upstream, args.audit, args.output)
