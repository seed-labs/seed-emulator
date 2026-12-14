"""Build a BIRD SeedEMU emulator from a portable K17 topology JSON for either compiler.

Only the compiler entry points write build contexts and manifests, under a new output directory.
"""

from __future__ import annotations

from collections import defaultdict
from ipaddress import IPv4Network

from seedemu.core import Emulator
from seedemu.layers import Base, Ebgp, Ibgp, Ospf, PeerRelationship, Routing
from seedemu.layers._bgp_metadata import (
    ensure_bird_bgp_base,
    get_bgp_sessions,
    render_bird_protocol_body,
)


class PairRouting(Routing):
    """Project the input RS support pairs onto one logical BIRD route server per active IX."""

    def __init__(self, sources):
        super().__init__(loopback_range="10.0.0.0/9")
        self.sources = sources
        self.ibgpHopLimits = {}

    def _render_bird_control_plane(self, router):
        """Apply IX export filters and allow distant iBGP clients to reach their reflector."""
        is_rs = router.getRegistryInfo()[1] == "rs"
        hop_limits = self.ibgpHopLimits.get((router.getAsn(), router.getName()), {})
        if not is_rs and not hop_limits:
            return super()._render_bird_control_plane(router)
        if not is_rs:
            self._render_bird_ospf(router)
        ensure_bird_bgp_base(router, include_tables=not is_rs)
        for session in get_bgp_sessions(router):
            body = render_bird_protocol_body(session)
            if is_rs:
                allowed = self.sources[session["local_asn"], session["peer_asn"]]
                if not allowed or body.count("export all;") != 1:
                    raise ValueError("unexpected route server session template or empty allow-list")
                acl = ", ".join(sorted(allowed))
                body = body.replace("export all;", f"export where from ~ [ {acl} ];")
            elif session["name"] in hop_limits:
                body = f"    multihop {hop_limits[session['name']]};\n" + body
            router.addProtocol("bgp", session["render_name"], body)


