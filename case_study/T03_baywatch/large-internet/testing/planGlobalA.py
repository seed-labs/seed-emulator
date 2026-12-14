#!/usr/bin/env python3
"""Plan the T03 global A experiment from the AS/IX inventory. No live network I/O."""
import csv
from collections import defaultdict, deque
from functools import lru_cache
import gzip
import json
from math import gcd
from pathlib import Path
import random
from statistics import mean

from reportTopologyCoverage import buildGraph, INVENTORY

SEED = 261211
TABLE = 20319
PREFIX = "198.19.0.0/16"


def saveJson(path, value):
    """Write compressed evidence atomically."""
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", compresslevel=3) as stream:
        json.dump(value, stream, separators=(",", ":"), allow_nan=False)
    tmp.replace(path)


def readJson(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def distances(starts, successors):
    """Return minimum unweighted distances from starts, following successors."""
    found = dict.fromkeys(starts, 0)
    queue = deque(found)
    while queue:
        here = queue.popleft()
        for other in successors[here]:
            if other not in found:
                found[other] = found[here] + 1
                queue.append(other)
    return found


class GlobalTopology:
    def __init__(self):
        roles, _, all_edges = buildGraph()
        self.nodes = sorted(node for node, role in roles.items() if role != "rs")
        self.by_as = defaultdict(list)
        self.internal = defaultdict(set)
        self.external = defaultdict(set)
        self.down, self.up, self.peer = (defaultdict(set) for _ in range(3))
        self.via = defaultdict(dict)
        iface = {}
        with INVENTORY.open(newline="") as fp:
            for row in csv.DictReader(fp):
                node = row["scope"] + "/" + row["node"]
                iface[node, row["network_scope"], row["network"]] = row["address"]
        for n in self.nodes:
            self.by_as[n.split("/")[0]].append(n)
        for (u, v), (scope, dev, kind) in all_edges.items():
            if kind == "shared_ix_only":
                continue
            for n, other in ((u, v), (v, u)):
                self.via[n][other] = [iface[other, scope, dev], dev]
                (self.internal if scope != "ix" else self.external)[n].add(other)
        cfg = json.loads(INVENTORY.with_name("topology.json").read_text())
        sim = lambda a: str(cfg["assignment"][str(a)]["asn"])
        for a, b, ix, rel in cfg["quadruples"]:
            a, b = sim(a), sim(b)
            if rel == -1:
                self.down[a].add(b)
                self.up[b].add(a)
            else:
                self.peer[a].add(b)
                self.peer[b].add(a)
        for a, b, ix, rs, identity in cfg["rs_support"]:
            a, b = sim(a), sim(b)
            self.peer[a].add(b)
            self.peer[b].add(a)

    def dag(self, sink):
        """Select valley-free AS exits, then strictly decreasing intra-AS distances to those exits."""
        target_as = sink.split("/")[0]
        customer_depth = distances([target_as], self.up)
        choices = {
            a: {b for b in self.down[a] if customer_depth.get(b) == d - 1}
            for a, d in customer_depth.items()
            if d
        }
        for a in self.by_as.keys() - customer_depth.keys():
            peers = self.peer[a] & customer_depth.keys()
            if peers:
                best = min(customer_depth[b] for b in peers)
                choices[a] = {b for b in peers if customer_depth[b] == best}
        uphill = distances(set(choices) | {target_as}, self.down)
        for a, d in uphill.items():
            if d:
                choices[a] = {b for b in self.up[a] if uphill.get(b) == d - 1}
        dag = {}
        for a, nodes in self.by_as.items():
            if a == target_as:
                exits = {sink: []}
            elif a in choices:
                exits = {
                    n: sorted(b for b in self.external[n] if b.split("/")[0] in choices[a]) for n in nodes
                }
                exits = {n: bs for n, bs in exits.items() if bs}
            else:
                continue
            d = distances(exits, self.internal)
            if len(d) != len(nodes):
                raise ValueError(f"Disconnected AS {a} for {sink}")
            for n in nodes:
                dag[n] = exits[n] if n in exits else sorted(b for b in self.internal[n] if d[b] < d[n])
        return dag


def hopRange(dag, sink):
    """Minimum and maximum path length in a destination DAG, also ensuring acyclicity."""

    @lru_cache(None)
    def visit(n):
        if n == sink:
            return (0, 0)
        values = [visit(b) for b in dag[n]]
        return (1 + min(h[0] for h in values), 1 + max(h[1] for h in values))

    return {n: visit(n) for n in dag}


def weightVector(k, level, main):
    """Build integer Linux weights for a local normalized GC of level/20."""
    if k == 1:
        return [1]
    if level == 20:
        return [int(i == main) for i in range(k)]
    a, b = 20 + (k - 1) * level, 20 - level
    div = gcd(a, b)
    a, b = a // div, b // div
    if a > 256:
        b = max(1, round(256 * b / a))
        a = 256
    return [a if i == main else b for i in range(k)]


def assignLevels(routes, eligible, rng):
    shuffled = eligible.copy()
    rng.shuffle(shuffled)
    deviations = {}
    for i in range(0, len(shuffled) - 1, 2):
        u = rng.uniform(-0.85, 0.85)
        deviations[shuffled[i]] = u
        deviations[shuffled[i + 1]] = -u
    for n, route in routes.items():
        route["levels"] = [2 * g + round(2 * min(g, 10 - g) * deviations.get(n, 0)) for g in range(11)]
    gc = []
    for g in range(11):
        node_gc = []
        for n in eligible:
            local = []
            for _, opts, main in routes[n]["forward"]:
                k = len(opts)
                if k > 1:
                    w = weightVector(k, routes[n]["levels"][g], main)
                    local.append((max(w) - min(w)) / sum(w))
            node_gc.append(mean(local))
        gc.append(
            dict(
                level=g,
                configured_gc=mean(node_gc),
                all_router_gc=sum(node_gc) / len(routes),
                eligible=len(eligible),
                routers=len(routes),
                local_min=min(node_gc),
                local_max=max(node_gc),
            )
        )
    return gc


def makePlan(output):
    """Save paired randomized weights, the chosen source/destination pairs and the complete route plan."""
    topo = GlobalTopology()
    rng = random.Random(SEED)
    targets = [rng.choice(topo.by_as[a]) for a in rng.sample(sorted(topo.by_as), 8)]
    dags = [topo.dag(t) for t in targets]
    pairs = []
    sources = []
    for t, (sink, dag) in enumerate(zip(targets, dags)):
        hops = hopRange(dag, sink)
        for low, high in [(4, 7), (8, 11), (12, 16), (17, 24)]:
            candidates = sorted(
                n
                for n, (lo, hi) in hops.items()
                if low <= lo <= high
                and hi <= 30
                and n not in targets + sources
                and n.split("/")[0] != sink.split("/")[0]
            )
            if not candidates:
                raise ValueError(f"No candidate in {low}..{high} at {sink}")
            src = rng.choice(candidates)
            sources.append(src)
            pairs.append(
                dict(
                    id=len(pairs),
                    source=src,
                    sink=sink,
                    target_index=t,
                    source_ip=f"198.19.128.{len(pairs)+1}",
                    target_ip=f"198.19.{t+1}.2",
                    hops=hops[src],
                )
            )
    reverse = [topo.dag(p["source"]) for p in pairs]
    for pair, back in zip(pairs, reverse):
        # Along a measured path return replies on a reversed, valley-free subpath.
        # This bounds the return length by the selected forward path's hop limit.
        dag = dags[pair["target_index"]]
        depth = distances([pair["source"]], dag)
        parents = defaultdict(list)
        for parent in depth:
            for child in dag[parent]:
                if depth[parent] + 1 == depth[child]:
                    parents[child].append(parent)
        for child, options in parents.items():
            back[child] = sorted(options)
    routes = {}
    eligible = []
    for n in topo.nodes:
        forward = []
        for t, dag in enumerate(dags):
            if n != targets[t] and n in dag:
                opts = [topo.via[n][b] for b in dag[n]]
                forward.append([f"198.19.{t+1}.2", opts, rng.randrange(len(opts))])
        backward = []
        for p, dag in zip(pairs, reverse):
            if n != p["source"] and n in dag:
                backward.append([p["source_ip"], topo.via[n][dag[n][0]]])
        aliases = [p["source_ip"] for p in pairs if p["source"] == n]
        aliases.extend(f"198.19.{i+1}.2" for i, d in enumerate(targets) if d == n)
        routes[n] = dict(forward=forward, backward=backward, aliases=aliases)
        if any(len(opts) > 1 for _, opts, _ in forward):
            eligible.append(n)
    gc = assignLevels(routes, eligible, rng)
    saveJson(output / "plan.json.gz", dict(seed=SEED, targets=targets, pairs=pairs, routes=routes, gc=gc))
    with (output / "gc.csv").open("w", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=gc[0])
        w.writeheader()
        w.writerows(gc)
    print(
        len(topo.nodes),
        len(eligible),
        len(pairs),
        "configured GC",
        [round(p["configured_gc"], 6) for p in gc],
    )


def frozenSweep(output, reference):
    """Add WCMP profiles to the frozen equal-cost deployment, keeping all endpoint and route identities."""
    import hashlib

    plan = readJson(reference)
    if [r["level"] for r in plan["gc"]] != [0]:
        raise ValueError("Expected the frozen GC=0 endpoint plan")
    rng = random.Random(SEED)
    eligible = []
    for node, spec in sorted(plan["routes"].items()):
        if spec["levels"] != [0]:
            raise ValueError(f"Nonuniform reference at {node}")
        multipath = [route for route in spec["forward"] if len(route[1]) > 1]
        for route in multipath:
            route[2] = rng.randrange(len(route[1]))
        if multipath:
            eligible.append(node)
    plan["gc"] = assignLevels(plan["routes"], eligible, rng)
    plan["reference_sha256"] = hashlib.sha256(reference.read_bytes()).hexdigest()
    saveJson(output / "plan.json.gz", plan)
    with (output / "gc.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=plan["gc"][0])
        writer.writeheader()
        writer.writerows(plan["gc"])
    print(
        "Frozen endpoints",
        len(plan["pairs"]),
        "multipath routers",
        len(eligible),
        "configured GC",
        [round(r["configured_gc"], 6) for r in plan["gc"]],
        flush=True,
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--frozen-plan", type=Path)
    args = parser.parse_args()
    if args.frozen_plan:
        frozenSweep(args.output, args.frozen_plan)
    else:
        makePlan(args.output)
