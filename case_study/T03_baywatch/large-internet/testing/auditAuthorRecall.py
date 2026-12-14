#!/usr/bin/env python3
"""Replay the archived BayWatch budgets and score identical observed flow IDs at both methods' budgets."""
import argparse
import csv
import gzip
import json
import os
from pathlib import Path
import sys
from statistics import mean
from tempfile import TemporaryDirectory

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import torch


FLOW_BUDGETS = (6, 16, 32, 64, 128, 256, 500)


def read(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def flow_edges(trial):
    """Keep the sender's scheduled flow order, including attempts with no usable reply."""
    by_ttl = {2: {}, 3: {}}
    for r in trial["rounds"]:
        for obs in r["responses"]:
            if obs["ttl"] in by_ttl:
                layer = by_ttl[obs["ttl"]]
                if obs["port"] in layer:
                    raise ValueError("Repeated flow at the same TTL")
                layer[obs["port"]] = obs["ip"] if obs["status"] == "ttl-exceeded" else None
    if list(by_ttl[2]) != list(by_ttl[3]):
        raise ValueError("Compared TTLs have different flow IDs or schedule order")
    return {port: (ip, by_ttl[3][port]) for port, ip in by_ttl[2].items()}


def replay_without_distant_replies(trial, algorithm, row):
    """Change only the first-round observation input. Keep the original probe counts and seed."""
    target = row["probe_dst_prefix"].split(":")[-1].rsplit(".", 1)[0] + ".2"
    end = min(
        obs["ttl"]
        for obs in trial["rounds"][0]["responses"]
        if obs["status"] == "icmp-2-3-3" and obs["sender"] == target
    )
    keep = [i for i, ttl in enumerate(row["ttls"]) if ttl <= end + 2]
    if any(ttl >= end + 2 for ttl, _ in row["ttl_pairs"]) or any(
        ttl >= end + 2 for ttl in row["link_ttls"]
    ):
        raise ValueError("This control requires all inferred links to lie inside the retained TTLs")
    trimmed = {**row, **{k: [row[k][i] for i in keep] for k in ("ttls", "list_n", "list_y")}}
    np.random.seed(trial["seed"])
    torch.manual_seed(trial["seed"])
    _, schedule, _, _ = algorithm.baywatch_statistical_guarantee(
        trimmed, 2, set(), {"l_round": set(), "ll_round": set()}
    )
    return {entry[2]: entry[3] for entry in schedule}


def replay_decision(trial, algorithm):
    first = trial["decisions"][0]
    assert first["number"] == 2
    row = first["inputs"]
    history = {"l_round": set(), "ll_round": set()}
    np.random.seed(trial["seed"])
    torch.manual_seed(trial["seed"])
    model = algorithm.process_result(row, history, 2)
    parameters = algorithm.model_construct_train_with_em(model)
    raw = algorithm.calculate_probes_for_probing(
        row["link_ttls"],
        row["links_array"],
        2,
        row["probe_dst_prefix"],
        row["ttls"],
        row["ttl_and_probes_array"],
        parameters,
        history,
    )
    scheduled = algorithm.construct_probes(raw, row, 2)
    if [list(item) for item in scheduled] != first["output"][1]:
        raise ValueError("Replayed round-two schedule differs from the saved author decision")
    planned_counts = {entry[2]: entry[3] for entry in scheduled}
    distribution = parameters[0][2]
    start = next(value[0] for key, value in model.items() if key[0] == 2)
    trimmed_counts = replay_without_distant_replies(trial, algorithm, row)
    return dict(
        trimmed_ttl2_budget=trimmed_counts[2],
        trimmed_ttl3_budget=trimmed_counts[3],
        ingress_initial_counts=json.dumps(start),
        ingress_min_p=min(distribution),
        ingress_uncapped_n=algorithm.cal_n_k(distribution, algorithm.DEFAULT_FAILURE_RATE),
        raw_ingress_budget=raw[2],
        raw_branch_budget=raw[3],
        scheduled_ingress_budget=planned_counts[2],
        scheduled_branch_budget=planned_counts[3],
    )


def analyze(directory, algorithm):
    rows = []
    for path in sorted((*directory.glob("A-*-baywatch.json.gz"), *directory.glob("A-*-baywatch_em.json.gz"))):
        trial = read(path)
        baseline = read(path.with_name(path.name.rsplit("-", 1)[0] + "-diamond_miner.json.gz"))
        if any(trial[key] != baseline[key] for key in ("seed", "parent", "children", "weights")):
            raise ValueError(f"Unpaired trials for {path}")
        measured = flow_edges(trial)
        other = flow_edges(baseline)
        observations = list(measured.values())
        if list(other) != list(measured)[: len(other)]:
            raise ValueError("Diamond-Miner did not use a prefix of the scheduled BayWatch flow IDs")
        truth = {(trial["parent"], ip) for ip, weight in zip(trial["children"], trial["weights"]) if weight}
        found = {edge for edge in observations if all(edge)}
        if found != set(map(tuple, trial["edges"])):
            raise ValueError(f"Recorded BayWatch edge set differs from packet evidence in {path}")
        if {e for e in other.values() if all(e)} != set(map(tuple, baseline["edges"])):
            raise ValueError("Recorded Diamond-Miner edge set differs from packet evidence")
        seen = set()
        first_complete = None
        for index, edge in enumerate(observations, start=1):
            seen.add(edge)
            if truth <= seen:
                first_complete = index
                break
        row = dict(
            group=trial["group"],
            target_gc=trial["target_gc"],
            repetition=trial["repetition"],
            seed=trial["seed"],
            active_edges=len(truth),
            flow_pairs=len(measured),
            incomplete_pairs=sum(not all(edge) for edge in observations),
            unexpected_pairs=sum(all(edge) and edge not in truth for edge in observations),
            diamond_flow_pairs=len(other),
            changed_same_port_pairs=sum(measured[port] != edge for port, edge in other.items()),
            matched_budget_recall=len(set(observations[: len(other)]) & truth) / len(truth),
            diamond_recall=len(set(other.values()) & truth) / len(truth),
            first_complete_flow=first_complete,
            **replay_decision(trial, algorithm),
        )
        for count in FLOW_BUDGETS:
            if count > len(observations):
                raise ValueError("Requested diagnostic budget exceeds captured flow count")
            row[f"recall_{count}"] = len(set(observations[:count]) & truth) / len(truth)
        rows.append(row)
    if len(rows) != 220:
        raise ValueError(f"Expected 220 paired A trials, found {len(rows)}")
    return rows


def plot_replay(rows, path):
    fig, ax = plt.subplots(figsize=(7.0, 3.8), layout="constrained")
    for gc, color, marker in [
        (0, "#074e70", "o"),
        (0.4, "#328754", "s"),
        (0.7, "#99527b", "^"),
        (0.9, "#bc4c13", "D"),
    ]:
        trials = [r for r in rows if r["target_gc"] == gc]
        means = [mean(r[f"recall_{n}"] for r in trials) for n in FLOW_BUDGETS]
        ax.plot(FLOW_BUDGETS, means, marker=marker, ms=4, color=color, label=f"{gc:.1f}")
    ax.set(
        xscale="log",
        xlabel="Paired flows per site (one probe at each of TTL 2 and 3)",
        ylabel="Mean active-edge recall",
        ylim=(0.33, 1.04),
    )
    ax.set_xticks(FLOW_BUDGETS, labels=FLOW_BUDGETS)
    ax.minorticks_off()
    ax.grid(axis="y", alpha=0.23)
    ax.legend(title="Target normalized GC", ncol=2, loc="lower right")
    fig.savefig(path)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Extracted formal directory from the author archive")
    parser.add_argument("output", type=Path)
    parser.add_argument("--plot", type=Path, help="Optional budget sensitivity figure")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "upstream" / "examples"))
    with TemporaryDirectory() as scratch:
        os.environ["BAYWATCH_OUTPUT_DIR"] = scratch
        from utils import algorithm_em

        torch.set_num_threads(1)
        result = analyze(args.directory, algorithm_em)
    with args.output.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=result[0])
        writer.writeheader()
        writer.writerows(result)
    if args.plot:
        plot_replay(result, args.plot)
