#!/usr/bin/env python3
"""Export T03 router adjacency and map archived A replies onto it. Reads local files only.

Use a directory containing the formal A snapshots. Writes node and edge inventories and
coverage by local GC, keeping each repetition separate before averaging.
"""
import argparse
from collections import Counter, defaultdict
import csv
from itertools import combinations
import json
from pathlib import Path
from statistics import mean
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experimentSites import INVENTORY
from tc_baywatch import AUTHOR_PROBE_ORIGINS, GROUPS
from plotAuthorExperiments import audit, read, write_csv


def routerId(site):
    """Use a scope-qualified node identifier for AS routers and IX route servers."""
    return "/".join(site)


def buildGraph():
    """Build the undirected router graph from interfaces and the compiler's AS/IX peering input."""
    plan = json.loads(INVENTORY.with_name("topology.json").read_text())
    peering = defaultdict(set)
    for kind, records in (("direct_bgp", plan["quadruples"]), ("rs_allowed", plan["rs_support"])):
        for a, b, ix, *_ in records:
            ix_id = plan["assignment"][ix]["asn"]
            pair = tuple(sorted(f'{plan["assignment"][str(asn)]["asn"]}/r{ix_id}' for asn in (a, b)))
            peering[pair].add(kind)

    roles, addresses = {}, {}
    networks = defaultdict(list)
    with INVENTORY.open(newline="") as stream:
        for row in csv.DictReader(stream):
            name = routerId((row["scope"], row["node"]))
            if row["address"] in addresses or roles.setdefault(name, row["node_role"]) != row["node_role"]:
                raise ValueError(f"Conflicting interface inventory at {name}")
            addresses[row["address"]] = name
            if row["node_role"] != "rs":
                networks[row["network_scope"], row["network"]].append(name)

    edges = {}
    for (scope, network), members in networks.items():
        for pair in combinations(sorted(members), 2):
            if pair in edges or pair[0] == pair[1]:
                raise ValueError(f"Ambiguous network for adjacency {pair}")
            kind = (
                "internal" if scope != "ix" else "+".join(sorted(peering.get(pair, []))) or "shared_ix_only"
            )
            edges[pair] = (scope, network, kind)
    if not peering.keys() <= edges.keys():
        raise ValueError("Configured peering missing from interface inventory")
    for group in GROUPS:
        addresses[group.target_ip] = routerId(group.sink)
    return roles, addresses, edges


def mapReplies(trial, addresses):
    """Map actual adjacent TTL replies for each flow, including the first reply from its destination."""
    audit(trial)
    seen, edges = set(), set()
    by_port = defaultdict(dict)
    for rnd in trial["rounds"]:
        for obs in rnd["responses"]:
            if obs["status"] == "ttl-exceeded":
                ip = obs["ip"]
            elif obs["status"] == "icmp-2-3-3":
                ip = obs["sender"]
            else:
                continue
            node = addresses[ip]
            seen.add(node)
            by_port[obs["port"]][obs["ttl"]] = node
    for replies in by_port.values():
        for ttl, left in replies.items():
            right = replies.get(ttl + 1)
            if right is not None and left != right:
                edges.add(tuple(sorted((left, right))))
    return seen, edges


def collectCoverage(directory, addresses, edges):
    """Read all four A sites for each GC, method and repetition; retain packet-level evidence."""
    cohort = defaultdict(dict)
    for path in sorted(directory.glob("A-*.json.gz")):
        trial = read(path)
        method = "baywatch_em" if trial["method"] == "baywatch" else trial["method"]
        key = (trial["target_gc"], method, trial["repetition"])
        group = trial["group"]
        if group in cohort[key]:
            raise ValueError(f"Duplicate A snapshot {key} {group}")
        if method not in {"baywatch_em", "diamond_miner"}:
            raise ValueError(f"Unknown method {method} in {path}")
        nodes, observed = mapReplies(trial, addresses)
        if observed - edges.keys():
            raise ValueError(f"Unmapped router adjacencies in {path}: {observed - edges.keys()}")
        cohort[key][group] = nodes, observed
    groups = {g.name for g in GROUPS}
    reps = {rep for _, _, rep in cohort}
    expected = {(i / 10, m, r) for i in range(11) for m in ("baywatch_em", "diamond_miner") for r in reps}
    if not cohort or cohort.keys() != expected or any(names.keys() != groups for names in cohort.values()):
        raise ValueError("Incomplete GC, method, repetition or site coverage")
    return cohort