def buildEmulator(plan, routingClass=PairRouting, *, transitLinkPrefix="net", ospfTimers=None):
    """Build the AS/IX model with the requested transit LAN prefix and OSPF timers."""
    if plan["format"] != "seedemu-k17-v1":
        raise ValueError("unsupported topology format")
    mapping = plan["assignment"]

    def sim(key):
        return mapping[str(key)]["asn"]

    def prefix(key):
        return IPv4Network(mapping[str(key)]["ipv4"])

    transit = {int(a): xs for a, xs in plan["transit_pops"].items()}
    stubs = set(plan["stub_asns"])
    if stubs.intersection(transit) or len(stubs) != len(plan["stub_asns"]):
        raise ValueError("duplicate AS roles or stub ASNs")
    members = defaultdict(set)
    stub_ports = defaultdict(set)
    for a, xs in transit.items():
        if not xs or len(xs) != len(set(xs)):
            raise ValueError(f"invalid PoP inventory for AS{a}")
        for ix in xs:
            members[ix].add(a)
    rs_groups = defaultdict(set)
    rs_allowed = defaultdict(lambda: defaultdict(set))
    for a, b, ix, rs, identity in plan["rs_support"]:
        if a == b:
            raise ValueError("RS support requires two distinct clients")
        rs_groups[ix, identity, rs].update((a, b))
        rs_allowed[ix][a].add(b)
        rs_allowed[ix][b].add(a)
    ordered = sorted(rs_groups, key=lambda g: (g[0], g[1]))
    if plan["rs_identities"] != [i for _, i, _ in ordered] or plan["rs_triples"] != [
        [sorted(rs_groups[ix, i, rs]), ix, rs] for ix, i, rs in ordered
    ]:
        raise ValueError("RS triples differ from their supporting pairs")

    def attach(a, ix):
        if ix not in members or (a not in members[ix] and a not in stubs):
            raise ValueError(f"missing endpoint AS{a}@{ix}")
        if a in stubs:
            stub_ports[a].add(ix)

    for ix, clients in rs_allowed.items():
        for a in clients:
            attach(a, ix)
    for a, b, ix, rel in plan["quadruples"]:
        if a == b or rel not in (-1, 0):
            raise ValueError("invalid direct relationship")
        attach(a, ix)
        attach(b, ix)
    pops = sum(map(len, transit.values()))
    zoo = plan.get("topohub", {})
    zoo_systems = zoo.get("systems", {})
    if set(zoo_systems) - plan["transit_pops"].keys():
        raise ValueError("TopoHub systems must belong to the transit cut")
    expected = dict(
        transit_pops=pops,
        stub_routers=len(stubs),
        stub_hosts=len(stubs),
        route_servers=len(rs_allowed),
        containers=pops + 2 * len(stubs) + len(rs_allowed),
    )
    if pops != plan["requested_pops"] or set(stub_ports) != stubs:
        raise ValueError("inconsistent workload counts or unattached stub")
    if set(mapping) != {str(a) for a in set(transit) | stubs} | set(members):
        raise ValueError("assignment does not cover the active AS/IX inventory exactly")
    if len({sim(k) for k in mapping}) != len(mapping):
        raise ValueError("duplicate simulation IDs")
    ranges = sorted([prefix(k) for k in mapping] + [IPv4Network("10.0.0.0/9")]
                    + [IPv4Network(spec["internal_pool"]) for spec in zoo_systems.values()])
    if any(a.overlaps(b) for a, b in zip(ranges, ranges[1:])):
        raise ValueError("overlapping network prefixes")

    def placeAtExchange(node, ix):
        """Use the representative IX location supplied with this plan when available."""
        site = plan.get("ix_geography", {}).get(ix, {})
        if site.get("latitude") is not None and site.get("longitude") is not None:
            node.setGeo(site["latitude"], site["longitude"], site.get("city") or "")

    emu, base, ebgp = Emulator(), Base(), Ebgp()
    ip = {}
    stub_members = defaultdict(list)
    for a in sorted(stubs):
        for ix in stub_ports[a]:
            stub_members[ix].append(a)
    for ix, ases in sorted(members.items()):
        network = prefix(ix)
        # Both compiler backends reserve .1 for the gateway.
        rs_offset = max(2, sim(ix))
        occupied = {0, 1, network.num_addresses - 1, rs_offset}
        for a in sorted(ases):
            offset = sim(a)
            if offset in occupied or offset >= network.num_addresses - 1:
                raise ValueError(f"invalid fixed IX address for AS{a}@{ix}")
            occupied.add(offset)
            ip[a, ix] = str(network[offset])
        next_ip = network.num_addresses - 2
        for a in stub_members[ix]:
            while next_ip in occupied and next_ip > 1:
                next_ip -= 1
            if next_ip <= 1:
                raise ValueError(f"address capacity exhausted at {ix}")
            ip[a, ix] = str(network[next_ip])
            next_ip -= 1
        exchange = base.createInternetExchange(
            sim(ix),
            str(network),
            create_rs=ix in rs_allowed,
            rsAddress=str(network[rs_offset]),
        )
        exchange.getPeeringLan().setDisplayName(ix)
        if ix in rs_allowed:
            placeAtExchange(exchange.getRouteServerNode(), ix)

    def router_name(a, ix):
        return "edge" if a in stubs else f"r{sim(ix)}"

    hop_limits = {}
    core_routers = 0
    for a, xs in transit.items():
        system = base.createAutonomousSystem(sim(a))
        nodes = []
        for ix in sorted(xs, key=sim):
            router = system.createRouter(router_name(a, ix))
            router.joinNetwork(f"ix{sim(ix)}", ip[a, ix])
            router.setDisplayName(f"AS{a} @ {ix}")
            placeAtExchange(router, ix)
            nodes.append(router)
        if str(a) in zoo_systems:
            from seedemu.utilities import TopoHubTopology

            spec = zoo_systems[str(a)]
            system.generateNetworkTopology(
                model=TopoHubTopology(dataset=spec["dataset"], mapAlgorithm="degree"),
                plane_num=zoo["plane_num"], topologySeed=zoo["seed"],
                internal_pool=spec["internal_pool"],
            )
            system.generateRRTopology()
            core_routers += len(system.getTopologyplan()["cores"])
            continue
        if len(nodes) > 1:
            nodes[0].makeRouteReflector(True)
            # A BIRD iBGP session uses TTL 64 by default. Configure both ends
            # for clients whose shortest path around this ring exceeds 64 hops.
            rr_limits = {}
            for index, client in enumerate(nodes[1:], 1):
                if min(index, len(nodes) - index) > 64:
                    ttl = min(255, len(nodes) - 1)
                    rr_limits[f"Ibgp_rr_client_{client.getName()}"] = ttl
                    hop_limits[sim(a), client.getName()] = {f"Ibgp_rr_{nodes[0].getName()}": ttl}
            if rr_limits:
                hop_limits[sim(a), nodes[0].getName()] = rr_limits
        if len(nodes) == 1:
            rings = [(nodes[0],)]
        elif len(nodes) == 2:
            rings = [tuple(nodes)]
        else:
            rings = [(v, nodes[(i + 1) % len(nodes)]) for i, v in enumerate(nodes)]
        subnets = prefix(a).subnets(new_prefix=24 if len(rings) < 256 else 29)
        for i, peers in enumerate(rings):
            subnet = next(subnets)
            name = f"{transitLinkPrefix}{i}"
            system.createNetwork(name, str(subnet))
            for j, router in enumerate(peers, 2):
                router.joinNetwork(name, str(subnet[j]))

    if zoo_systems:
        expected["core_routers"] = core_routers
        expected["containers"] += core_routers
    if expected != plan["counts"]:
        raise ValueError("workload counts differ from the constructed topology")

    for a in sorted(stubs):
        system = base.createAutonomousSystem(sim(a))
        net = prefix(a)
        system.createNetwork("lan", str(net))
        edge = system.createRouter("edge")
        edge.setDisplayName(f"AS{a} edge")
        edge.joinNetwork("lan", str(net[2]))
        system.createHost("host").joinNetwork("lan", str(net[3]))
        for ix in sorted(stub_ports[a]):
            edge.joinNetwork(f"ix{sim(ix)}", ip[a, ix])
    for a, b, ix, rel in plan["quadruples"]:
        ebgp.addPrivatePeeringByRouters(
            sim(ix),
            sim(a),
            router_name(a, ix),
            sim(b),
            router_name(b, ix),
            PeerRelationship.Provider if rel == -1 else PeerRelationship.Peer,
        )
    sources = {}
    for ix, clients in rs_allowed.items():
        for a, others in clients.items():
            ebgp.addRsPeerByRouter(sim(ix), sim(a), router_name(a, ix))
            sources[sim(ix), sim(a)] = {ip[b, ix] for b in others}
    routing = routingClass(sources)
    routing.ibgpHopLimits = hop_limits
    ospf = Ospf().setTimers(**(ospfTimers or {}))
    for layer in (base, routing, ebgp, Ibgp(), ospf):
        emu.addLayer(layer)
    return emu
