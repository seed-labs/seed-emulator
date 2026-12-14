#!/usr/bin/env python3
"""Audit recorded author schedules and plot the GC, probe-count and route-event measurements."""
import argparse
from collections import Counter, defaultdict
import csv
import gzip
import json
from pathlib import Path
from statistics import mean

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

METHODS = {"baywatch_em": "BayWatch EM", "diamond_miner": "Diamond-Miner"}
GROUPS = {"heanet", "airtel", "navigata", "inter_as"}


def read(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def audit(data):
    """Check actual packet counts, schedule, and link evidence independently of the FIB."""
    replies = defaultdict(dict)
    focus = 0
    total = 0
    for r in data["rounds"]:
        scheduled = sum(
            max(0, current - previous)
            for plan in r["plan"]
            for ttl, current, previous in plan["probes_per_ttl"]
        )
        if scheduled != r["sent"] or scheduled != len(r["responses"]):
            raise ValueError(f"Probe count mismatch in {data['measurement_id']}")
        total += scheduled
        for obs in r["responses"]:
            if obs["ttl"] in (2, 3):
                focus += 1
                if obs["status"] == "ttl-exceeded":
                    replies[obs["port"]][obs["ttl"]] = obs["ip"]
    if total != data["probes"] or data["rounds"][-1]["sent"] or data["stop"] != "empty_probe_schedule":
        raise ValueError(f"Unfinished measurement {data['measurement_id']}")
    paired_edges = {(v[2], v[3]) for v in replies.values() if 2 in v and 3 in v}
    edges = {tuple(e) for e in data["edges"]}
    if not edges <= paired_edges:
        raise ValueError(f"Database contains unobserved edges: {edges-paired_edges}")
    return edges, {ip for pair in replies.values() for ip in pair.values()}, focus


def summarize_trial(data):
    edges, nodes, focus = audit(data)
    parent = data["parent"]
    physical = set(data["children"])
    active = {child for child, weight in zip(data["children"], data["weights"]) if weight}
    # The controlled destination is four hops away. Derive its first verified TTL from ICMP.
    destination = data["rounds"][0]["plan"][0]["probe_dst_prefix"].split(":")[-1].rsplit(".", 1)[0] + ".2"
    terminal = min(
        obs["ttl"]
        for r in data["rounds"]
        for obs in r["responses"]
        if obs["status"] == "icmp-2-3-3" and obs["sender"] == destination
    )
    beyond = sum(obs["ttl"] > terminal + 2 for r in data["rounds"][1:] for obs in r["responses"])
    record = dict(
        group=data["group"],
        repetition=data["repetition"],
        method="baywatch_em" if data["method"] == "baywatch" else data["method"],
        probes=data["probes"],
        branching_ttl_probes=focus,
        first_destination_ttl=terminal,
        later_round_probes_beyond_destination_plus_two=beyond,
        sending_rounds=len(data["rounds"]) - 1,
    )
    for name, children in [("active", active), ("physical", physical)]:
        truth = {(parent, child) for child in children}
        record[name + "_node_count"] = 1 + len(children)
        record[name + "_edge_count"] = len(children)
        record[name + "_nodes"] = len(nodes & (children | {parent})) / (1 + len(children))
        record[name + "_edges"] = len(edges & truth) / len(truth)
    return record


def plot_a(directory, output):
    rows = []
    for file in sorted(directory.glob("A-*.json.gz")):
        d = read(file)
        rows.append(
            dict(
                target_gc=d["target_gc"],
                measured_gc=d["measured_gc"]["normalized"],
                standard_gc=d["measured_gc"]["standard"],
                **summarize_trial(d),
            )
        )
    write_csv(output / "A-trials.csv", rows)
    reference = {
        (r["group"], r["repetition"]) for r in rows if r["target_gc"] == 0 and r["method"] == "baywatch_em"
    }
    reps = sorted({rep for _, rep in reference})
    if reference != {(g, rep) for rep in reps for g in GROUPS}:
        raise ValueError("Incomplete paired cohorts")
    aggregated = []
    fig, axes = plt.subplots(1, 2, figsize=(9.3, 3.55), sharey=True, layout="constrained")
    for method, label in METHODS.items():
        curve = []
        for i in range(11):
            subset = [r for r in rows if r["target_gc"] == i / 10 and r["method"] == method]
            if {(r["group"], r["repetition"]) for r in subset} != reference or len(subset) != len(
                reference
            ):
                raise ValueError(f"Incomplete cohort at GC {i/10}, {method}")
            point = dict(
                method=method,
                target_gc=i / 10,
                measured_gc=mean(r["measured_gc"] for r in subset),
                standard_gc=mean(r["standard_gc"] for r in subset),
                trials=len(subset),
                mean_probes=mean(r["probes"] for r in subset),
                mean_branching_ttl_probes=mean(r["branching_ttl_probes"] for r in subset),
                mean_later_round_probes_beyond_destination_plus_two=mean(
                    r["later_round_probes_beyond_destination_plus_two"] for r in subset
                ),
            )
            for metric in ("nodes", "edges"):
                values = [
                    mean(r["active_" + metric] for r in subset if r["repetition"] == rep) for rep in reps
                ]
                draws = np.random.default_rng(604).choice(values, size=(4000, len(reps))).mean(axis=1)
                point[metric] = mean(values)
                point[metric + "_low"], point[metric + "_high"] = np.quantile(draws, [0.025, 0.975])
                point["physical_" + metric] = mean(r["physical_" + metric] for r in subset)
                for scope in ("active", "physical"):
                    count = scope + ("_node_count" if metric == "nodes" else "_edge_count")
                    point["pooled_" + scope + "_" + metric] = sum(
                        r[scope + "_" + metric] * r[count] for r in subset
                    ) / sum(r[count] for r in subset)
            curve.append(point)
        aggregated.extend(curve)
        x = [p["measured_gc"] for p in curve]
        for ax, metric in zip(axes, ("nodes", "edges")):
            y = [p[metric] for p in curve]
            (line,) = ax.plot(
                x[:-1],
                y[:-1],
                marker="o",
                markersize=4,
                label=label,
                linestyle="-" if method == "baywatch_em" else "--",
            )
            ax.fill_between(
                x[:-1],
                [p[metric + "_low"] for p in curve[:-1]],
                [p[metric + "_high"] for p in curve[:-1]],
                color=line.get_color(),
                alpha=0.13,
            )
            ax.scatter(x[-1], y[-1], facecolors="none", edgecolors=line.get_color(), s=45)
            ax.scatter(x[-1], curve[-1]["physical_" + metric], marker="x", color="black")
            ax.set(title=metric.capitalize(), xlabel="Measured mean normalized Gini", ylim=(-0.04, 1.05))
            ax.grid(alpha=0.2)
    axes[0].set_ylabel("Mean recall across four branching sites")
    axes[0].legend(fontsize=8, loc="lower left")
    fig.suptitle("GC = 1: open circle uses active branches; × includes withdrawn branches", fontsize=10)
    fig.savefig(output / "A-gc-recall.pdf")
    plt.close(fig)
    write_csv(output / "A-gc-recall.csv", aggregated)


def plot_b(directory, output):
    rows = []
    for file in sorted(directory.glob("B-*.json.gz")):
        d = read(file)
        rows.append(dict(snapshot=d["snapshot"], equation=d["equation"], **summarize_trial(d)))
    indices = {(r["repetition"], r["snapshot"]) for r in rows}
    if indices != {(r["repetition"], i) for r in rows for i in range(10)}:
        raise ValueError("Missing B snapshots")
    write_csv(output / "B-bootstrap.csv", rows)
    fig, axes = plt.subplots(2, 1, figsize=(7.2, 4.7), sharex=True, layout="constrained")
    for n, label in (("probes", "All TTLs"), ("branching_ttl_probes", "Branching TTLs 2 and 3")):
        values = [mean(r[n] for r in rows if r["snapshot"] == i) for i in range(10)]
        axes[0].plot(range(10), values, "o-", label=label)
    axes[0].legend(fontsize=8)
    axes[0].set_ylabel("UDP probes per run")
    axes[1].plot(
        range(10),
        [mean(r["active_edges"] for r in rows if r["snapshot"] == i) for i in range(10)],
        "o-",
        color="#5f3b8a",
    )
    axes[1].set(xlabel="Snapshot (Appendix G equation)", ylabel="Edge recall", ylim=(-0.03, 1.05))
    axes[1].set_xticks(
        range(10), [f"{i+1}\n({next(r['equation'] for r in rows if r['snapshot']==i)})" for i in range(10)]
    )
    for ax in axes:
        ax.grid(alpha=0.22)
    fig.savefig(output / "B-bootstrap.pdf")
    plt.close(fig)


def plot_c(directory, output):
    rows = []
    baseline_distribution = None
    for event in read(directory / "C-events.json.gz"):
        data = read(directory / ("bootstrap-C-" + event["event"] + ".json.gz"))
        edges, _, focus = audit(data)
        if sorted(map(list, edges)) != sorted(event["bootstrap"]["edges"]):
            raise ValueError("C snapshot differs from the packet audit")
        outcomes = Counter(
            (obs["ip"] or obs["status"])
            for r in data["rounds"]
            for obs in r["responses"]
            if obs["ttl"] == 3
        )
        distribution = {key: value / sum(outcomes.values()) for key, value in outcomes.items()}
        if baseline_distribution is None:
            baseline_distribution = distribution
        tv_distance = (
            sum(
                abs(distribution.get(k, 0) - baseline_distribution.get(k, 0))
                for k in distribution.keys() | baseline_distribution.keys()
            )
            / 2
        )
        rows.append(
            dict(
                event=event["event"],
                ttl3_observations=sum(outcomes.values()),
                ttl3_outcomes=json.dumps(outcomes, sort_keys=True),
                tv_from_healthy=tv_distance,
                discovered_edges=len(edges),
                probes=data["probes"],
                branching_ttl_probes=focus,
                changed=event.get("branch_changed", 0),
                missing=event.get("branch_missing", 0),
                witnesses=len(event["flow_ports"]),
                echo_received=sum(ok for _, ok in event["echo"]),
                echo_sent=len(event["echo"]),
                started=event["started"],
                finished=event["finished"],
                last_bootstrap_observation_unix=max(
                    obs["timestamp"] for r in data["rounds"] for obs in r["responses"]
                ),
            )
        )
    write_csv(output / "C-events.csv", rows)
    nonrecovery = [r for r in rows if not r["event"].startswith("restored_after_")]
    fig, ax = plt.subplots(figsize=(7.4, 3.2), layout="constrained")
    x = np.arange(len(nonrecovery))
    ax.bar(
        x - 0.18,
        [r["discovered_edges"] / 2 for r in nonrecovery],
        width=0.36,
        label="Bootstrap: observed / 2 healthy edges",
    )
    ax.bar(
        x + 0.18,
        [r["echo_received"] / r["echo_sent"] for r in nonrecovery],
        width=0.36,
        label="Independent UDP echo success",
    )
    ax.set_xticks(x, [r["event"].replace("_", "\n") for r in nonrecovery])
    ax.set(ylabel="Fraction", ylim=(0, 1.30))
    ax.legend(loc="upper center", ncol=2, fontsize=8)
    fig.savefig(output / "C-events.pdf")
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--events", type=Path, help="Use an independently calibrated C run")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"axes.spines.right": False, "axes.spines.top": False})
    plot_a(args.directory, args.output)
    plot_b(args.directory, args.output)
    plot_c(args.events or args.directory, args.output)
