#!/usr/bin/env python3
"""Cut 100 B78 transit ASes and apply 50 distinct A64 Topology Zoo backbones.

Read the adjacent B78 source snapshot and write topology.json and both CSVs
to the topology directory after rendering with the case-studies SeedEMU package.
"""

import argparse
import csv
import gzip
from collections import Counter, defaultdict
from importlib import resources
from importlib.metadata import version
from ipaddress import IPv4Network
import json
from pathlib import Path
from random import Random
import sys

HERE = Path(__file__).resolve().parent
REPO = next(p for p in HERE.parents if (p / "seedemu").is_dir() and (p / "setup.py").is_file())
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE.parent))

import topohub
from seedemu.utilities import TopoHubTopology

from buildEmulator import buildEmulator

SEED = 42
PLANES = 2


def _finish(plan, direct, support):
    """Store direct quadruples and exact RS support; derive triples and workload counts."""
    plan["quadruples"] = sorted(direct)
    plan["rs_support"] = sorted(support, key=lambda e: (e[2], e[4], e[0], e[1]))
    groups = defaultdict(set)
    for a, b, ix, rs, identity in plan["rs_support"]:
        groups[ix, identity, rs].update((a, b))
    ordered = sorted(groups, key=lambda g: (g[0], g[1]))
    plan["rs_triples"] = [
        [sorted(groups[ix, identity, rs]), ix, rs] for ix, identity, rs in ordered
    ]
    plan["rs_identities"] = [identity for ix, identity, rs in ordered]
    pops = sum(len(v) for v in plan["transit_pops"].values())
    stubs = len(plan["stub_asns"])
    servers = len({ix for ix, _, _ in groups})
    plan["counts"] = dict(
        transit_pops=pops,
        stub_routers=stubs,
        stub_hosts=stubs,
        route_servers=servers,
        containers=pops + 2 * stubs + servers,
    )
    return plan


def cut(source):
    """Take whole ASes in B78 Tier-1 customer BFS order and retain induced peerings."""
    selected = set(source["roots"])
    children = defaultdict(set)
    for provider, customer, _, rel in source["quadruples"]:
        if rel == -1:
            children[provider].add(customer)
    transit = {int(a) for a in source["transit_pops"]}
    frontier = selected.copy()
    while len(selected) < 100:
        layer = (set().union(*(children[a] for a in frontier)) & transit) - selected
        if not layer:
            raise ValueError("Fewer than 100 transit ASes reachable from the roots")
        frontier = set(sorted(layer)[:100 - len(selected)])
        selected.update(frontier)
    pops = {str(a): source["transit_pops"][str(a)] for a in sorted(selected)}
    ixes = set().union(*pops.values())
    plan = dict(format=source["format"], algorithm="transit-as-bfs", roots=source["roots"],
                transit_pops=pops, requested_pops=sum(map(len, pops.values())),
                stub_asns=[], stub_placements=[], max_fixed_id=source["max_fixed_id"],
                assignment={k: source["assignment"][k] for k in sorted(pops.keys() | ixes)},
                ix_geography={k: source["ix_geography"][k] for k in sorted(ixes)})

    def within(rows):
        return [row for row in rows if row[0] in selected and row[1] in selected]

    plan["unlocated_transit_pairs"] = within(source["unlocated_transit_pairs"])
    return _finish(plan, within(source["quadruples"]), within(source["rs_support"]))


def select_backbones(plan):
    """Match distinct connected Zoo shapes to ASes, preferring the nearest fitting size."""
    catalog = {}
    for entry in resources.files("topohub").joinpath("data", "topozoo").iterdir():
        if entry.name.endswith(".json"):
            key = "topozoo/" + entry.name[:-5]
            try:
                sites, links = TopoHubTopology._read_graph(topohub.get(key))
            except (KeyError, TypeError, ValueError):
                continue
            catalog[key] = (len(sites), len(links))
    rng = Random(SEED)
    order = sorted(map(int, plan["transit_pops"]))
    rng.shuffle(order)
    used_shapes = set()
    systems = {}
    pool_sizes = {}
    core_count = 0
    for asn in order:
        a = str(asn)
        rows = [plan["ix_geography"][ix] for ix in plan["transit_pops"][a]]
        if any(r["latitude"] is None or r["longitude"] is None for r in rows):
            continue
        nsites = len({TopoHubTopology._site_location(r["latitude"], r["longitude"]) for r in rows})
        fits = [k for k, shape in catalog.items() if shape[0] >= nsites and shape not in used_shapes]
        if not fits:
            continue
        smallest = min(catalog[k][0] for k in fits)
        key = rng.choice(sorted(k for k in fits if catalog[k][0] == smallest))
        sites, edges = catalog[key]
        used_shapes.add((sites, edges))
        systems[a] = {"dataset": key}
        core_count += PLANES * sites
        # Two edge uplinks per IX, one cross-plane link per site, two per Zoo edge.
        links = 2 * len(rows) + sites + 2 * edges
        # A64 reserves the first /24 of pools at least as large as /16.
        blocks = links + int(links >= 256)
        pool_sizes[a] = 1 << (blocks - 1).bit_length()
        if len(systems) == 50:
            break
    if len(systems) != 50:
        raise ValueError("Unable to match 50 distinct, sufficiently large Zoo graphs")
    space = IPv4Network("100.64.0.0/10")
    start = int(space.network_address)
    for a in sorted(systems, key=lambda a: (-pool_sizes[a], int(a))):
        size = pool_sizes[a]
        subnet = IPv4Network((start, 24 - (size.bit_length() - 1)))
        if not subnet.subnet_of(space):
            raise ValueError("Zoo link address space exhausted")
        systems[a]["internal_pool"] = str(subnet)
        start += subnet.num_addresses
    plan["topohub"] = dict(seed=SEED, plane_num=PLANES, version=version("topohub"), systems=systems)
    plan["counts"]["core_routers"] = core_count
    plan["counts"]["containers"] += core_count


