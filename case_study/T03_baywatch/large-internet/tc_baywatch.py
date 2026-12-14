#!/usr/bin/env python3
"""Configure large-scale BayWatch delay and test-prefix WCMP on emulated routers."""
import argparse
import csv
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import subprocess
import sys

from experimentSites import INVENTORY, LARGE, SOURCE, sourceCommand

sys.path.insert(0, str(LARGE.parent / "code"))
from linkDelay import addDelayArguments, configureDelay, readDelay


@dataclass(frozen=True)
class PathGroup:
    name: str
    index: int
    source: tuple
    ingress: tuple
    branches: tuple
    sink: tuple

    @property
    def source_ip(self):
        return f"198.18.{self.index}.1"

    @property
    def target_ip(self):
        return f"198.18.{self.index}.2"


def internal(name, index, asn, source, ingress, branches, sink):
    return PathGroup(
        name, index, (asn, source), (asn, ingress), tuple((asn, b) for b in branches), (asn, sink)
    )


GROUPS = (
    internal("heanet", 1, "873", "e1c2", "e1c1", ["e22c1", "e825c1"], "e205c1"),
    internal("airtel", 2, "909", "e20c2", "e20c1", ["e18c1", "e22c1", "e333c1"], "e321c1"),
    internal("navigata", 3, "926", "e40c2", "e40c1", ["e34c1", "e35c1", "p12c1", "p8c1"], "p11c1"),
    PathGroup(
        "inter_as",
        4,
        ("1001", "r13"),
        ("1001", "r1"),
        tuple((str(a), "r1") for a in (873, 875, 877, 878, 881, 884, 887, 892, 899, 903)),
        ("889", "r1"),
    ),
)


AUTHOR_PROBE_ORIGINS = {
    "heanet": ("873", "r1"),
    "airtel": ("909", "r20"),
    "navigata": ("926", "r40"),
    "inter_as": ("1001", "r18"),
}


