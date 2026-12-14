#!/usr/bin/env python3
"""Measure endpoint placement on the equal-cost forwarding plane with paired UDP TTL probes."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
import json
from pathlib import Path
import random
import sys

from plotGlobalA import buildGraph, edge, loopbacks, supported
from planGlobalA import readJson, saveJson
from selectGc0Endpoints import write_rows

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "code"))
from probeSession import openProbeSession


def run_probes(directory, kubeconfig, parallel, flows, round_no, port_offset=0):
    plan = readJson(directory / "plan.json.gz")
    gates = json.loads((directory / "pair-reachability.json").read_text())
    pairs = plan["pairs"]
    endpoints = {
        (p[a], p[b]) for p in pairs for a, b in (("source_ip", "target_ip"), ("target_ip", "source_ip"))
    }
    if {(r["source"], r["target"]) for r in gates if r["pass_gate"]} != endpoints:
        raise ValueError("Endpoint reachability gate incomplete")
    if round_no > 0:
        pids = set(json.loads((directory / f"retry-{round_no}.json").read_text()))
        pairs = [p for p in pairs if p["id"] in pids]
    pods = {
        f"{a}/{n}": pod
        for line in (directory / "pods.txt").read_text().splitlines()
        for a, n, host, pod, ready in [line.split()]
        if ready == "True"
    }
    dest = directory / "pilot"
    dest.mkdir(exist_ok=True)
    command = [
        "kubectl",
        "--kubeconfig",
        str(kubeconfig),
        "-n",
        "seedemu-t03-baywatch-topozoo",
        "exec",
        "-i",
    ]

    def run(p):
        path = dest / f'{p["id"]:04d}-{round_no}.json.gz'
        seed = 560000 + 10000 * round_no + p["id"] + 31 * port_offset
        start_port = 34000 + port_offset + round_no * 5000
        if not 1024 <= start_port <= 65536 - 5000:
            raise ValueError("Pilot port range outside UDP domain")
        ports = random.Random(seed).sample(range(start_port, start_port + 5000), flows)
        if path.exists():
            data = readJson(path)
            if (data["ports"], data["source"], data["target"]) != (ports, p["source_ip"], p["target_ip"]):
                raise ValueError(f"Different existing capture {path}")
            return
        requests = [[port, ttl] for port in ports for ttl in range(2, p["hops"][1] + 1)]
        records = []
        with openProbeSession(
            [*command, pods[p["source"]], "--"], p["source_ip"], p["target_ip"], scheduled=True
        ) as send:
            for i in range(0, len(requests), 128):
                records.extend(send(requests[i : i + 128]))
        saveJson(
            path,
            dict(
                pair=p["id"],
                source=p["source_ip"],
                target=p["target_ip"],
                round=round_no,
                flows=flows,
                ports=ports,
                seed=seed,
                responses=records,
            ),
        )

    with ThreadPoolExecutor(parallel) as pool:
        for i, _ in enumerate(pool.map(run, pairs), 1):
            if i % 200 == 0:
                print("Measured", i, "of", len(pairs), flush=True)
    print("Completed", len(pairs), "pairs, pass", round_no, flush=True)


def report(directory, manifest, last_round):
    plan = readJson(directory / "plan.json.gz")
    pairs = plan["pairs"]
    _, addresses, _ = buildGraph()
    addresses.update(loopbacks(manifest))
    for p in pairs:
        addresses.update({p["source_ip"]: p["source"], p["target_ip"]: p["sink"]})
    routes = {
        (n, addr): (opts, main) for n, s in plan["routes"].items() for addr, opts, main in s["forward"]
    }
    nodes = set()
    links = set()
    theory_nodes = set()
    theory_edges = set()
    support = {}
    seen = defaultdict(set)
    counts = Counter()
    pair_stats = []
    schedules = [{p["id"] for p in pairs}]
    schedules.extend(
        set(json.loads((directory / f"retry-{r}.json").read_text())) for r in range(1, last_round + 1)
    )
    for p in pairs:
        pid = p["id"]
        pn, pe = supported(plan, p, 0, addresses, routes)
        theory_nodes.update(pn)
        theory_edges.update(pe)
        support[pid] = pn | pe
        pnodes = set()
        pedges = set()
        sent = 0
        for r in range(last_round + 1):
            path = directory / "pilot" / f"{pid:04d}-{r}.json.gz"
            if pid not in schedules[r]:
                continue
            trial = readJson(path)
            if (trial["source"], trial["target"], trial["pair"], trial["round"]) != (
                p["source_ip"],
                p["target_ip"],
                pid,
                r,
            ):
                raise ValueError(f"Capture identity mismatch {path}")
            if len(trial["ports"]) != trial["flows"] or len(set(trial["ports"])) != trial["flows"]:
                raise ValueError(f"Source port sample mismatch {path}")
            samples = trial["responses"]
            if [(v["port"], v["ttl"]) for v in samples] != [
                (port, ttl) for port in trial["ports"] for ttl in range(2, p["hops"][1] + 1)
            ]:
                raise ValueError(f"Probe evidence incomplete {path}")
            sent += len(samples)
            same_flow = defaultdict(dict)
            for obs in samples:
                counts[obs["status"]] += 1
                if obs["status"] == "ttl-exceeded":
                    ip = obs["ip"]
                elif obs["status"] == "icmp-2-3-3" and obs["sender"] == p["target_ip"]:
                    ip = obs["sender"]
                else:
                    continue
                n = addresses[ip]
                if n not in pn:
                    raise ValueError(f"Unexpected router {n} in {path}")
                pnodes.add(n)
                same_flow[obs["port"]][obs["ttl"]] = n
            for flow in same_flow.values():
                for ttl, a in flow.items():
                    b = flow.get(ttl + 1)
                    if b is not None and b != a:
                        e = edge(a, b)
                        if e in pe:
                            pedges.add(e)
                        else:
                            counts["off_path_adjacent_candidates"] += 1
        nodes.update(pnodes)
        links.update(pedges)
        for obj in pnodes | pedges:
            seen[obj].add(pid)
        pair_stats.append(
            dict(
                pair=pid,
                probes=sent,
                expected_nodes=len(pn),
                observed_nodes=len(pnodes),
                expected_edges=len(pe),
                observed_edges=len(pedges),
            )
        )
    missing = (theory_nodes - nodes) | (theory_edges - links)
    retry = sorted(pid for pid, scope in support.items() if scope & missing)
    (directory / f"retry-{last_round+1}.json").write_text(json.dumps(retry))
    with (directory / "inventory.csv").open() as fp:
        inventory = list(csv.DictReader(fp))
    for row in inventory:
        obj = row["item"] if row["kind"] == "node" else tuple(row["item"].split())
        if bool(int(row["selected_observable"])) != (obj in theory_nodes or obj in theory_edges):
            raise ValueError("Selected truth differs from forwarding plan")
        row["observed_pairs"] = len(seen[obj])
    write_rows(directory / "measured-inventory.csv", inventory[0].keys(), inventory)
    write_rows(directory / "measured-pairs.csv", pair_stats[0].keys(), pair_stats)
    result = dict(
        pass_index=last_round,
        nodes=len(nodes),
        edges=len(links),
        theory_nodes=len(theory_nodes),
        theory_edges=len(theory_edges),
        probes=sum(row["probes"] for row in pair_stats),
        statuses=dict(counts),
        pairs=len(pairs),
        missing_observable_nodes=len(theory_nodes - nodes),
        missing_observable_edges=len(theory_edges - links),
        pairs_with_unseen_items=len(retry),
    )
    write_rows(directory / f"measured-inventory-{last_round}.csv", inventory[0].keys(), inventory)
    (directory / f"measured-{last_round}.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "report"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--kubeconfig", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--parallel", type=int, default=24)
    parser.add_argument("--flows", type=int, default=32)
    parser.add_argument("--round", type=int, default=0)
    parser.add_argument("--port-offset", type=int, default=0)
    args = parser.parse_args()
    if args.action == "probe":
        run_probes(args.directory, args.kubeconfig, args.parallel, args.flows, args.round, args.port_offset)
    else:
        report(args.directory, args.manifest, args.round)
