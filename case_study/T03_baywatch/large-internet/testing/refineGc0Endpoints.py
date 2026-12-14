#!/usr/bin/env python3
"""Add source positions two hops before gaps found in the first GC=0 placement pilot."""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import json
import multiprocessing
from pathlib import Path
import shutil

from planGlobalA import hopRange, readJson
from selectGc0Endpoints import Inventory, write_plan, write_rows


def proposals(idx):
    sink = INV.nodes[idx]
    dag = INV.topo.dag(sink)
    hops = hopRange(dag, sink)
    parents = defaultdict(list)
    for n, children in dag.items():
        if hops[n][1] <= 32:
            for ch in children:
                parents[ch].append(n)
    rows = []
    if sink in MISS_NODES:
        candidates = [
            n for n, (lo, hi) in hops.items() if lo >= 2 and hi <= 32 and (n, sink) not in EXISTING
        ]
        if candidates:
            src = min(candidates, key=lambda n: (hops[n][1], n))
            rows.append((sink, [(1.0, True, -hops[src][1], src, sink)]))
    for obj in MISS_EDGES:
        options = []
        for near, far in (obj, tuple(reversed(obj))):
            if far not in dag.get(near, []):
                continue
            by_source = defaultdict(float)
            # Sum the equiweighted first-three-hop path probabilities for each possible source.
            # A value of one identifies an edge guaranteed by every legal three-hop choice.
            for parent in parents[near]:
                for src in parents[parent]:
                    if (src, sink) not in EXISTING:
                        by_source[src] += 1 / (len(dag[src]) * len(dag[parent]) * len(dag[near]))
            options.extend(
                (round(prob, 10), far == sink, -hops[src][1], src, sink) for src, prob in by_source.items()
            )
        if options:
            rows.append((obj, sorted(options, reverse=True)[:3]))
    return rows


def refine(base, directory, parallel):
    global INV, MISS_NODES, MISS_EDGES, EXISTING
    INV = Inventory()
    original = readJson(base / "plan.json.gz")
    with (base / "measured-inventory-0.csv").open() as f:
        gaps = [
            r for r in csv.DictReader(f) if r["selected_observable"] == "1" and r["observed_pairs"] == "0"
        ]
    MISS_NODES = {r["item"] for r in gaps if r["kind"] == "node"}
    MISS_EDGES = [tuple(r["item"].split()) for r in gaps if r["kind"] == "edge"]
    EXISTING = {(p["source"], p["sink"]) for p in original["pairs"]}
    best = defaultdict(list)
    with ProcessPoolExecutor(parallel, mp_context=multiprocessing.get_context("fork")) as pool:
        for rows in pool.map(proposals, range(len(INV.nodes)), chunksize=4):
            for key, choices in rows:
                best[key] = sorted(best[key] + choices, reverse=True)[:8]
    extra = set()
    notes = []
    for key, choices in best.items():
        # Use a second source for branches whose best local model probability is below one quarter.
        taken = set()
        for prob, terminal, neg_hi, src, dst in choices:
            if src in taken:
                continue
            taken.add(src)
            extra.add((src, dst))
            notes.append(
                dict(
                    item=key if isinstance(key, str) else " ".join(key),
                    source=src,
                    sink=dst,
                    configured_three_hop_probability=prob if isinstance(key, tuple) else "",
                    objective="terminal router" if isinstance(key, str) else "adjacent TTLs",
                )
            )
            if len(taken) >= (2 if choices[0][0] < 0.25 else 1):
                break
    selected = [(INV.node_id[p["source"]], INV.node_id[p["sink"]]) for p in original["pairs"]]
    selected.extend((INV.node_id[s], INV.node_id[t]) for s, t in sorted(extra))
    directory.mkdir(parents=True, exist_ok=True)
    pairs = write_plan(directory, INV, selected, [INV.node_id[n] for n in original["targets"]])
    if pairs[: len(original["pairs"])] != original["pairs"]:
        raise ValueError("Initial pair identities changed")
    for name in ("inventory.csv", "pods.txt", "base-reachability.json"):
        shutil.copyfile(base / name, directory / name)
    write_rows(
        directory / "added-witnesses.csv",
        ["item", "source", "sink", "configured_three_hop_probability", "objective"],
        notes,
    )
    stats = json.loads((base / "selection.json").read_text())
    stats.update(
        first_stage_pairs=len(original["pairs"]),
        pairs=len(pairs),
        added=len(extra),
        sources=len({p["source"] for p in pairs}),
        sinks=len({p["sink"] for p in pairs}),
        pilot_gaps=len(gaps),
        gaps_with_extra_position=len(best),
    )
    (directory / "selection.json").write_text(json.dumps(stats, indent=2) + "\n")
    print(json.dumps(stats), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("base", type=Path)
    p.add_argument("directory", type=Path)
    p.add_argument("--parallel", type=int, default=16)
    args = p.parse_args()
    refine(args.base, args.directory, args.parallel)