class WcmpPaths:
    def __init__(self, group, kubeconfig, namespace, cleanup):
        self.group = group
        self.cleanup = cleanup
        self.kubectl = ["kubectl", "--kubeconfig", str(kubeconfig), "-n", namespace]
        self.table = str(20300 + group.index)
        self.subnet = f"198.18.{group.index}.0/30"
        self.interfaces = {}
        with INVENTORY.open(newline="") as stream:
            for r in csv.DictReader(stream):
                self.interfaces.setdefault((r["scope"], r["node"]), {})[
                    (r["network_scope"], r["network"])
                ] = r["address"]

    @lru_cache(maxsize=None)
    def pod(self, site):
        asn, node = site
        data = subprocess.check_output(
            [
                *self.kubectl,
                "get",
                "pods",
                "-l",
                f"seedemu.io/asn={asn},seedemu.io/name={node}",
                "-o",
                "json",
            ],
            text=True,
        )
        names = [
            p["metadata"]["name"]
            for p in json.loads(data)["items"]
            if not p["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))
        ]
        if len(names) != 1:
            raise RuntimeError(f"{site} requires one Ready pod, got {names}")
        return names[0]

    def run(self, site, *cmd):
        return subprocess.check_output([*self.kubectl, "exec", self.pod(site), "--", *cmd], text=True)

    def link(self, site, peer):
        networks = self.interfaces[site].keys() & self.interfaces[peer].keys()
        if len(networks) != 1:
            raise ValueError(f"Expected a unique inventory link between {site} and {peer}, got {networks}")
        (net,) = networks
        return self.interfaces[peer][net], net[1]

    def route(self, site, target, peer, *, mtu=None):
        """Set a test-table host route through peer, optionally with a per-route MTU."""
        gateway, dev = self.link(site, peer)
        self.run(
            site,
            "ip",
            "route",
            "replace",
            target + "/32",
            "table",
            self.table,
            "via",
            gateway,
            "dev",
            dev,
            "onlink",
            *(["mtu", str(mtu)] if mtu is not None else []),
        )

    def set_sysctl(self, site, key, value):
        old = self.run(site, "sysctl", "-n", key).strip()
        if old != value:
            self.run(site, "sysctl", "-w", f"{key}={value}")
            self.cleanup.callback(self.run, site, "sysctl", "-w", f"{key}={old}")
        if self.run(site, "sysctl", "-n", key).strip() != value:
            raise RuntimeError(f"{site}: failed to set {key}")

    def weights(self, weights):
        g = self.group
        if (
            len(weights) != len(g.branches)
            or not any(weights)
            or not all(isinstance(w, int) and 0 <= w <= 256 for w in weights)
        ):
            raise ValueError(f"Invalid Linux nexthop weights {weights}")
        route = ["ip", "route", "replace", g.target_ip + "/32", "table", self.table]
        for peer, w in zip(g.branches, weights):
            if w:
                gateway, dev = self.link(g.ingress, peer)
                route.extend(["nexthop", "via", gateway, "dev", dev, "weight", str(w), "onlink"])
        self.run(g.ingress, *route)
        recorded = json.loads(
            self.run(
                g.ingress, "ip", "-j", "route", "show", "table", self.table, "exact", g.target_ip + "/32"
            )
        )
        if len(recorded) != 1:
            raise RuntimeError(f"Missing experiment route: {recorded}")
        expected = [(self.link(g.ingress, p)[0], w) for p, w in zip(g.branches, weights) if w]
        observed = [
            (h.get("gateway"), h.get("weight", 1)) for h in recorded[0].get("nexthops", [recorded[0]])
        ]
        if [ip for ip, _ in expected] != [ip for ip, _ in observed] or (
            len(expected) > 1 and expected != observed
        ):
            raise RuntimeError(f"FIB differs from requested next hops: {observed}, {expected}")
        return recorded[0]

    def blackhole(self, peer, restore):
        """Drop forward traffic to the experiment /32 at one branch until the event ends."""
        g = self.group
        self.run(peer, "ip", "route", "replace", "blackhole", g.target_ip + "/32", "table", self.table)
        restore.callback(self.route, peer, g.target_ip, g.sink)

    def silence_ttl(self, peer, restore):
        """Suppress only TTL-exceeded replies to the test source on the return interface."""
        _, dev = self.link(peer, self.group.ingress)
        qdiscs = json.loads(self.run(peer, "tc", "-j", "qdisc", "show", "dev", dev))
        if not any(q.get("kind") == "clsact" for q in qdiscs):
            self.run(peer, "tc", "qdisc", "add", "dev", dev, "clsact")
            restore.callback(self.run, peer, "tc", "qdisc", "del", "dev", dev, "clsact")
        filters = json.loads(self.run(peer, "tc", "-j", "filter", "show", "dev", dev, "egress"))
        if any(str(f.get("pref")) == self.table for f in filters):
            raise RuntimeError(f"{peer}: TC priority {self.table} already in use")
        where = ["dev", dev, "egress", "protocol", "ip", "pref", self.table]
        self.run(peer, "tc", "filter", "add", *where, "flower", "dst_ip", self.group.source_ip+"/32",
                 "ip_proto", "icmp", "type", "11", "code", "0", "action", "drop")
        restore.callback(self.run, peer, "tc", "filter", "del", *where)

    def install(self, probe_origin=None):
        g = self.group
        origin = probe_origin or g.source
        extra = (origin,) if probe_origin else ()
        for site in (*extra, g.source, g.ingress, *g.branches, g.sink):
            # The group owns only one policy rule and a previously unused routing table on each pod.
            rules = json.loads(self.run(site, "ip", "-j", "rule"))
            if any(str(r.get("table")) == self.table or r.get("priority") == int(self.table) for r in rules):
                raise RuntimeError(f"Existing policy at {site} uses {self.table}")
            all_routes = json.loads(self.run(site, "ip", "-j", "route", "show", "table", "all"))
            if any(str(r.get("table")) == self.table for r in all_routes):
                raise RuntimeError(f"Routing table {self.table} is occupied at {site}")
            self.run(
                site, "ip", "rule", "add", "priority", self.table, "to", self.subnet, "lookup", self.table
            )
            self.cleanup.callback(
                self.run,
                site,
                "ip",
                "rule",
                "del",
                "priority",
                self.table,
                "to",
                self.subnet,
                "lookup",
                self.table,
            )
        for site, ip in ((origin, g.source_ip), (g.sink, g.target_ip)):
            self.run(site, "ip", "addr", "add", ip + "/32", "dev", "lo")
            self.cleanup.callback(self.run, site, "ip", "addr", "del", ip + "/32", "dev", "lo")
        # Add the first route in each private table before registering its cleanup.
        for site, target, peer in [
            *((site, g.target_ip, g.source) for site in extra),
            (g.source, g.target_ip, g.ingress),
            (g.ingress, g.source_ip, g.source),
            *((p, g.source_ip, g.ingress) for p in g.branches),
            (g.sink, g.source_ip, g.branches[0]),
        ]:
            self.route(site, target, peer)
            self.cleanup.callback(self.run, site, "ip", "route", "flush", "table", self.table)
        if probe_origin:
            self.route(g.source, g.source_ip, origin)
        for peer in g.branches:
            self.route(peer, g.target_ip, g.sink)
        self.set_sysctl(g.ingress, "net.ipv4.fib_multipath_hash_policy", "1")
        for site in (g.ingress, *g.branches, g.sink):
            self.set_sysctl(site, "net.ipv4.icmp_ratelimit", "0")
        for branch in g.branches:
            _, incoming = self.link(branch, g.ingress)
            _, outgoing = self.link(branch, g.sink)
            if incoming == outgoing:
                self.set_sysctl(branch, "net.ipv4.conf.all.send_redirects", "0")
                self.set_sysctl(branch, f"net.ipv4.conf.{incoming}.send_redirects", "0")
        return self.weights([1] * len(g.branches))

    def command(self, origin=None):
        return [*self.kubectl, "exec", "-i", self.pod(origin or self.group.source), "--"]


if __name__ == "__main__" and sys.argv[1:2] == ["global-a"]:
    sys.path.insert(0, str(LARGE / "testing"))
    from deployGlobalA import main
    main(sys.argv[2:])
elif __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    addDelayArguments(parser)
    parser.add_argument("--kubeconfig", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    args = parser.parse_args()
    delay = readDelay(parser, args)
    configureDelay(sourceCommand(args.config, args.kubeconfig), SOURCE[2], delay)
