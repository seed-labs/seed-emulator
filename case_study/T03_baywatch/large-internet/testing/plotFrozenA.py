#!/usr/bin/env python3
"""Audit each complete paired sweep cohort and plot the four fixed-topology Recall curves."""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path
from statistics import mean
import time

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter

from plotGlobalA import METHODS, buildGraph, loopbacks, observe, supported, write_rows
from planGlobalA import readJson, saveJson


class GroundTruth:
    def __init__(self, directory, manifest, frozen):
        self.directory = directory
        self.plan = readJson(directory / "plan.json.gz")
        self.pairs = self.plan["pairs"]
        template = readJson(frozen)
        if (
            self.pairs != template["pairs"]
            or hashlib.sha256(frozen.read_bytes()).hexdigest() != self.plan["reference_sha256"]
        ):
            raise ValueError("The measured plan differs from the frozen endpoint baseline")
        roles, self.addresses, inventory = buildGraph()
        self.nodes = {n for n, r in roles.items() if r != "rs"}
        self.edges = {e for e, (_, _, kind) in inventory.items() if kind != "shared_ix_only"}
        self.addresses.update(loopbacks(manifest))
        for p in self.pairs:
            self.addresses[p["source_ip"]] = p["source"]
            self.addresses[p["target_ip"]] = p["sink"]
        routes = {
            (n, addr): (opts, main)
            for n, s in self.plan["routes"].items()
            for addr, opts, main in s["forward"]
        }
        self.scope = {}
        self.limits = {}
        for profile in self.plan["gc"]:
            g = profile["level"]
            per_pair = {p["id"]: supported(self.plan, p, g, self.addresses, routes) for p in self.pairs}
            self.scope[g] = per_pair
            ns = set.union(*(n for n, e in per_pair.values()))
            es = set.union(*(e for n, e in per_pair.values()))
            if not ns <= self.nodes or not es <= self.edges:
                raise ValueError(f"Active paths outside the topology at GC level {g}")
            self.limits[g] = (len(ns), len(es))

    def cohort(self, g, rep):
        rows = []
        observations = {}
        ids = set()
        for method in METHODS:
            nodes = set()
            edges = set()
            database_edges = set()
            for p in self.pairs:
                pid = p["id"]
                trial = readJson(
                    self.directory / "trials" / f"{g:02d}-{pid:02d}-{rep:02d}-{method}.json.gz"
                )
                if tuple(trial[k] for k in ("level", "pair", "rep", "method", "seed")) != (
                    g,
                    pid,
                    rep,
                    method,
                    1211000 + 100 * pid + rep,
                ):
                    raise ValueError("Trial identity mismatch")
                uid = trial["measurement_id"]
                if uid in ids:
                    raise ValueError(f"Duplicate trial {uid}")
                ids.add(uid)
                n, e, status, unknown, db, conflicts = observe(trial, p, self.addresses)
                pn, pe = self.scope[g][pid]
                if unknown or n - pn:
                    raise ValueError(f"Unexpected reply in {uid}: {unknown}, {n-pn}")
                witnessed = e & pe
                nodes.update(n)
                edges.update(witnessed)
                database_edges.update(witnessed & db)
                rows.append(
                    dict(
                        level=g,
                        rep=rep,
                        method=method,
                        pair=pid,
                        measurement_id=uid,
                        probes=trial["probes"],
                        timeouts=status["timeout"],
                        nodes=len(n),
                        edges=len(witnessed),
                        off_path_edges=len(e - pe),
                        ambiguous_flow_ttls=conflicts,
                        sending_rounds=sum(r["sent"] > 0 for r in trial["rounds"]),
                        decisions=len(trial["decisions"]),
                        start=trial["start"],
                        end=trial["end"],
                    )
                )
            observations[method] = dict(
                nodes=sorted(nodes), edges=sorted(edges), database_edges=len(database_edges)
            )
        return dict(level=g, rep=rep, rows=rows, observations=observations)


def draw(rows, directory, final, pairs, repetitions, router_total, edge_total):
    fig, ax = plt.subplots(figsize=(8.8, 5), layout="constrained")
    for method, (label, color, _) in METHODS.items():
        series = [r for r in rows if r["method"] == method]
        for metric, subject, style, marker in (
            ("node_recall", "routers", "-", "o"),
            ("edge_recall", "edges", "--", "s"),
        ):
            ax.plot(
                [r["configured_gc"] for r in series],
                [r[metric] for r in series],
                color=color,
                linestyle=style,
                marker=marker,
                markerfacecolor="white",
                markersize=5,
                linewidth=2,
                label=f"{label} · {subject}",
            )
    ax.set_xticks([i / 10 for i in range(11)])
    ax.set_xlim(-0.025, 1.025)
    ax.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    ax.set_xlabel("Mean configured GC of multipath routers")
    ax.set_ylabel("Recall on the fixed topology")
    ax.grid(axis="y", alpha=0.22)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(loc="best", framealpha=0.9, ncol=2, fontsize=9)
    ax.set_title("Router and edge discovery across the 100-AS topology", loc="left", fontweight="bold")
    if repetitions == 1:
        repeat = "One paired run per GC" if final else "One paired run per completed GC"
    else:
        repeat = (
            f"Mean of {repetitions} paired repetitions"
            if final
            else "Interim means · completed paired repetitions only"
        )
    fig.supxlabel(
        f"{pairs:,} fixed pairs  ·  {router_total:,} routers  ·  {edge_total:,} edges  |  {repeat}",
        fontsize=9,
        color="#455369",
    )
    name = "A-four-curves" if final else "A-four-curves-interim"
    for ext in ("png", "pdf"):
        temp = directory / f"{name}.tmp.{ext}"
        fig.savefig(temp, dpi=175)
        temp.replace(directory / f"{name}.{ext}")
    plt.close(fig)


