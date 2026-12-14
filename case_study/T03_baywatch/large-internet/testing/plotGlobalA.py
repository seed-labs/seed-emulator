#!/usr/bin/env python3
"""Audit the full T03 experiment A captures and plot paired whole-topology Recall."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
from statistics import mean

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter
import yaml

from planGlobalA import readJson, weightVector
from reportTopologyCoverage import buildGraph

METHODS = {
    "baywatch_em": ("BayWatch EM", "#116892", "o"),
    "diamond_miner": ("Diamond-Miner", "#bf581b", "s"),
}


def write_rows(path, rows):
    with path.open("w", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def loopbacks(manifest):
    prefix = "org.seedsecuritylabs.seedemu.meta."
    addresses = {}
    with manifest.open() as stream:
        for doc in yaml.load_all(stream, Loader=yaml.CSafeLoader):
            if doc and doc.get("kind") == "Deployment":
                meta = doc["spec"]["template"]["metadata"]["annotations"]
                if prefix + "loopback_addr" in meta:
                    addresses[meta[prefix + "loopback_addr"]] = (
                        f'{meta[prefix+"asn"]}/{meta[prefix+"nodename"]}'
                    )
    return addresses


def edge(a, b):
    return (a, b) if a < b else (b, a)


def supported(plan, pair, level, addresses, routes):
    """Exactly reachable routers and links at schedulable TTLs 2..32."""
    nodes, links = set(), set()
    frontier = {pair["source"]}
    target = pair["target_ip"]
    for ttl in range(1, 33):
        following = set()
        for here in frontier:
            if here == pair["sink"]:
                continue
            choices, main = routes[here, target]
            weights = weightVector(len(choices), plan["routes"][here]["levels"][level], main)
            for (via, dev), w in zip(choices, weights):
                if w:
                    child = addresses[via]
                    following.add(child)
                    if ttl >= 3:
                        links.add(edge(here, child))
        if ttl >= 2:
            nodes.update(following)
        frontier = following
        if not frontier:
            break
    return nodes, links


def observe(trial, pair, addresses):
    """Require same five-tuple and consecutive TTLs for every link witness."""
    flows = defaultdict(dict)
    conflicts = set()
    nodes, links, unknown = set(), set(), set()
    statuses = Counter()
    total = 0
    for r in trial["rounds"]:
        scheduled = sum(
            max(0, current - previous)
            for row in r["plan"]
            for _, current, previous in row["probes_per_ttl"]
        )
        if scheduled != r["sent"] or scheduled != len(r["responses"]):
            raise ValueError(f"Schedule/capture mismatch in {trial['measurement_id']}")
        total += scheduled
        for obs in r["responses"]:
            status = obs["status"]
            statuses[status] += 1
            if status == "ttl-exceeded":
                ip = obs["ip"]
            elif status == "icmp-2-3-3" and obs["sender"] == pair["target_ip"]:
                ip = obs["sender"]
            else:
                continue
            if ip not in addresses:
                unknown.add(ip)
                continue
            node = addresses[ip]
            flow = flows[obs["port"]]
            if flow.setdefault(obs["ttl"], node) != node:
                conflicts.add((obs["port"], obs["ttl"]))
            nodes.add(node)
    if total != trial["probes"] or trial["stop"] != "empty_probe_schedule" or trial["rounds"][-1]["sent"]:
        raise ValueError(f"Incomplete capture {trial['measurement_id']}")
    for port, replies in flows.items():
        for ttl, near in replies.items():
            far = replies.get(ttl + 1)
            if (
                far is not None
                and near != far
                and (port, ttl) not in conflicts
                and (port, ttl + 1) not in conflicts
            ):
                links.add(edge(near, far))
    database_links = {
        edge(addresses[a], addresses[b])
        for a, b in trial["edges"]
        if a in addresses and b in addresses and addresses[a] != addresses[b]
    }
    return nodes, links, statuses, unknown, database_links, len(conflicts)


def figure(summary, output, scope="global"):
    key_prefix, name, heading, denominators = {
        "global": (
            "",
            "A-global-recall",
            "Recall across the 100-AS topology",
            ("routers", "configured_edges"),
        ),
        "baseline": (
            "baseline_",
            "A-baseline-recall",
            "Recall on the fixed GC = 0 path inventory",
            ("baseline_nodes", "baseline_edges"),
        ),
        "active": (
            "active_",
            "A-observable-recall",
            "Diagnostic: discovery among paths active at each GC",
            None,
        ),
    }[scope]
    fig, axes = plt.subplots(1, 2, figsize=(10, 4.2), sharex=True, layout="constrained")
    for i, (ax, item, title) in enumerate(zip(axes, ("node", "edge"), ("Routers", "Links"))):
        key = key_prefix + item + "_recall"
        for method, (label, color, marker) in METHODS.items():
            rows = [r for r in summary if r["method"] == method]
            x = [r["configured_gc"] for r in rows]
            ax.fill_between(
                x, [r[key + "_min"] for r in rows], [r[key + "_max"] for r in rows], color=color, alpha=0.13
            )
            ax.plot(
                x,
                [r[key] for r in rows],
                label=label,
                color=color,
                marker=marker,
                linewidth=1.8,
                markersize=4.8,
                markerfacecolor="white",
                linestyle="-" if method == "baywatch_em" else "--",
            )
        if denominators:
            title += f"  ·  fixed denominator {summary[0][denominators[i]]:,}"
        ax.set_title(title, loc="left")
        ax.set_xlabel("Mean configured GC of multipath routers")
        ax.yaxis.set_major_formatter(PercentFormatter(1, decimals=2 if scope == "global" else 0))
        ax.set_xticks([n / 10 for n in range(11)])
        ax.tick_params(axis="x", labelsize=8)
        if scope != "global":
            ax.set_ylim(top=1.015)
        ax.grid(axis="y", alpha=0.22)
        ax.spines[["right", "top"]].set_visible(False)
    axes[0].legend(loc="best", frameon=False)
    fig.supxlabel(
        "32 fixed source–destination pairs  •  Lines: five-run means  •  Shading: run minima to maxima",
        fontsize=9,
        color="#49566a",
    )
    fig.suptitle(
        heading,
        x=0.02,
        ha="left",
        fontweight="bold",
    )
    for ext in ("pdf", "png"):
        fig.savefig(output / f"{name}.{ext}", dpi=175)
    plt.close(fig)


def summarize(directory, output, manifest, repetitions):
    plan = readJson(directory / "plan.json.gz")
    roles, addresses, inventory = buildGraph()
    routers = {n for n, role in roles.items() if role != "rs"}
    configured = {e for e, (_, _, kind) in inventory.items() if kind != "shared_ix_only"}
    addresses.update(loopbacks(manifest))
    for pair in plan["pairs"]:
        addresses[pair["source_ip"]] = pair["source"]
        addresses[pair["target_ip"]] = pair["sink"]
    routes = {
        (n, addr): (opts, main)
        for n, spec in plan["routes"].items()
        for addr, opts, main in spec["forward"]
    }
    output.mkdir(parents=True, exist_ok=True)
    per_trial, groups, uuids = [], [], set()
    discovery = defaultdict(Counter)
    baseline = {p["id"]: supported(plan, p, 0, addresses, routes) for p in plan["pairs"]}
    baseline_nodes, baseline_edges = (set.union(*(v[i] for v in baseline.values())) for i in range(2))
    for profile in plan["gc"]:
        level = profile["level"]
        by_pair = (
            baseline
            if level == 0
            else {p["id"]: supported(plan, p, level, addresses, routes) for p in plan["pairs"]}
        )
        for pid, (pn, pe) in by_pair.items():
            if not pn <= baseline[pid][0] or not pe <= baseline[pid][1]:
                raise ValueError(f"Active paths exceed fixed reference for pair {pid} at level {level}")
        support_nodes, support_edges = (set.union(*(v[i] for v in by_pair.values())) for i in range(2))
        if not support_nodes <= routers or not support_edges <= configured:
            raise ValueError("Active forwarding graph falls outside inventory")
        for method in METHODS:
            for rep in range(repetitions):
                nodes, edges, database_edges, packets = set(), set(), set(), 0
                for p in plan["pairs"]:
                    pid = p["id"]
                    trial = readJson(
                        directory / "trials" / f"{level:02d}-{pid:02d}-{rep:02d}-{method}.json.gz"
                    )
                    if (level, pid, rep, method, 1211000 + 100 * pid + rep) != tuple(
                        trial[k] for k in ("level", "pair", "rep", "method", "seed")
                    ):
                        raise ValueError("Capture identity mismatch")
                    if trial["measurement_id"] in uuids:
                        raise ValueError("Reused measurement UUID")
                    uuids.add(trial["measurement_id"])
                    n, e, status, unknown, db_links, conflicts = observe(trial, p, addresses)
                    pn, pe = by_pair[pid]
                    if unknown or n - pn:
                        raise ValueError(
                            f"Unmapped or off-path reply in {trial['measurement_id']}: {unknown}, {n-pn}"
                        )
                    confirmed = e & pe
                    database_edges.update(confirmed & db_links)
                    nodes.update(n)
                    edges.update(confirmed)
                    packets += trial["probes"]
                    per_trial.append(
                        dict(
                            level=level,
                            method=method,
                            rep=rep,
                            pair=pid,
                            measurement_id=trial["measurement_id"],
                            probes=trial["probes"],
                            sending_rounds=sum(r["sent"] > 0 for r in trial["rounds"]),
                            nodes=len(n),
                            edges=len(confirmed),
                            conflicting_flow_ttls=conflicts,
                            witnessed_edges=len(e),
                            witnessed_outside_path=len(e - pe),
                            db_outside_path=len(db_links - pe),
                            timeouts=status["timeout"],
                            statuses=json.dumps(status, sort_keys=True),
                            db_edges=len(db_links),
                            db_only=len(db_links - e),
                            witness_only=len(e - db_links),
                        )
                    )
                for obj in nodes | edges:
                    discovery[obj][level, method] += 1
                groups.append(
                    dict(
                        configured_gc=profile["configured_gc"],
                        all_router_gc=profile["all_router_gc"],
                        method=method,
                        rep=rep,
                        nodes=len(nodes),
                        edges=len(edges),
                        probes=packets,
                        database_edges=len(database_edges),
                        database_edge_recall=len(database_edges) / len(configured),
                        active_nodes=len(support_nodes),
                        active_edges=len(support_edges),
                        node_recall=len(nodes) / len(routers),
                        edge_recall=len(edges) / len(configured),
                        baseline_nodes=len(baseline_nodes),
                        baseline_edges=len(baseline_edges),
                        baseline_node_recall=len(nodes) / len(baseline_nodes),
                        baseline_edge_recall=len(edges) / len(baseline_edges),
                        active_node_recall=len(nodes) / len(support_nodes),
                        active_edge_recall=len(edges) / len(support_edges),
                    )
                )
    summary = []
    for profile in plan["gc"]:
        for method in METHODS:
            rows = [
                r
                for r in groups
                if r["configured_gc"] == profile["configured_gc"] and r["method"] == method
            ]
            info = dict(
                configured_gc=profile["configured_gc"],
                all_router_gc=profile["all_router_gc"],
                method=method,
                pairs=len(plan["pairs"]),
                repetitions=repetitions,
                routers=len(routers),
                configured_edges=len(configured),
                baseline_nodes=len(baseline_nodes),
                baseline_edges=len(baseline_edges),
            )
            for k in (
                "active_nodes",
                "active_edges",
                "nodes",
                "edges",
                "probes",
                "database_edges",
                "database_edge_recall",
                "node_recall",
                "edge_recall",
                "baseline_node_recall",
                "baseline_edge_recall",
                "active_node_recall",
                "active_edge_recall",
            ):
                values = [r[k] for r in rows]
                info[k] = mean(values)
                if "recall" in k:
                    info[k + "_min"], info[k + "_max"] = min(values), max(values)
            summary.append(info)
    write_rows(output / "A-global-trials.csv", per_trial)
    write_rows(output / "A-global-repetitions.csv", groups)
    write_rows(output / "A-global-summary.csv", summary)
    for items, name, reference in (
        (routers, "routers", baseline_nodes),
        (configured, "links", baseline_edges),
    ):
        write_rows(
            output / f"A-global-{name}.csv",
            [
                dict(
                    item=" ".join(obj) if isinstance(obj, tuple) else obj,
                    in_fixed_pair_baseline=int(obj in reference),
                    **{
                        f"{method}_g{g:02}": discovery[obj][g, method]
                        for g in range(11)
                        for method in METHODS
                    },
                )
                for obj in sorted(items)
            ],
        )
    figure(summary, output)
    figure(summary, output, scope="baseline")
    figure(summary, output, scope="active")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--repetitions", type=int, default=5)
    args = parser.parse_args()
    summarize(args.directory, args.output, args.manifest, args.repetitions)
