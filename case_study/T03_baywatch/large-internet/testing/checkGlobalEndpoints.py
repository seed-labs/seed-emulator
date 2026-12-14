#!/usr/bin/env python3
"""Check both directions of each configured global A endpoint pair."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path
import subprocess


def check_endpoints(directory, kubeconfig, parallel=8):
    with gzip.open(directory / "plan.json.gz", "rt") as fp:
        plan = json.load(fp)
    pods = {}
    for line in (directory / "pods.txt").read_text().splitlines():
        asn, router, _, pod, ready = line.split()
        if ready == "True":
            pods[f"{asn}/{router}"] = pod
    checks = [
        (p["id"], pods[p[node]], p[src], p[dst])
        for p in plan["pairs"]
        for node, src, dst in (("source", "source_ip", "target_ip"), ("sink", "target_ip", "source_ip"))
    ]

    def ping(args):
        pair, pod, source, target = args
        command = [
            "kubectl",
            "--kubeconfig",
            str(kubeconfig),
            "-n",
            "seedemu-t03-baywatch-topozoo",
            "exec",
            pod,
            "--",
            "ping",
            "-n",
            "-I",
            source,
            "-c",
            "2",
            "-i",
            "0.15",
            "-W",
            "2",
            target,
        ]
        result = subprocess.run(command, text=True, capture_output=True, timeout=30)
        return dict(
            pair=pair,
            pod=pod,
            source=source,
            target=target,
            pass_gate=result.returncode == 0 and "2 received" in result.stdout,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    with ThreadPoolExecutor(parallel) as pool:
        rows = list(pool.map(ping, checks))
    (directory / "pair-reachability.json").write_text(json.dumps(rows, indent=2))
    print(f'{sum(r["pass_gate"] for r in rows)}/{len(rows)} directions reachable', flush=True)
    return all(r["pass_gate"] for r in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--parallel", type=int, default=8)
    args = parser.parse_args()
    raise SystemExit(0 if check_endpoints(args.directory, args.kubeconfig, args.parallel) else 1)
