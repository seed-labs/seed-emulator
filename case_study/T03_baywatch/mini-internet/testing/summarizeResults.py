#!/usr/bin/env python3
"""Audit archived mini-internet probe records and write summary.json beside the input trials.

Run offline with an optional results directory. No collector or network access is needed.
Counts of edges are accumulated per snapshot, so a recurring edge has one opportunity
to be detected each time it is present in the configured FIB.
"""
import argparse
from collections import Counter
import gzip
from ipaddress import IPv4Address
import json
from pathlib import Path
import random

from collectSnapshots import MAJOR, MINI, MINOR, PARENT, SCHEDULE, getWeights, monitorSnapshot


def require(condition, message):
    """Reject an inconsistent archive record with message."""
    if not condition:
        raise ValueError(message)


def readRoute(route, phase):
    """Validate the archived FIB for phase and return its gateway-to-weight mapping."""
    expected = {MAJOR: 1} if phase in {"withdraw", "steady-single"} else {MAJOR: 3, MINOR: 1}
    require(route["dst"] == "198.18.35.0/24", f"{phase}: incorrect destination")
    actual = getWeights(route)
    require(actual == expected, f"{phase}: unexpected FIB weights {actual}")
    return actual


def readPaths(records):
    """Extract one TTL-1/TTL-2 reply pair per recorded source port and count reply statuses."""
    paths = []
    statuses = Counter()
    ports = [record["port"] for record in records]
    require(len(set(ports)) == len(ports), "Repeated source port within a method and snapshot")
    for record in records:
        require(0 < record["port"] <= 65535, "Invalid source port")
        hops = record["hops"]
        require(len(hops) == 2, "Flow missing a TTL record")
        for hop in hops:
            status = hop["status"]
            require(status == "timeout" or status == "ttl-exceeded" or status.startswith("icmp-"),
                    f"Unknown response status {status}")
            require((hop["ip"] is not None) == (status == "ttl-exceeded"),
                    "Inconsistent TTL response status/address")
            if hop["ip"] is not None:
                IPv4Address(hop["ip"])
            statuses[status] += 1
        paths.append(tuple(hop["ip"] for hop in hops))
    return paths, statuses


def verifySnapshot(method, records, snapshot, ports, previous):
    """Verify method's saved snapshot by replaying records at its scheduled ports with previous history."""
    paths, statuses = readPaths(records)
    cursor = 0

    def replayBatch(requested):
        """Match requested source ports to the next archived callback and return their paths."""
        nonlocal cursor
        end = cursor + len(requested)
        actual = [record["port"] for record in records[cursor:end]]
        require(actual == requested, f"{method}: replay port selection differs from the archive")
        response = paths[cursor:end]
        cursor = end
        return response

    replay = monitorSnapshot(replayBatch, ports, previous, **snapshot["parameters"])
    require(cursor == len(records), f"{method}: raw records left after replay")
    require(replay == snapshot, f"{method}: replayed snapshot differs from the saved estimate")
    edges = {path for path in paths if None not in path}
    require(set(map(tuple, snapshot["edges"])) == edges, f"{method}: reported edges differ from replies")
    require(2 * len(records) == snapshot["probes"], f"{method}: incorrect packet accounting")
    return edges, paths, statuses


def collectMetrics(snapshot, truth, edges, paths, statuses):
    """Compute additive snapshot metrics from FIB truth, reconstructed edges, paths and statuses."""
    return Counter({
        "snapshots": 1, "flows": len(paths), "probes": snapshot["probes"],
        "exact_edge_sets": int(edges == truth), "true_edges_found": len(edges & truth),
        "true_edge_opportunities": len(truth), "spurious_edges": len(edges - truth),
        "complete_pairs": sum(None not in path for path in paths), "timeouts": statuses["timeout"],
        "other_icmp": sum(count for status, count in statuses.items() if status.startswith("icmp-")),
        "fallbacks": int(snapshot["mode"] == "fallback"),
        "new_edge_fallbacks": int(snapshot["fallback_reason"] == "new_edge"),
        "witness_fallbacks": int(snapshot["fallback_reason"] == "witness_changed_or_missing"),
    })


def readCalibration(directory):
    """Verify the reverse-order calibration passes in directory and summarize flow stability."""
    calibration = json.loads((directory / "calibration.json").read_text())
    require((calibration["policy"], calibration["fields"]) == (3, 55), "Incorrect flow hash settings")
    ports = calibration["ports"]
    require(ports == random.Random(390).sample(range(40000, 60000), 64),
            "Calibration port schedule mismatch")
    first, second = calibration["passes"]
    require([r["port"] for r in first] == ports and [r["port"] for r in second] == ports[::-1],
            "Calibration passes must cover the same ports in opposite orders")
    first_paths, _ = readPaths(first)
    second_paths, _ = readPaths(second)
    same = sum(a == b for a, b in zip(first_paths, reversed(second_paths)))
    require(same == len(ports), "Repeated flow changed its two-TTL path")
    require(set(first_paths) == {(PARENT, MAJOR), (PARENT, MINOR)},
            "Calibration must find both expected branches")
    return {"hash_policy": calibration["policy"], "hash_fields": calibration["fields"],
            "kernel": calibration["kernel"], "distinct_flows": len(ports), "consistent_flows": same,
            "probes": 2 * (len(first) + len(second)),
            "branch_counts_first_pass": {ip: first_paths.count((PARENT, ip)) for ip in (MAJOR, MINOR)}}


