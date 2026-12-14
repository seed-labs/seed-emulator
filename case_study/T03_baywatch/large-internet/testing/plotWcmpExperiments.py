#!/usr/bin/env python3
"""Plot GC/recall, paired probe cost, and observed routing events from completed T03 runs."""
import argparse
from collections import defaultdict
import csv
import gzip
import json
from pathlib import Path
from statistics import mean

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def load(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def save_csv(path, rows):
    with path.open("w", newline="") as stream:
        out = csv.DictWriter(stream, fieldnames=list(rows[0]))
        out.writeheader()
        out.writerows(rows)


def plot(directory, return_control=None):
    plt.rcParams.update({"axes.spines.top": False, "axes.spines.right": False, "font.size": 10})
    # Same statistical weight for each configured branching router and each repetition.
    series = defaultdict(list)
    for path in sorted(directory.glob("A-*.json.gz")):
        data = load(path)
        for trial, result in enumerate(data["trials"]):
            for method, values in result.items():
                for scope, counts in values["recall"].items():
                    series[(data["target_gc"], method, scope)].append(
                        dict(
                            group=data["group"],
                            trial=trial,
                            x=data["gini"]["normalized"],
                            raw=data["gini"]["standard"],
                            nodes=counts["nodes_found"] / counts["node_total"],
                            edges=counts["edges_found"] / counts["edge_total"],
                        )
                    )
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.5), sharey=True, layout="constrained")
    arows = []
    for ax, metric in zip(axes, ("nodes", "edges")):
        for method, label in (("adaptive", "EM-adaptive (local)"), ("mda", "D-Miner stopping rule")):
            points = []
            for i in range(11):
                rows = series[(i / 10, method, "active")]
                physical = series[(i / 10, method, "physical")]
                if {r["group"] for r in rows} != {"heanet", "airtel", "navigata", "inter_as"}:
                    raise ValueError(f"Incomplete cohort for GC={i/10}")
                x = mean(r["x"] for r in rows)
                y = mean(r[metric] for r in rows)
                yphysical = mean(r[metric] for r in physical)
                # Resample flow-draw repetitions while keeping all four branching sites fixed.
                repeats = sorted({r["trial"] for r in rows})
                by_trial = [mean(r[metric] for r in rows if r["trial"] == t) for t in repeats]
                bootstrap = np.random.default_rng(604).choice(by_trial, (2000, len(by_trial)), replace=True)
                low, high = np.quantile(bootstrap.mean(axis=1), [0.025, 0.975])
                points.append((x, y, low, high))
                arows.append(
                    dict(
                        target_normalized_gc=i / 10,
                        measured_normalized_gc=x,
                        measured_standard_gc=mean(r["raw"] for r in rows),
                        method=method,
                        metric=metric,
                        active_recall=y,
                        active_ci95_low=low,
                        active_ci95_high=high,
                        physical_recall=yphysical,
                        cohort_trials=len(rows),
                    )
                )
                if i == 10:
                    ax.plot(x, yphysical, marker="x", color="black")
            x, y, low, high = zip(*points)
            (line,) = ax.plot(x[:-1], y[:-1], marker="o", markersize=3, label=label)
            ax.fill_between(x[:-1], low[:-1], high[:-1], color=line.get_color(), alpha=0.15)
            ax.plot(x[-1], y[-1], marker="o", mfc="none", color=line.get_color())
        ax.set(xlabel="Measured mean normalized Gini", title=metric.capitalize(), ylim=(-0.035, 1.045))
        ax.grid(alpha=0.22)
    axes[0].set_ylabel("Mean recall")
    axes[0].legend(fontsize=8)
    fig.suptitle("Two sampled TTL layers per cohort · × at GC=1 includes withdrawn branches", fontsize=10)
    fig.savefig(directory / "A-gc-recall.pdf")
    plt.close(fig)
    save_csv(directory / "A-gc-recall.csv", arows)
    brows = []
    for path in sorted(directory.glob("B-*.json.gz")):
        d = load(path)
        for name, value in d["methods"].items():
            score = value["recall"]["active"]
            brows.append(
                dict(
                    trial=d["trial"],
                    snapshot=d["index"],
                    equation=d["equation"],
                    warmup=d["warmup"],
                    method=name,
                    mode=value["mode"],
                    probes=value["probes"],
                    edge_recall=score["edges_found"] / score["edge_total"],
                )
            )
    save_csv(directory / "B-cost.csv", brows)
    fig, axes = plt.subplots(2, 1, figsize=(7, 5), sharex=True, layout="constrained")
    for ax, metric, label in zip(axes, ("probes", "edge_recall"), ("UDP probes sent", "Edge recall")):
        for method in ("bootstrap", "history"):
            line = [
                mean(r[metric] for r in brows if r["method"] == method and r["snapshot"] == i)
                for i in range(10)
            ]
            ax.plot(
                range(10),
                line,
                marker="o",
                label=("Bootstrap" if method == "bootstrap" else "Predictive with fallback"),
                markersize=3,
            )
        ax.axvspan(-0.4, 2.4, color="grey", alpha=0.12)
        ax.set_ylabel(label)
        ax.grid(alpha=0.22)
    axes[0].legend()
    axes[1].set_xlabel("Snapshot (shaded = three cold starts)")
    fig.savefig(directory / "B-cost.pdf")
    plt.close(fig)
    c = load(directory / "C-events.json.gz")
    if c[-1]["event"] != "restored_after_silent_ttl":
        raise ValueError("Incomplete event and recovery sequence")
    cohorts = [("Original return path", c)]
    control_path = return_control or directory / "C-return-control.json.gz"
    if control_path.exists():
        control = load(control_path)
        if control[-1]["event"] != "restored_after_branch_blackhole":
            raise ValueError("Incomplete alternative-return control")
        cohorts.append(("Healthy return path", control))
    fig, axes = plt.subplots(
        1,
        len(cohorts),
        figsize=(11, 4) if len(cohorts) > 1 else (9, 4),
        sharey=True,
        width_ratios=[len(rows) for _, rows in cohorts],
        squeeze=False,
        layout="constrained",
    )
    crows = []
    for ax, (scenario, records) in zip(axes[0], cohorts):
        rows = [
            dict(
                return_path=scenario,
                event=r["event"],
                started=r["started"],
                finished=r["finished"],
                changed=r.get("branch_changed", 0) / len(r["paths"]),
                missing=r.get("branch_missing", 0) / len(r["paths"]),
                echo_success=r["echo_success"],
            )
            for r in records
        ]
        crows.extend(rows)
        for metric, label in (
            ("changed", "Flow changed branch"),
            ("missing", "Missing branch reply"),
            ("echo_success", "UDP echo success"),
        ):
            ax.plot(range(len(rows)), [r[metric] for r in rows], marker="o", label=label)
        ax.set_xticks(
            range(len(rows)),
            [r["event"].replace("restored_after_", "restore\n").replace("_", " ") for r in rows],
            rotation=30,
            ha="right",
            fontsize=8,
        )
        ax.set_title(scenario)
    save_csv(directory / "C-events.csv", crows)
    axes[0, 0].set_ylabel("Fraction of flows")
    axes[0, 0].set_ylim(-0.03, 1.05)
    axes[0, 0].legend(fontsize=8)
    fig.savefig(directory / "C-events.pdf")
    plt.close(fig)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("--return-control", type=Path, help="Independent return-path control from a separate run")
    args = p.parse_args()
    plot(args.directory, args.return_control)