def inventory(emu, plan):
    """Check rendered node roles, internal adjacencies and retained IX attachments."""
    base = emu.getLayer("Base")
    totals = Counter()
    rows = []
    for a, ixes in plan["transit_pops"].items():
        system = base.getAutonomousSystem(plan["assignment"][a]["asn"])
        backbone = system.getTopologyplan()
        sites = len(backbone["pops"]) if backbone else 0
        cores = set(backbone["cores"]) if backbone else set()
        borders = {f'r{plan["assignment"][ix]["asn"]}' for ix in ixes}
        if set(system.getRouters()) != borders | cores:
            raise ValueError(f"Router inventory differs in AS{a}")
        for ix in ixes:
            ix_id = plan["assignment"][ix]["asn"]
            router = system.getRouter(f"r{ix_id}")
            attached = [i.getNet() for i in router.getInterfaces() if i.getNet().getRegistryInfo()[0] == "ix"]
            if attached != [base.getInternetExchange(ix_id).getPeeringLan()]:
                raise ValueError(f"IX attachment differs for AS{a} at {ix}")
        if backbone:
            source_sites, source_links = TopoHubTopology._read_graph(topohub.get(backbone["dataset"]))
            if (set(backbone["pops"]) != set(source_sites) or backbone["pop_links"] != source_links
                    or set(backbone["edge_to_pop"]) != borders or len(cores) != PLANES * sites
                    or len(system.getNetworks()) != len(backbone["links"])):
                raise ValueError(f"Zoo graph or IX mapping differs in AS{a}")
        totals.update(border=len(borders), core=len(cores))
        rows.append((int(a), system.getAsn(), backbone["dataset"] if backbone else "B78",
                     sites, len(borders), len(cores), len(system.getRouters())))
    registered = Counter(kind for _, kind, _ in emu.getRegistry().getAll())
    counts = plan["counts"]
    if (len(rows) != 100 or totals["border"] != registered["brdnode"]
            or totals.total() != registered["rnode"] or registered["hnode"]
            or registered["rs"] != counts["route_servers"]
            or emu.getRegistry().getNodeCount() != counts["containers"]):
        raise ValueError(f"Rendered inventory differs from the cut: {registered}")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=HERE / "topology_25000.json.gz")
    parser.add_argument("--output-dir", type=Path, default=HERE)
    args = parser.parse_args()
    opener = gzip.open if args.source.suffix == ".gz" else open
    with opener(args.source, "rt", encoding="utf-8") as stream:
        plan = cut(json.load(stream))
    select_backbones(plan)
    emu = buildEmulator(plan)
    emu.render()
    rows = inventory(emu, plan)
    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    (out / "topology.json").write_text(json.dumps(plan, ensure_ascii=False, separators=(",", ":")) + "\n")
    with (out / "as_inventory.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("original_asn", "simulation_asn", "topology", "zoo_sites", "ix_routers",
                         "core_routers", "total_as_routers"))
        writer.writerows(rows)
    with (out / "interfaces.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("scope", "node_role", "node", "zoo_site", "network_scope", "network", "prefix", "address"))
        for (scope, kind, name), node in sorted(emu.getRegistry().getAll().items()):
            if kind in ("rnode", "rs"):
                role = node.getRegistryInfo()[1]
                site = node.getLabel().get("topology.pop", "")
                for iface in node.getInterfaces():
                    net = iface.getNet()
                    writer.writerow((scope, role, name, site, net.getRegistryInfo()[0], net.getName(),
                                     net.getPrefix(), iface.getAddress()))
    print(json.dumps(plan["counts"]))


if __name__ == "__main__":
    main()
