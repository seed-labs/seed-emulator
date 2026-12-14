#!/usr/bin/env python3
"""Choose fixed probe pairs for GC=0 from the policy DAGs, scoring same-flow TTLs 2..32."""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from functools import lru_cache
import heapq
from ipaddress import IPv4Address
import json
import multiprocessing
from pathlib import Path
import random

from planGlobalA import GlobalTopology, SEED, hopRange, saveJson
from plotGlobalA import edge


def write_rows(path, fields, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


class Inventory:
    def __init__(self):
        self.topo = GlobalTopology()
        self.nodes = self.topo.nodes
        self.node_id = {n: i for i, n in enumerate(self.nodes)}
        self.edges = sorted({edge(a, b) for a in self.nodes for b in self.topo.via[a]})
        self.edge_bits = {e: 1 << i for i, e in enumerate(self.edges, len(self.nodes))}
        self.node_bits = {n: 1 << i for n, i in self.node_id.items()}


def sink_candidates(idx):
    """Sample long paths and construct terminal-edge witnesses; also compute the all-source ceiling."""
    inv = INVENTORY
    sink = inv.nodes[idx]
    rng = random.Random(SEED + idx)
    dag = inv.topo.dag(sink)
    hops = hopRange(dag, sink)
    allowed = {n for n, (_, hi) in hops.items() if hi <= 32}
    parents = defaultdict(list)
    for n in sorted(allowed):
        for ch in dag[n]:
            parents[ch].append(n)

    @lru_cache(None)
    def downstream(n):
        mask = inv.node_bits[n]
        for ch in dag[n]:
            mask |= inv.edge_bits[edge(n, ch)] | downstream(ch)
        return mask

    def coverage(source):
        mask = 0
        for first in dag[source]:
            for second in dag[first]:
                mask |= downstream(second)
        return mask

    sources = set()
    for near in parents[sink]:
        # A terminal edge needs two preceding hops to produce adjacent TTL 2 and 3 replies.
        candidates = sorted({s for parent in parents[near] for s in parents[parent]})
        sources.update(rng.sample(candidates, min(3, len(candidates))))
    for low, high in ((3, 7), (8, 15), (16, 32)):
        candidates = sorted(n for n in allowed if low <= hops[n][0] <= high)
        local = [n for n in candidates if n.split("/")[0] == sink.split("/")[0]]
        sources.update(rng.sample(candidates, min(14, len(candidates))))
        sources.update(rng.sample(local, min(10, len(local))))
    pairs = [(inv.node_id[n], idx, coverage(n)) for n in sorted(sources)]
    # For each edge possible under this policy, remember a source that places its near end at TTL 2.
    witnesses = []
    ceiling = 0
    any_hop = 0
    ttl_one = 0
    uncapped = 0
    all_parents = defaultdict(list)
    for n, children in dag.items():
        for child in children:
            all_parents[child].append(n)
    for near, children in dag.items():
        any_hop |= inv.node_bits[near]
        for child in children:
            any_hop |= inv.edge_bits[edge(near, child)]
        # TTL 1 would witness an outgoing edge if its near router can be a first hop.
        if parents[near]:
            for child in children:
                ttl_one |= inv.edge_bits[edge(near, child)]
        # Ignoring the maximum source-to-sink hop limit isolates the minimum-TTL constraint.
        if any(all_parents[p] for p in all_parents[near]):
            for child in children:
                uncapped |= inv.edge_bits[edge(near, child)]
        ancestor = next((parents[p][0] for p in parents[near] if parents[p]), None)
        if ancestor is None:
            continue
        ceiling |= inv.node_bits[near]
        for child in children:
            key = edge(near, child)
            ceiling |= inv.edge_bits[key] | inv.node_bits[child]
            witnesses.append((key, inv.node_id[ancestor], idx))
    return pairs, ceiling, any_hop, witnesses, ttl_one, uncapped


def greedy(candidates):
    """Lazy greedy set cover. Nodes and edges each earn one point once across the whole cohort."""
    heap = [(-mask.bit_count(), src, dst, mask) for src, dst, mask in candidates if mask]
    heapq.heapify(heap)
    covered = 0
    selected = []
    while heap:
        _, src, dst, mask = heapq.heappop(heap)
        gain = (mask & ~covered).bit_count()
        if not gain:
            continue
        if heap and gain < -heap[0][0]:
            heapq.heappush(heap, (-gain, src, dst, mask))
            continue
        selected.append((src, dst))
        covered |= mask
    return selected, covered


def path_spec(inv, source, sink, dag):
    reachable = {source}
    frontier = {source}
    node_mask = link_mask = 0
    reverse = defaultdict(set)
    for ttl in range(1, 33):
        following = set()
        for here in sorted(frontier):
            for child in dag[here]:
                following.add(child)
                if child not in reachable:
                    reverse[child].add(here)
                if ttl >= 3:
                    link_mask |= inv.edge_bits[edge(here, child)]
        if ttl >= 2:
            for n in following:
                node_mask |= inv.node_bits[n]
        reachable.update(following)
        frontier = following
        if not frontier:
            break
    return reachable, reverse, node_mask, link_mask


def write_plan(directory, inv, selected, prior_targets=()):
    """Assign stable aliases and compile every positive-weight branch for selected sources."""
    routes = {n: dict(forward=[], backward=[], aliases=[], levels=[0]) for n in inv.nodes}
    rows = []
    pairs = []
    scoped = defaultdict(list)
    for pid, (src, dst) in enumerate(selected):
        scoped[dst].append((pid, src))
    target_names = list(prior_targets) + sorted(scoped.keys() - set(prior_targets))
    for t, dst in enumerate(target_names):
        sink = inv.nodes[dst]
        target = str(IPv4Address("198.19.0.1") + t)
        dag = inv.topo.dag(sink)
        hs = hopRange(dag, sink)
        routes[sink]["aliases"].append(target)
        forward = set()
        for pid, src in scoped[dst]:
            source = inv.nodes[src]
            origin = str(IPv4Address("198.19.128.1") + pid)
            reachable, reverse, nm, em = path_spec(inv, source, sink, dag)
            forward.update(reachable)
            for n, ps in reverse.items():
                routes[n]["backward"].append([origin, inv.topo.via[n][min(ps)]])
            routes[source]["aliases"].append(origin)
            pair = dict(
                id=pid,
                source=source,
                sink=sink,
                source_ip=origin,
                target_ip=target,
                target_index=t,
                hops=list(hs[source]),
            )
            pairs.append(pair)
            rows.append(
                dict(
                    id=pid,
                    source=source,
                    sink=sink,
                    source_ip=origin,
                    target_ip=target,
                    min_hops=hs[source][0],
                    max_hops=hs[source][1],
                    observable_nodes=nm.bit_count(),
                    observable_edges=em.bit_count(),
                )
            )
        for n in sorted(forward - {sink}):
            routes[n]["forward"].append([target, [inv.topo.via[n][ch] for ch in dag[n]], 0])
    # The probe plane is sparse: install every legal branch reached from a selected source.
    pairs.sort(key=lambda p: p["id"])
    saveJson(
        directory / "plan.json.gz",
        dict(
            seed=SEED,
            gc=[dict(level=0, configured_gc=0.0)],
            pairs=pairs,
            targets=[inv.nodes[i] for i in target_names],
            routes=routes,
        ),
    )
    write_rows(directory / "endpoints.csv", rows[0].keys(), sorted(rows, key=lambda r: r["id"]))

    return pairs


def make_plan(directory, parallel):
    global INVENTORY
    inv = INVENTORY = Inventory()
    candidates = []
    witnesses = {}
    ceiling = physical_routes = ttl_one = uncapped = 0
    with ProcessPoolExecutor(parallel, mp_context=multiprocessing.get_context("fork")) as pool:
        for rows, possible, on_path, examples, earlier_start, no_hop_cap in pool.map(
            sink_candidates, range(len(inv.nodes)), chunksize=6
        ):
            candidates.extend(rows)
            ceiling |= possible
            physical_routes |= on_path
            ttl_one |= earlier_start
            uncapped |= no_hop_cap
            for key, src, dst in examples:
                witnesses.setdefault(key, (src, dst))
    initial_count = len(candidates)
    selected, covered = greedy(candidates)
    del candidates
    # Fill coverage gaps in the sampled pool with exact witnesses from the same DAGs.
    supplements = defaultdict(set)
    for key, (src, dst) in witnesses.items():
        if not covered & inv.edge_bits[key]:
            supplements[dst].add(src)
    for dst, srcs in sorted(supplements.items()):
        dag = inv.topo.dag(inv.nodes[dst])
        for src in sorted(srcs):
            _, _, nm, em = path_spec(inv, inv.nodes[src], inv.nodes[dst], dag)
            if (em | nm) & ~covered:
                selected.append((src, dst))
                covered |= em | nm
    pairs = write_plan(directory, inv, selected)
    fullmask = (1 << len(inv.nodes)) - 1

    def counts(mask):
        return dict(nodes=(mask & fullmask).bit_count(), edges=(mask >> len(inv.nodes)).bit_count())

    inventory_rows = []
    for item, bit in list(inv.node_bits.items()) + list(inv.edge_bits.items()):
        isedge = isinstance(item, tuple)
        inventory_rows.append(
            dict(
                kind="edge" if isedge else "node",
                item=" ".join(item) if isedge else item,
                on_any_policy_path=int(bool(bit & physical_routes)),
                any_pair_observable=int(bool(bit & ceiling)),
                selected_observable=int(bool(bit & covered)),
                edge_observable_from_ttl1=int(bool(bit & ttl_one)) if isedge else "",
                edge_observable_without_max_hops=int(bool(bit & uncapped)) if isedge else "",
            )
        )
    write_rows(directory / "inventory.csv", inventory_rows[0].keys(), inventory_rows)
    stats = dict(
        candidates=initial_count,
        pairs=len(selected),
        sources=len({s for s, _ in selected}),
        sinks=len({t for _, t in selected}),
        total=dict(nodes=len(inv.nodes), edges=len(inv.edges)),
        any_policy=counts(physical_routes),
        any_pair=counts(ceiling),
        selected=counts(covered),
        ttl1_edges=counts(ttl_one)["edges"],
        uncapped_edges=counts(uncapped)["edges"],
        max_hops=max(p["hops"][1] for p in pairs),
    )
    (directory / "selection.json").write_text(json.dumps(stats, indent=2) + "\n")
    print(json.dumps(stats), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--parallel", type=int, default=16)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    make_plan(args.directory, args.parallel)