def readAudit(directory):
    """Validate the separate 256-port audit batches in directory and report paired branch counts."""
    blocks = json.loads((directory / "audit.json").read_text())
    phases = ["initial", "withdraw", "restore"]
    require([block["phase"] for block in blocks] == phases, "Incomplete independent audit")
    summary = {}
    indices = {phase: i for i, (phase, _) in enumerate(SCHEDULE)}
    for block in blocks:
        phase = block["phase"]
        weights = readRoute(block["fib"], phase)
        records = block["records"]
        expected = random.Random(700 + indices[phase]).sample(range(40000, 60000), 256)
        require([r["port"] for r in records] == expected, f"{phase}: audit port schedule mismatch")
        paths, statuses = readPaths(records)
        branch_counts = {ip: paths.count((PARENT, ip)) for ip in (MAJOR, MINOR)}
        known = sum(branch_counts.values())
        summary[phase] = {
            "fib_weights": weights, "flows": len(records), "probes": 2 * len(records),
            "complete_pairs": sum(None not in path for path in paths), "branch_counts": branch_counts,
            "unexpected_pairs": sum(None not in p and p not in {(PARENT, ip) for ip in weights}
                                    for p in paths),
            "minor_fraction_among_known_pairs": branch_counts[MINOR] / known if known else None,
            "timeouts": statuses["timeout"], "statuses": dict(statuses),
        }
    return summary


def summarizeTrials(directory):
    """Read all trial archives and the independent audit in directory and aggregate paired evidence."""
    files = sorted(directory.glob("trial-*.json.gz"))
    require(files, f"No trial archives in {directory}")
    phase_names = [phase for phase, _ in SCHEDULE]
    groups = {
        "all_snapshots": set(phase_names),
        "unchanged": {"stable-1", "stable-2", "steady-single", "steady-restored"},
        "changed": {"withdraw", "restore"},
        "dual_branch": set(phase_names) - {"withdraw", "steady-single"},
        "single_branch": {"withdraw", "steady-single"},
    }
    def createBucket():
        """Allocate independent additive counters for the paired methods and their set comparison."""
        return {name: Counter() for name in ("cold", "history", "set_comparison", "cold_first_four")}

    buckets = {name: createBucket() for name in [*phase_names, *groups]}
    trials = set()
    parameters = None
    for file in files:
        with gzip.open(file, "rt") as stream:
            trial = json.load(stream)
        number = trial["trial"]
        require(file.name == f"trial-{number:02d}.json.gz" and number not in trials,
                f"Inconsistent trial number in {file}")
        trials.add(number)
        phases = trial["snapshots"]
        require([s["phase"] for s in phases] == phase_names, f"{file}: incomplete snapshot schedule")
        previous = None
        for i, phase in enumerate(phases):
            name = phase["phase"]
            try:
                require(phase["index"] == i, "Incorrect phase index")
                require(set(phase["methods"]) == {"cold", "history"}, "Missing paired measurement")
                order = ["history", "cold"] if (number + i) % 2 else ["cold", "history"]
                require(phase["order"] == order, "Unexpected method order")
                truth = {(PARENT, ip) for ip in readRoute(phase["fib"], name)}
                ports = random.Random(1000 * number + i).sample(range(12000, 39000), 256)
                selected = [buckets[name]] + [buckets[group] for group, names in groups.items()
                                               if name in names]
                found = {}
                for method in ("cold", "history"):
                    data = phase["methods"][method]
                    snapshot = data["snapshot"]
                    observed_parameters = snapshot["parameters"]
                    require(set(observed_parameters) == {"pilot", "explore", "cap", "confidence"},
                            "Incomplete estimator parameter record")
                    if parameters is None:
                        parameters = observed_parameters
                    require(parameters == observed_parameters,
                            f"{method}: estimator parameters differ from other records in this run")
                    edges, paths, statuses = verifySnapshot(
                        method, data["packets"], snapshot, ports, previous if method == "history" else None)
                    found[method] = edges
                    metrics = collectMetrics(snapshot, truth, edges, paths, statuses)
                    for bucket in selected:
                        bucket[method].update(metrics)
                        if method == "cold" and (PARENT, MINOR) in truth:
                            bucket["cold_first_four"].update({
                                "dual_snapshots": 1, "minor_missing": int((PARENT, MINOR) not in paths[:4])})
                    if method == "history":
                        previous = snapshot
                cold, history = found["cold"], found["history"]
                comparison = {"equal_snapshots": int(cold == history), "shared_edges": len(cold & history),
                              "cold_only_edges": len(cold - history), "history_only_edges": len(history - cold)}
                for bucket in selected:
                    bucket["set_comparison"].update(comparison)
            except (ValueError, KeyError, TypeError, IndexError) as error:
                raise ValueError(f"{file.name}, phase {name}: {error}") from error
    require(trials == set(range(1, len(files) + 1)), "Missing trial in archive sequence")
    return {"trial_count": len(trials), "parameters": parameters, "phase_order": phase_names,
            "phases": {p: buckets[p] for p in phase_names},
            "groups": {g: {"phases": [p for p in phase_names if p in groups[g]], **buckets[g]}
                       for g in groups},
            "independent_audit": readAudit(directory), "calibration": readCalibration(directory)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=MINI / "results")
    args = parser.parse_args()
    output = args.directory / "summary.json"
    output.write_text(json.dumps(summarizeTrials(args.directory), indent=2) + "\n")
    print(output)
