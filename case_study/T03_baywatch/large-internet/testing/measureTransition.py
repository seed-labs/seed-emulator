#!/usr/bin/env python3
"""Measure a two-TTL transition on the running 100-AS backbone and fit the bundled EM function."""
import argparse
import json
from pathlib import Path
import random
import subprocess
import sys

LARGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LARGE))
sys.path.insert(0, str(LARGE.parent / "code"))
from authorEm import UPSTREAM, writeReport
from experimentSites import SOURCE, TARGET, readEndpointAddresses, sourceCommand
from probeSession import openProbeSession


def measureTransition(config, kubeconfig, directory, flows, seed):
    """Write the FIB lookup, independent flow sample and EM fit to a new directory."""
    if directory.exists():
        raise FileExistsError(f"Choose a new result directory: {directory}")
    source, target = readEndpointAddresses()
    command = sourceCommand(config, kubeconfig, stdin=True)
    routes = json.loads(subprocess.check_output(
        [*command, "ip", "-j", "route", "get", target, "from", source], text=True))
    if len(routes) != 1 or routes[0].get("dev") != SOURCE[2]:
        raise ValueError(f"Expected the experiment route via {SOURCE[2]}, got {routes}")
    ports = random.Random(seed).sample(range(40000, 60000), flows)
    with openProbeSession(command, source, target) as probe:
        records = probe(ports)
    directory.mkdir(parents=True, exist_ok=False)
    audit = directory / "audit.json"
    phase = {"phase": "baseline", "source_site": SOURCE, "source_ip": source,
             "target_site": TARGET, "target_ip": target, "route": routes[0], "seed": seed,
             "records": records}
    audit.write_text(json.dumps([phase], indent=2) + "\n")
    writeReport(UPSTREAM, audit, directory / "author-em.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--kubeconfig", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    parser.add_argument("--flows", type=int, default=24)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if not 1 <= args.flows <= 20000:
        parser.error("--flows must be between 1 and 20000")
    measureTransition(args.config, args.kubeconfig, args.directory, args.flows, args.seed)
