#!/usr/bin/env python3
"""Check both directions of fixed BayWatch paths using actual Pod FIB lookups and ICMP replies."""
import argparse
import csv
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

LARGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LARGE))
from experimentSites import INVENTORY, SOURCE, TARGET

# Each site uses the simulation ASN, node, and interface in interfaces.csv.
PAIRS = {
    "ring": (SOURCE, TARGET),
    "heanet": (("873", "e1c2", "pnet3"), ("873", "e205c1", "pnet42")),
    "airtel": (("909", "e20c2", "pnet3"), ("909", "e321c1", "pnet40")),
    "navigata": (("926", "e40c2", "pnet19"), ("926", "p11c1", "pnet36")),
    "inter_as": (("1001", "r13", "net0"), ("889", "r1", "net0")),
}


def verifyReachability(config, kubeconfig, output):
    """Write route and packet evidence for every direction, returning True only if all pass."""
    namespace = yaml.safe_load(config.read_text())["compiler"]["namespace"]
    with INVENTORY.open(newline="") as stream:
        addresses = {(row["scope"], row["node"], row["network"]): row["address"]
                     for row in csv.DictReader(stream)}
    kubectl = ["kubectl", "--kubeconfig", str(kubeconfig), "--request-timeout=20s", "-n", namespace]

    @lru_cache(maxsize=None)
    def locatePod(site):
        """Find the single Ready Pod for site and record its UID along with its name."""
        asn, node, _ = site
        label = f"seedemu.io/asn={asn},seedemu.io/name={node}"
        found = subprocess.check_output([*kubectl, "get", "pod", "-l", label, "-o", "json"], text=True)
        candidates = [p["metadata"] for p in json.loads(found)["items"]
                      if not p["metadata"].get("deletionTimestamp") and any(
                          c["type"] == "Ready" and c["status"] == "True"
                          for c in p["status"].get("conditions", []))]
        if len(candidates) != 1:
            raise ValueError(f"Expected one Ready Pod for {site}, found {len(candidates)}")
        return candidates[0]["name"], candidates[0]["uid"]

    checks = []
    for name, (a, b) in PAIRS.items():
        for src, dst in [(a, b), (b, a)]:
            source, target = addresses[src], addresses[dst]
            try:
                pod, uid = locatePod(src)
            except (ValueError, subprocess.CalledProcessError) as error:
                checks.append(dict(pair=name, source=src, target=dst, source_ip=source,
                                   target_ip=target, passed=False, error=str(error)))
                print(f"{name} {source} -> {target}: {error}", flush=True)
                continue
            cmd = [*kubectl, "exec", pod, "--"]
            lookup = subprocess.run([*cmd, "ip", "-j", "-4", "route", "get", target, "from", source],
                                    capture_output=True, text=True)
            route = json.loads(lookup.stdout) if lookup.returncode == 0 else []
            valid = len(route) == 1 and (*src[:2], route[0].get("dev")) in addresses
            row = dict(pair=name, source=src, target=dst, source_ip=source, target_ip=target,
                       pod=pod, uid=uid, route=route, lookup_error=lookup.stderr, passed=False)
            if valid:
                ping = subprocess.run([*cmd, "env", "LC_ALL=C", "ping", "-n", "-I", source,
                                       "-c", "3", "-W", "2", target], capture_output=True, text=True)
                row.update(ping=ping.stdout, ping_error=ping.stderr, passed=ping.returncode == 0 and
                           bool(re.search(r"3 packets transmitted, 3 (?:packets )?received", ping.stdout)))
            checks.append(row)
            print(f"{name} {source} -> {target}: {'PASS' if row['passed'] else 'FAIL'}", flush=True)
    passed = len(checks) == 2 * len(PAIRS) and all(row["passed"] for row in checks)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(),
                                      namespace=namespace, passed=passed, directions=checks), indent=2) + "\n")
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sys.exit(0 if verifyReachability(args.config, args.kubeconfig, args.output) else 1)
