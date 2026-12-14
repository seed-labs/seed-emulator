#!/usr/bin/env python3
"""Audit matched snapshots, branch-specific UDP echo and the scoped route changes."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from plotAuthorExperiments import audit, read, write_csv


def branch_map(rows, children):
    result = {}
    for r in rows:
        if r["status"] == "ttl-exceeded":
            if r["ip"] not in children:
                raise ValueError(f"Unexpected branch {r['ip']}")
            result[r["port"]] = r["ip"]
    return result


def observations(snap, children):
    trial = snap["bootstrap"]
    edges, _, _ = audit(trial)
    replies = {3: [], 6: []}
    for rnd in trial["rounds"]:
        for r in rnd["responses"]:
            if r["ttl"] in replies:
                replies[r["ttl"]].append(r)
    for group in replies.values():
        if len({r["port"] for r in group}) != len(group):
            raise ValueError("Duplicate flow and TTL in a snapshot")
    return {
        "edges": edges,
        "branch": branch_map(replies[3], children),
        "ttl3_sent": len(replies[3]),
        "terminal": {r["port"]: r for r in replies[6]},
        "calibration": branch_map(snap["calibration"], children),
        "business": branch_map(snap["business_branches"], children),
    }


def route(snap, node, target):
    matches = [r for r in snap["fib"][node[1]] if r.get("dst", "").split("/")[0] == target]
    if len(matches) != 1:
        raise ValueError(f"Expected one test route at {node}: {matches}")
    return matches[0]


def compare(setup, base, during, restored, event):
    children = setup["children"]
    a, b = children
    target = setup["target_ip"]
    old, cur, rec = [observations(s, children) for s in (base, during, restored)]
    if not base["seed"] == during["seed"] == restored["seed"] or base["fib"] != restored["fib"]:
        raise ValueError("Seeds or recovery forwarding tables differ")
    timestamps = [
        base["ended"],
        event["apply_start"],
        event["active_from"],
        during["checked_at"],
        during["started"],
        during["ended"],
        event["restore_start"],
        event["restored_at"],
        restored["checked_at"],
        restored["started"],
        restored["ended"],
    ]
    dates = [datetime.fromisoformat(t) for t in timestamps]
    if dates != sorted(dates):
        raise ValueError("Snapshot crossed an event transition")
    label = event["event"]
    entry = route(during, setup["ingress"], target)
    hops = [(h["gateway"], h.get("weight", 1)) for h in entry.get("nexthops", [entry])]
    spec = {
        "withdrawal": [(a, 1)],
        "weight_error": [(a, 9), (b, 1)],
        "planned_weight": [(a, 9), (b, 1)],
        "downstream_blackhole": [(a, 1), (b, 1)],
    }
    if hops != spec[label]:
        raise ValueError(f"{label}: actual ingress next hops {hops}")
    changed = {n for n in base["fib"] if base["fib"][n] != during["fib"][n]}
    expected = setup["downstream"][0] if label == "downstream_blackhole" else setup["ingress"]
    if changed != {expected[1]} or (
        label == "downstream_blackhole" and route(during, expected, target).get("type") != "blackhole"
    ):
        raise ValueError(f"{label}: unexpected FIB intervention {changed}")
    same = old["branch"].keys() & cur["branch"].keys()
    business = old["business"].keys() & cur["business"].keys() & rec["business"].keys()
    if len(business) != 32:
        raise ValueError("Missing branch identity for an independent business flow")
    echo = {(p, size): status for p, size, status in during["echoes"]}
    for snap in (base, restored):
        if any(status != "ok" for p, size, status in snap["echoes"]):
            raise ValueError("Unhealthy endpoint echo before or after the intervention")
    row = dict(
        rep=event["rep"],
        event=label,
        seed=during["seed"],
        probes=during["bootstrap"]["probes"],
        baseline_edges=len(old["edges"]),
        event_edges=len(cur["edges"]),
        restored_edges=len(rec["edges"]),
        ingress_edge_changed=int(cur["edges"] != old["edges"]),
        ingress_edge_recovered=int(rec["edges"] == old["edges"]),
        paired_ttl3=len(same),
        switched=sum(old["branch"][p] != cur["branch"][p] for p in same),
        recovery_paired_ttl3=len(old["branch"].keys() & rec["branch"].keys()),
        recovery_switched=sum(
            old["branch"][p] != rec["branch"][p] for p in old["branch"].keys() & rec["branch"].keys()
        ),
        business_paired=len(business),
        business_switched=sum(old["business"][p] != cur["business"][p] for p in business),
        business_switched_delivered=sum(
            old["business"][p] != cur["business"][p] and echo[p, 64] == "ok" for p in business
        ),
        business_recovery_switched=sum(old["business"][p] != rec["business"][p] for p in business),
        active_from=event["active_from"],
        snapshot_start=during["started"],
        snapshot_end=during["ended"],
        restored_at=event["restored_at"],
    )
    for key, x in (("base", old), ("active", cur), ("restored", rec)):
        row[f"{key}_ttl3_sent"] = x["ttl3_sent"]
        row[f"{key}_ttl3_seen"] = len(x["branch"])
        row[f"{key}_ttl3_A"] = sum(v == a for v in x["branch"].values())
        row[f"{key}_calibration_A"] = sum(v == a for v in x["calibration"].values())
        row[f"{key}_calibration_seen"] = len(x["calibration"])
    for name, ip in (("A", a), ("B", b)):
        # Group business by its measured route during the event. Compare BayWatch downstream
        # responses for flows previously observed on this branch at TTL 3 and at the sink at TTL 6.
        ports = [p for p in business if cur["business"][p] == ip]
        row[f"business_{name}"] = len(ports)
        for size in [64, 1200]:
            row[f"echo_{name}_{size}_ok"] = sum(echo[p, size] == "ok" for p in ports)
        terminal = [
            p
            for p in old["terminal"].keys() & cur["terminal"].keys() & rec["terminal"].keys()
            if old["branch"].get(p) == ip
            and old["terminal"][p].get("sender") == target
            and old["terminal"][p]["status"] == "icmp-2-3-3"
        ]
        row[f"paired_terminal_{name}"] = len(terminal)
        for key, x in (("active", cur), ("restored", rec)):
            row[f"{key}_terminal_{name}_ok"] = sum(
                x["terminal"][p].get("sender") == target and x["terminal"][p]["status"] == "icmp-2-3-3"
                for p in terminal
            )
        row[f"active_terminal_{name}_timeouts"] = sum(
            cur["terminal"][p]["status"] == "timeout" for p in terminal
        )
    return row


def summarize(directory, output):
    setup = read(directory / "setup.json.gz")
    for gate in ("reachability", "restored"):
        state = json.loads((directory / f"{gate}.json").read_text())
        if (
            not state["passed"]
            or len(state["directions"]) != 10
            or not all(d["passed"] for d in state["directions"])
        ):
            raise ValueError(f"Invalid network reachability gate: {gate}")
    rows = []
    ids = set()
    for rep in range(setup["repetitions"]):

        def snapshot(label):
            return read(directory / f"{rep:02d}-{label}.json.gz")

        for label in ("baseline", *setup["events"], *(e + "-restored" for e in setup["events"])):
            snap = snapshot(label)
            uid = snap["bootstrap"]["measurement_id"]
            if uid in ids or snap["rep"] != rep or snap["label"] != label:
                raise ValueError("Reused or mismatched snapshot")
            ids.add(uid)
        for event in setup["events"]:
            timeline = snapshot(event + "-event")
            rows.append(
                compare(
                    setup,
                    snapshot(timeline["before"]),
                    snapshot(event),
                    snapshot(event + "-restored"),
                    timeline,
                )
            )
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output / "route-fault-trials.csv", rows)
    summary = []
    for event in setup["events"]:
        group = [r for r in rows if r["event"] == event]
        skip = {"rep", "seed", "baseline_edges", "event_edges", "restored_edges"}
        totals = Counter()
        for r in group:
            totals.update({k: v for k, v in r.items() if isinstance(v, int) and k not in skip})
        summary.append(
            dict(
                event=event,
                repetitions=len(group),
                **totals,
            )
        )
    write_csv(output / "route-fault-summary.csv", summary)
    cleanup = json.loads((directory / "cleanup.json").read_text())
    if not cleanup["passed"] or cleanup["ready"] != cleanup["pods"] or len(cleanup["checks"]) != 8:
        raise ValueError("Incomplete network cleanup")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    summarize(args.directory, args.output)
