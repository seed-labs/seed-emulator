"""Validate the explicit 40-city deployment contract (not runtime evidence).

The historical topology stays unchanged. Transport links reference its actual
cross-connect edges; Ethernet carriers require dedicated per-edge segments.
"""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path

from multimodal import gateway_node_name

ROOT = Path(__file__).resolve().parent
MODES = {"ipv4", "ipv6", "geonet", "scion", "mpls"}


def load_transport_plan(data, path=None):
    path = ROOT / "data/national_transport_plan.json" if path is None else Path(path)
    plan = json.loads(path.read_text())
    if set(plan) != {"schema_version", "scope", "nodes", "links"}:
        raise ValueError("unexpected transport plan fields")
    if plan["schema_version"] != "1.0" or plan["scope"] != "national-40":
        raise ValueError("requires national-40 transport plan version 1.0")
    cities = {city["id"]: city for city in data["cities"]}
    if len(cities) != 40 or len({city["asn"] for city in cities.values()}) != 40:
        raise ValueError("transport plan requires 40 distinct city ASes")
    nodes = plan["nodes"]
    if not isinstance(nodes, list) or len(nodes) != 40:
        raise ValueError("exactly one business endpoint record per city required")
    seen, host_ips = set(), set()
    business_pools = {
        4: ipaddress.ip_network("198.19.0.0/24"),
        6: ipaddress.ip_network("fd00:198:19::/64"),
    }
    for node in nodes:
        if set(node) != {"city", "business_ipv4", "business_ipv6", "host", "gateway", "eid"}:
            raise ValueError("unexpected endpoint fields")
        city = node["city"]
        if city not in cities or city in seen:
            raise ValueError("endpoint city missing or duplicated")
        seen.add(city)
        if node["host"] != f"{city}-business" or node["gateway"] not in {
            gateway_node_name(city, multihomed=True), f"{city}-gateway"
        }:
            raise ValueError("native business host must be distinct from gateway")
        node["gateway"] = gateway_node_name(city, multihomed=True)
        if type(node["eid"]) is not int or node["eid"] != cities[city]["asn"] - 4200000000:
            raise ValueError("business EID must follow stable city identifier")
        for key, family in (("business_ipv4", 4), ("business_ipv6", 6)):
            address = ipaddress.ip_address(node[key])
            if address.version != family or address in host_ips:
                raise ValueError("duplicate or wrong-family business address")
            if address not in business_pools[family] or address == business_pools[family].network_address:
                raise ValueError("business address must belong to the dedicated overlay pool")
            if address.is_multicast or address.is_unspecified or address.is_loopback:
                raise ValueError("business address must be unicast")
            host_ips.add(address)
    edges = {edge["id"]: edge for edge in data["underlay_links"]}
    if not isinstance(plan["links"], list) or not plan["links"]:
        raise ValueError("transport links required")
    ids, pairs, segments, subnets = set(), set(), set(), []
    ipv6_subnets = set()
    neighbors = {city: set() for city in cities}
    used_modes, degrees = set(), {city: 0 for city in cities}
    for link in plan["links"]:
        if set(link) != {"id", "underlay_edge", "from_city", "to_city", "modality", "adjacency"}:
            raise ValueError("unexpected transport link fields")
        a, b, mode = link["from_city"], link["to_city"], link["modality"]
        edge = edges.get(link["underlay_edge"])
        if a not in cities or b not in cities or a == b:
            raise ValueError("transport endpoints must be distinct known cities")
        if edge is None or not edge["bidirectional"] or (a, b) != (edge["from_city"], edge["to_city"]):
            raise ValueError("transport must reference an actual oriented underlay edge")
        if mode not in MODES:
            raise ValueError("unsupported transport modality")
        if link["id"] in ids or (a, b, mode) in pairs:
            raise ValueError("duplicate transport leg")
        if not isinstance(link["id"], str) or not link["id"]:
            raise ValueError("transport identifier must be nonempty")
        ids.add(link["id"])
        pairs.add((a, b, mode))
        neighbors[a].add(b)
        neighbors[b].add(a)
        used_modes.add(mode)
        degrees[a] += 1
        degrees[b] += 1
        adjacency = link["adjacency"]
        if mode in {"mpls", "ipv6"}:
            if not isinstance(adjacency, dict) or adjacency.get("kind") != "dedicated_ethernet":
                raise ValueError("MPLS and IPv6 require actual dedicated Ethernet adjacency")
            required = {"kind", "segment", "ipv4_prefix", "from_ipv4", "to_ipv4"}
            required |= {"label"} if mode == "mpls" else {"ipv6_prefix", "from_ipv6", "to_ipv6"}
            if set(adjacency) != required:
                raise ValueError("incomplete Ethernet transport addressing")
            if adjacency["segment"] in segments:
                raise ValueError("each Ethernet transport has its own segment")
            segments.add(adjacency["segment"])
            net = ipaddress.IPv4Network(adjacency["ipv4_prefix"])
            pool = ipaddress.IPv4Network("172.23.0.0/16")
            if net.prefixlen != 29 or not net.subnet_of(pool):
                raise ValueError("Ethernet transport IPv4 requires /29 in dedicated 172.23/16 pool")
            for key in ("from_ipv4", "to_ipv4"):
                address = ipaddress.IPv4Address(adjacency[key])
                if address not in net or int(address) - int(net.network_address) not in (2, 3):
                    raise ValueError("transport peers must avoid bridge gateway and reserved addresses")
            if adjacency["from_ipv4"] == adjacency["to_ipv4"]:
                raise ValueError("transport peer addresses must differ")
            if any(net.overlaps(other) for other in subnets):
                raise ValueError("overlapping transport segments")
            subnets.append(net)
            if mode == "mpls":
                if type(adjacency["label"]) is not int or not 16 <= adjacency["label"] <= 1048575:
                    raise ValueError("invalid MPLS label")
            else:
                v6 = ipaddress.IPv6Network(adjacency["ipv6_prefix"])
                if v6.prefixlen != 64 or not v6.subnet_of(ipaddress.IPv6Network("fd42:23::/32")):
                    raise ValueError("IPv6 adjacency must have /64 in dedicated fd42:23::/32 pool")
                if v6 in ipv6_subnets:
                    raise ValueError("overlapping IPv6 transport segments")
                ipv6_subnets.add(v6)
                addresses = [ipaddress.IPv6Address(adjacency[k]) for k in ("from_ipv6", "to_ipv6")]
                if addresses[0] == addresses[1] or any(a not in v6 or a.is_link_local or a.is_multicast or a.is_unspecified for a in addresses):
                    raise ValueError("invalid IPv6 peer addressing")
        else:
            expected = "scion_stack" if mode == "scion" else "routed_ipv4"
            if adjacency != {"kind": expected}:
                raise ValueError("transport adjacency kind differs from modality")
    if used_modes != MODES or any(value == 0 for value in degrees.values()):
        raise ValueError("plan must cover all five modes and all 40 cities")
    reached, pending = set(), [next(iter(cities))]
    while pending:
        city = pending.pop()
        if city not in reached:
            reached.add(city)
            pending.extend(neighbors[city] - reached)
    if reached != set(cities):
        raise ValueError("national transport graph must be connected")
    return plan
