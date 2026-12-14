#!/usr/bin/env python3
"""Evaluate whole-topology edge monitoring in the live six-node SEED Compose case.

Use host Python via sudo nsenter on this case's containers. Temporarily toggle
the dedicated ix32 link; restore original forwarding. Save raw ingress, sends,
controller decisions and independent FIB reads into a new local directory.
"""
import argparse
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import gzip
import ipaddress
import json
from pathlib import Path
import random
import secrets
import subprocess
import time

from collectSnapshots import MAJOR, MINOR, SCHEDULE, getWeights
from tc_baywatch import readFib, setTopology
from probeTopologyEdges import ADDRESSES, TTL

HERE = Path(__file__).resolve().parent
NODES = tuple(ADDRESSES)
ROUTERS = {"ingress", "major", "minor", "merge"}


@contextmanager
def openWorkers(tag):
    """Enter six verified case containers' network namespaces using host Python."""
    with ExitStack() as stack:
        procs = {}
        for name in NODES:
            container = json.loads(
                subprocess.check_output(["docker", "inspect", "t03-baywatch-" + name])
            )[0]
            if container["Config"]["Labels"]["com.docker.compose.project"] != "t03-baywatch-mini":
                raise ValueError(f"Unexpected case owner: {name}")
            proc = subprocess.Popen(
                [
                    "sudo",
                    "-n",
                    "nsenter",
                    "-t",
                    str(container["State"]["Pid"]),
                    "-n",
                    "/usr/bin/python3",
                    "-u",
                    str(HERE / "probeTopologyEdges.py"),
                    name,
                    tag,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            stack.enter_context(proc)
            stack.callback(proc.stdin.close)
            if json.loads(proc.stdout.readline())["node"] != name:
                raise ValueError("Unexpected worker response")
            procs[name] = proc
        yield procs


def dispatch(workers, command, arguments=None):
    """Send a command to all workers before awaiting any responses."""
    for node, proc in workers.items():
        proc.stdin.write(
            json.dumps([command, arguments.get(node, []) if arguments else None]) + "\n"
        )
        proc.stdin.flush()
    return {name: json.loads(proc.stdout.readline()) for name, proc in workers.items()}


def getTruth(state):
    """Enumerate all terminating routes between owned addresses using actual forwarding tables."""
    owners, active, routes = {}, {}, {}
    for node, entry in state.items():
        active[node] = {it["ifname"] for it in entry["addresses"] if "UP" in it["flags"]}
        for it in entry["addresses"]:
            if it["ifname"] == "lo" or it["ifname"] not in active[node]:
                continue
            for ip in it["addr_info"]:
                if ip["local"] in owners:
                    raise ValueError(f"Duplicate address {ip['local']}")
                owners[ip["local"]] = node
        routes[node] = sorted(
            [
                (ipaddress.ip_network("0.0.0.0/0" if r["dst"] == "default" else r["dst"]), r)
                for r in entry["routes"]
            ],
            key=lambda item: -item[0].prefixlen,
        )

    def paths(node, dest, visited):
        """Walk enabled next hops terminating at dest, with cycle detection."""
        if node == dest:
            return [visited + (node,)]
        if node in visited:
            return []
        ip = ipaddress.ip_address(ADDRESSES[dest])
        for prefix, route in routes[node]:
            if ip not in prefix:
                continue
            available = []
            for hop in route.get("nexthops", [route]):
                if hop.get("dev") not in active[node] or "linkdown" in hop.get("flags", []):
                    continue
                candidate = owners.get(hop.get("gateway", str(ip)))
                if candidate is not None:
                    available.extend(paths(candidate, dest, visited + (node,)))
            return available
        return []

    return {
        (a, b): alternatives
        for a in NODES
        for b in NODES
        if a != b and (alternatives := paths(a, b, ()))
    }


def pathEdges(path, node_set=ROUTERS):
    """Get edges of a trace whose two endpoints are in the scoring scope."""
    return {(a, b) for a, b in zip(path, path[1:]) if a in node_set and b in node_set}


def chooseWitnesses(previous, node_set):
    """Greedily cover prior observed router edges using only previously delivered flows."""
    support = {flow: pathEdges(path, node_set) for flow, path in previous.items() if path}
    remaining = set().union(*support.values())
    selected = []
    while remaining:
        flow = max(sorted(support), key=lambda key: len(remaining & support[key]))
        remaining -= support[flow]
        selected.append(flow)
    return selected


def measureBatch(workers, flows, records, next_id):
    """Send one tagged packet per tuple and reconstruct sequence from raw per-node ingress."""
    jobs, by_id = defaultdict(list), {}
    for src, dst, port in flows:
        number = next_id[0]
        next_id[0] += 1
        jobs[src].append([number, dst, port])
        by_id[number] = (src, dst, port)
    status = {i: code for rows in dispatch(workers, "send", jobs).values() for i, code in rows}
    if set(status) != set(by_id):
        raise ValueError("Incomplete sender accounting")
    time.sleep(0.10)
    hits = defaultdict(list)
    for node, events in dispatch(workers, "drain").items():
        for number, ttl, interface, src_ip, dst_ip, port in events:
            src, dst, expected = by_id[number]
            if (src_ip, dst_ip, port) != (ADDRESSES[src], ADDRESSES[dst], expected):
                raise ValueError("Packet identity mismatch")
            hits[number].append([ttl, node, interface])
    for number, flow in by_id.items():
        src, dst, port = flow
        ingress = sorted(hits[number], reverse=True)
        ttls = [r[0] for r in ingress]
        chain = [src] + [r[1] for r in ingress]
        complete = (
            not status[number]
            and chain[-1] == dst
            and ttls == list(range(TTL, TTL - len(ttls), -1))
        )
        records[flow] = {
            "id": number,
            "flow": list(flow),
            "send_errno": status[number],
            "ingress": ingress,
            "path": chain if complete else [],
        }


def monitorEdges(workers, candidates, previous, next_id, node_set):
    """Probe a cold sweep or historical representatives plus one fresh candidate per source."""
    records = {}
    reason = "cold"
    if previous is not None:
        witnesses = chooseWitnesses(previous, node_set)
        sample = list(witnesses)
        for src in NODES:
            fresh = next(
                (flow for flow in candidates if flow[0] == src and flow not in sample), None
            )
            if fresh:
                sample.append(fresh)
        measureBatch(workers, sample, records, next_id)
        old_edges = set().union(*(pathEdges(p, node_set) for p in previous.values() if p))
        current = set().union(*(pathEdges(row["path"], node_set) for row in records.values()))
        reason = "stable"
        if any(records[flow]["path"] != previous[flow] for flow in witnesses):
            reason = "witness_changed"
        elif current - old_edges:
            reason = "new_edge"
    if reason != "stable":
        remaining = [flow for flow in candidates if flow not in records]
        if remaining:
            measureBatch(workers, remaining, records, next_id)
    return {"decision": reason, "packets": list(records.values())}, {
        flow: row["path"] for flow, row in records.items() if row["path"]
    }


def scoreMethod(observation, truth):
    """Verify raw arrival sequences against the independent FIB; count edges and actual sends."""
    edges, all_edges = set(), set()
    positive = set().union(*(pathEdges(p) for paths in truth.values() for p in paths))
    physical = set().union(*(set(zip(p, p[1:])) for paths in truth.values() for p in paths))
    sent = 0
    incomplete = 0
    for row in observation["packets"]:
        a, b, _ = row["flow"]
        sent += row["send_errno"] == 0
        ingress = sorted(row["ingress"], reverse=True)
        chain = (a, *(hit[1] for hit in ingress))
        ttls = [hit[0] for hit in ingress]
        complete = (
            not row["send_errno"]
            and chain[-1] == b
            and ttls == list(range(TTL, TTL - len(ttls), -1))
        )
        path = chain if complete else ()
        if path != tuple(row["path"]):
            raise ValueError("Invalid reported path relative to packet ingress")
        if path:
            if path not in truth.get((a, b), []):
                raise ValueError(f"Observed path inconsistent with independent FIB: {path}")
            edges.update(pathEdges(path))
            all_edges.update(zip(path, path[1:]))
        else:
            incomplete += 1
    return {
        "sent": sent,
        "attempted": len(observation["packets"]),
        "seen": sorted(edges),
        "active": sorted(positive),
        "seen_including_hosts": sorted(all_edges),
        "active_including_hosts": sorted(physical),
        "incomplete": incomplete,
    }


def runExperiment(output, repeats, seed, edge_scope):
    """Run independent paired trials, splitting each common initial training snapshot from evaluation."""
    node_set = set(NODES) if edge_scope == "all" else ROUTERS
    output.mkdir(exist_ok=False, parents=True)
    tag = secrets.token_hex(16)
    next_id = [1]
    if getWeights(readFib("show")) != {MAJOR: 3, MINOR: 1}:
        raise ValueError("Expected initial dual-branch state")
    with openWorkers(tag) as workers:
        before = dispatch(workers, "state")
        initial_truth = getTruth(before)
        pairs = sorted(initial_truth)
        if len(set().union(*(pathEdges(p) for alt in initial_truth.values() for p in alt))) != 8:
            raise ValueError("Fixed endpoints must cover all eight router adjacencies")
        metadata = {
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "tag": tag,
            "repeats": repeats,
            "seed": seed,
            "edge_scope": edge_scope,
            "addresses": ADDRESSES,
            "routers": sorted(ROUTERS),
            "candidate_pairs": pairs,
            "before": before,
        }
        (output / "run.json").write_text(json.dumps(metadata, indent=2) + "\n")
        try:
            for trial in range(repeats):
                history = None
                rows = []
                for idx, (phase, action) in enumerate(SCHEDULE):
                    if action:
                        setTopology(action == "restore")
                    state = dispatch(workers, "state")
                    truth = getTruth(state)
                    rng = random.Random(seed + 8963 * trial + 157 * idx)
                    ports = rng.sample(range(40000, 49000), len(pairs))
                    candidates = [(a, b, port) for (a, b), port in zip(pairs, ports)]
                    rng.shuffle(candidates)
                    row = {"phase": phase, "state": state, "candidates": candidates, "methods": {}}
                    modes = (
                        ["cold"]
                        if not idx
                        else (
                            ["cold", "history"] if (idx + trial) % 2 == 0 else ["history", "cold"]
                        )
                    )
                    for mode in modes:
                        result, observed = monitorEdges(
                            workers,
                            candidates,
                            history if mode == "history" else None,
                            next_id,
                            node_set,
                        )
                        result["score"] = scoreMethod(result, truth)
                        row["methods"][mode] = result
                        if idx == 0 or mode == "history":
                            history = observed
                    rows.append(row)
                with gzip.open(output / f"trial-{trial+1:02}.json.gz", "wt") as f:
                    json.dump(rows, f, separators=(",", ":"))
                print(f"Completed mini trial {trial+1}/{repeats}", flush=True)
        finally:
            setTopology(True)
        metadata["after"] = dispatch(workers, "state")
        if getTruth(metadata["after"]) != initial_truth:
            raise ValueError("Restoration changed the original forwarding topology")
        metadata["capture_drops"] = dispatch(workers, "drops")
        if any(metadata["capture_drops"].values()):
            raise ValueError("Capture socket dropped packets")
        metadata["finished_utc"] = datetime.now(timezone.utc).isoformat()
        (output / "run.json").write_text(json.dumps(metadata, indent=2) + "\n")


def summarize(output):
    """Recheck stored traces and forwarding truth, then pool per-snapshot edge counts/packets."""
    metadata = json.loads((output / "run.json").read_text())
    edge_scope = metadata.get("edge_scope", "routers")
    active = "active_including_hosts" if edge_scope == "all" else "active"
    seen = "seen_including_hosts" if edge_scope == "all" else "seen"
    totals = {}
    phases = {}
    for f in sorted(output.glob("trial-*.json.gz")):
        with gzip.open(f, "rt") as reader:
            rows = json.load(reader)
        if [r["phase"] for r in rows] != [p for p, _ in SCHEDULE]:
            raise ValueError("Incomplete trial schedule")
        for idx, row in enumerate(rows):
            phase = row["phase"]
            for method, obs in row["methods"].items():
                score = scoreMethod(obs, getTruth(row["state"]))
                if json.loads(json.dumps(score)) != obs["score"]:
                    raise ValueError("Offline scoring disagrees with live results")
                keys = (
                    ("seed",)
                    if not idx
                    else (
                        "evaluation",
                        phase,
                        "changed" if phase in {"withdraw", "restore"} else "stable",
                    )
                )
                for key in keys:
                    group = (
                        totals if key in {"seed", "evaluation", "stable", "changed"} else phases
                    )
                    result = group.setdefault(key, {}).setdefault(method, defaultdict(int))
                    result["snapshots"] += 1
                    result["reference_edges"] += len(score[active])
                    result["observed_edges"] += len(score[seen])
                    result["all_node_reference_edges"] += len(score["active_including_hosts"])
                    result["all_node_observed_edges"] += len(score["seen_including_hosts"])
                    for name in ("attempted", "sent", "incomplete"):
                        result[name] += score[name]
                    result["complete_topologies"] += score[seen] == score[active]
    if totals["seed"]["cold"]["snapshots"] != metadata["repeats"]:
        raise ValueError("Missing trials")
    out = {
        "reference": "Union of directed router-router adjacencies on complete native FIB paths for six fixed addresses. "
        "Each edge counts once per snapshot. A probe is one actual marked UDP send.",
        "all_node_metric": "Same directed-edge union including host-access links.",
        "totals": totals,
        "phases": phases,
    }
    if edge_scope == "all":
        out["reference"] = (
            "All directed adjacencies including host access on complete native paths between six addresses, deduplicated per snapshot. One sent tagged UDP datagram is one probe."
        )
    group = totals["evaluation"]
    out["cold_edge_coverage"] = group["cold"]["observed_edges"] / group["cold"]["reference_edges"]
    out["history_edge_recall"] = (
        group["history"]["observed_edges"] / group["history"]["reference_edges"]
    )
    out["history_probes_vs_cold_savings"] = 1 - group["history"]["sent"] / group["cold"]["sent"]
    (output / "summary.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--repeats", type=int, default=10)
    p.add_argument("--seed", type=int, default=42617)
    p.add_argument("--score-only", action="store_true")
    p.add_argument(
        "--edge-scope",
        choices=("all", "routers"),
        default="all",
        help="edges used for witness selection, new-edge detection and primary scoring",
    )
    args = p.parse_args()
    if not args.score_only:
        if args.repeats <= 0:
            p.error("--repeats must be positive")
        with (HERE.parent / "output" / ".monitor.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            runExperiment(args.output, args.repeats, args.seed, args.edge_scope)
    summarize(args.output)