def reportCoverage(directory, output):
    """Write the full inventory with observed GC labels and per-GC router/edge coverage."""
    roles, addresses, edges = buildGraph()
    cohort = collectCoverage(directory, addresses, edges)
    configured = {edge for edge, (_, _, kind) in edges.items() if kind != "shared_ix_only"}
    test_routes = set()
    for g in GROUPS:
        hops = [(AUTHOR_PROBE_ORIGINS[g.name], g.source), (g.source, g.ingress)]
        hops.extend((g.ingress, branch) for branch in g.branches)
        hops.extend((branch, g.sink) for branch in g.branches)
        test_routes.update(tuple(sorted((routerId(a), routerId(b)))) for a, b in hops)
    if not test_routes <= edges.keys():
        raise ValueError("A test route spans routers without a shared experiment network")
    experiment_edges = configured | test_routes
    routers = {name for name, role in roles.items() if role != "rs"}
    labels = defaultdict(set)
    by_gc = defaultdict(list)
    for (gc, method, rep), sites in sorted(cohort.items()):
        nodes = set.union(*(n for n, _ in sites.values()))
        observed = set.union(*(e for _, e in sites.values()))
        for item in nodes | observed:
            labels[item, method].add(gc)
        by_gc[gc, method].append(
            (
                len(nodes & routers),
                len(observed & configured),
                len(observed & experiment_edges),
                len(observed),
            )
        )

    def observations(item):
        return {
            f"{m}_observed_gc": " ".join(f"{gc:.1f}" for gc in sorted(labels.get((item, m), [])))
            for m in ("baywatch_em", "diamond_miner")
        }

    output.mkdir(parents=True, exist_ok=True)
    ingress = {routerId(g.ingress): g.name for g in GROUPS}
    scored = {tuple(sorted((routerId(g.ingress), routerId(b)))): g.name for g in GROUPS for b in g.branches}
    degree = Counter(node for pair in configured for node in pair)
    write_csv(
        output / "nodes.csv",
        [
            dict(
                node=name,
                role=role,
                configured_neighbors=degree[name],
                local_gc_site=ingress.get(name, ""),
                **observations(name),
            )
            for name, role in sorted(roles.items())
        ],
    )
    write_csv(
        output / "edges.csv",
        [
            dict(
                router_a=a,
                router_b=b,
                network_scope=scope,
                network=net,
                relation=kind,
                in_configured_graph=int((a, b) in configured),
                in_test_routes=int((a, b) in test_routes),
                in_experiment_graph=int((a, b) in experiment_edges),
                local_scored_site=scored.get((a, b), ""),
                **observations((a, b)),
            )
            for (a, b), (scope, net, kind) in sorted(edges.items())
        ],
    )
    summary = []
    for (gc, method), rows in sorted(by_gc.items()):
        n, cfg, experiment, l2 = map(mean, zip(*rows))
        summary.append(
            dict(
                local_target_gc=gc,
                method=method,
                repetitions=len(rows),
                routers_seen_mean=n,
                routers_total=len(routers),
                router_coverage=n / len(routers),
                configured_edges_seen_mean=cfg,
                configured_edges_total=len(configured),
                configured_edge_coverage=cfg / len(configured),
                experiment_edges_seen_mean=experiment,
                experiment_edges_total=len(experiment_edges),
                experiment_edge_coverage=experiment / len(experiment_edges),
                shared_segment_edges_seen_mean=l2,
                shared_segment_edges_total=len(edges),
                shared_segment_coverage=l2 / len(edges),
            )
        )
    write_csv(output / "coverage-by-local-gc.csv", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Directory of unpacked A-*.json.gz snapshots")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    reportCoverage(args.directory, args.output)