def publish(truth, checkpoints, output, repetitions):
    by_level = defaultdict(list)
    reps = []
    seen_ids = set()
    final = len(checkpoints) == 11 * repetitions
    trials = []
    frequency = defaultdict(Counter)
    for (g, rep), path in sorted(checkpoints.items()):
        ck = readJson(path)
        if (g, rep) != (ck["level"], ck["rep"]):
            raise ValueError("Checkpoint identity mismatch")
        for method, obs in ck["observations"].items():
            selected = [r for r in ck["rows"] if r["method"] == method]
            if len(selected) != len(truth.pairs):
                raise ValueError("Incomplete cohort")
            for row in selected:
                uid = row["measurement_id"]
                if uid in seen_ids:
                    raise ValueError(f"Reused UUID {uid}")
                seen_ids.add(uid)
            nodes, edges = len(obs["nodes"]), len(obs["edges"])
            result = dict(
                level=g,
                configured_gc=truth.plan["gc"][g]["configured_gc"],
                rep=rep,
                method=method,
                pairs=len(selected),
                routers_total=len(truth.nodes),
                edges_total=len(truth.edges),
                nodes=nodes,
                edges=edges,
                node_recall=nodes / len(truth.nodes),
                edge_recall=edges / len(truth.edges),
                probes=sum(r["probes"] for r in selected),
                timeouts=sum(r["timeouts"] for r in selected),
                database_edges=obs["database_edges"],
                observable_nodes=truth.limits[g][0],
                observable_edges=truth.limits[g][1],
            )
            reps.append(result)
            by_level[g, method].append(result)
            if final:
                trials.extend(selected)
                for n in obs["nodes"]:
                    frequency[n][g, method] += 1
                for e in obs["edges"]:
                    frequency[tuple(e)][g, method] += 1
    summary = []
    for (g, method), subset in sorted(by_level.items()):
        first = subset[0]
        row = {
            k: first[k]
            for k in (
                "level",
                "configured_gc",
                "method",
                "pairs",
                "routers_total",
                "edges_total",
                "observable_nodes",
                "observable_edges",
            )
        }
        row["repetitions"] = len(subset)
        for k in ("nodes", "edges", "node_recall", "edge_recall", "probes", "timeouts", "database_edges"):
            vals = [s[k] for s in subset]
            row[k] = mean(vals)
            if k.endswith("_recall"):
                row[k + "_min"] = min(vals)
                row[k + "_max"] = max(vals)
        summary.append(row)
    output.mkdir(parents=True, exist_ok=True)
    prefix = "A" if final else "A-interim"
    write_rows(output / f"{prefix}-repetitions.csv", reps)
    write_rows(output / f"{prefix}-summary.csv", summary)
    draw(summary, output, final, len(truth.pairs), repetitions, len(truth.nodes), len(truth.edges))
    if final:
        write_rows(output / "A-trials.csv", trials)
        for category, items in [("routers", truth.nodes), ("edges", truth.edges)]:
            write_rows(
                output / f"A-{category}.csv",
                [
                    dict(
                        item=" ".join(item) if isinstance(item, tuple) else item,
                        **{f"{m}_gc{g:02d}": frequency[item][g, m] for g in range(11) for m in METHODS},
                    )
                    for item in sorted(items)
                ],
            )
        for file in output.glob("A-interim-*.csv"):
            file.unlink()
        for file in output.glob("A-four-curves-interim.*"):
            file.unlink()


def run(args):
    truth = GroundTruth(args.directory, args.manifest, args.frozen)
    cache = args.directory / "audited-cohorts"
    cache.mkdir(exist_ok=True)
    checkpoints = {
        (g, r): cache / f"{g:02}-{r:02}.json.gz" for g in range(11) for r in range(args.repetitions)
    }
    last = 0
    while True:
        counts = Counter()
        for path in (args.directory / "trials").glob("*.json.gz"):
            g, p, r, m = path.name[:-8].split("-")
            counts[int(g), int(r), m] += 1
        for (g, r), path in checkpoints.items():
            if not path.exists() and all(counts[g, r, m] == len(truth.pairs) for m in METHODS):
                saveJson(path, truth.cohort(g, r))
                print(f"Audited GC {g/10:.1f}, repetition {r+1}, all {len(truth.pairs)} pairs", flush=True)
        ready = {key: path for key, path in checkpoints.items() if path.exists()}
        if len(ready) > last:
            publish(truth, ready, args.output, args.repetitions)
            last = len(ready)
        if last == len(checkpoints):
            return
        if not args.follow:
            raise SystemExit(f"Completed cohorts {last}/{len(checkpoints)}")
        time.sleep(45)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--manifest", required=True, type=Path)
    p.add_argument("--frozen", required=True, type=Path)
    p.add_argument("--repetitions", type=int, default=1)
    p.add_argument("--follow", action="store_true")
    run(p.parse_args())
