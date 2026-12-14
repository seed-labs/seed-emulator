#!/usr/bin/env python3
"""Collect paired live snapshots in the deployed T03 mini network into a new result directory.

Changes only the ingress route for the controlled branch withdrawal and restores it on exit.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import gzip
import json
from pathlib import Path
import random
import subprocess
import sys

MINI = Path(__file__).resolve().parents[1]
CODE = MINI.parent / "code"
sys.path.insert(0, str(CODE))
sys.path.insert(0, str(MINI))
from estimateBudget import monitorSnapshot
from probeSession import openProbeSession
from tc_baywatch import readFib

PARENT = "198.18.30.254"
MAJOR = "198.18.31.20"
MINOR = "198.18.32.20"
SCHEDULE = [
    ("initial", "restore"), ("stable-1", None), ("stable-2", None),
    ("withdraw", "withdraw"), ("steady-single", None),
    ("restore", "restore"), ("steady-restored", None),
]


def getWeights(route):
    """Extract actual gateway weights for a single route from iproute2 JSON."""
    if "gateway" in route:
        return {route["gateway"]: 1}
    return {hop["gateway"]: hop["weight"] for hop in route["nexthops"]}


def openProbe():
    """Open the two-TTL worker on the mini diamond's source host."""
    return openProbeSession(["docker", "exec", "-i", "t03-baywatch-source"],
                            "198.18.30.10", "198.18.35.10")


def verifyFlowHash(probe):
    """Check path diversity and repeatability using separate control traffic before the trial."""
    hash_config = subprocess.check_output(
        ["docker", "exec", "t03-baywatch-ingress", "sysctl", "-n",
         "net.ipv4.fib_multipath_hash_policy", "net.ipv4.fib_multipath_hash_fields"],
        text=True).split()
    if hash_config != ["3", "55"]:
        raise RuntimeError(f"Unexpected IPv4 flow hash policy and fields: {hash_config}")
    ports = random.Random(390).sample(range(40000, 60000), 64)
    first = probe(ports)
    second = probe(ports[::-1])
    first_paths = [[hop["ip"] for hop in row["hops"]] for row in first]
    second_paths = [[hop["ip"] for hop in row["hops"]] for row in reversed(second)]
    if first_paths != second_paths or set(map(tuple, first_paths)) != {(PARENT, MAJOR), (PARENT, MINOR)}:
        raise RuntimeError("Calibration requires repeatable five-tuple paths across both branches")
    return {"policy": 3, "fields": 55, "ports": ports, "passes": [first, second],
            "kernel": subprocess.check_output(["docker", "exec", "t03-baywatch-source",
                                               "uname", "-r"], text=True).strip()}


def collectSeries(out, repetitions, pilot):
    """Run repetitions with the given cold-start pilot size and save all observations under out."""
    dual = {MAJOR: 3, MINOR: 1}
    if getWeights(readFib("show")) != dual:
        raise RuntimeError("Start the experiment with the documented 3:1 ingress route")
    out.mkdir(parents=True, exist_ok=False)
    audit = []
    try:
        with openProbe() as probe:
            calibration = verifyFlowHash(probe)
            (out / "calibration.json").write_text(json.dumps(calibration, separators=(",", ":")) + "\n")
            for trial in range(1, repetitions + 1):
                previous = None
                snapshots = []
                for index, (phase, action) in enumerate(SCHEDULE):
                    fib = readFib(action or "show")
                    weights = dual if index not in (3, 4) else {MAJOR: 1}
                    if getWeights(fib) != weights:
                        raise RuntimeError(f"Unexpected FIB for {phase}: {fib}")
                    if trial == 1 and phase in ("initial", "withdraw", "restore"):
                        audit_ports = random.Random(700 + index).sample(range(40000, 60000), 256)
                        audit.append({"phase": phase, "fib": fib, "records": probe(audit_ports)})
                    ports = random.Random(1000 * trial + index).sample(range(12000, 39000), 256)
                    modes = ["cold", "history"]
                    if (trial + index) % 2:
                        modes.reverse()
                    results = {}
                    for method in modes:
                        raw = []
                        def measure(batch):
                            """Record all attempted packets and pass only paired IP replies to the estimator."""
                            records = probe(batch)
                            raw.extend(records)
                            return [[h["ip"] for h in r["hops"]] for r in records]
                        result = monitorSnapshot(measure, ports, previous if method == "history" else None,
                                                 pilot=pilot)
                        if method == "history":
                            previous = result
                        results[method] = {"snapshot": result, "packets": raw}
                    if getWeights(readFib("show")) != weights:
                        raise RuntimeError("Ingress route changed during paired measurement")
                    snapshots.append({"index": index, "phase": phase, "fib": fib, "order": modes,
                                      "finished_utc": datetime.now(timezone.utc).isoformat(),
                                      "methods": results})
                with gzip.open(out / f"trial-{trial:02d}.json.gz", "wt") as handle:
                    json.dump({"trial": trial, "snapshots": snapshots}, handle, separators=(",", ":"))
                if trial == 1:
                    (out / "audit.json").write_text(json.dumps(audit, separators=(",", ":")) + "\n")
                print(f"Saved paired trial {trial}/{repetitions}", flush=True)
    finally:
        if getWeights(readFib("restore")) != dual:
            raise RuntimeError("Failed to restore the initial ECMP route")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repetitions", type=int, default=10)
    parser.add_argument("--pilot", type=int, choices=(6, 24), default=24,
                        help="Initial random flows per cold-start snapshot (default: 24)")
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("repetitions must be positive")
    with (MINI / "output" / ".monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        collectSeries(args.output, args.repetitions, args.pilot)
