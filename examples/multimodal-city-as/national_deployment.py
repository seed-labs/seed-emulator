"""Provision the explicit national deployment using public SEED APIs."""
from __future__ import annotations

import shlex

from multimodal import gateway_node_name


def install_gateway_scion_clients(emu, plan):
    """Give multihomed gateway routers the same host stack as native probes.

    Upstream provisions SCION border-router services on IX-connected routers,
    but the netcat adapter additionally needs dispatcher and daemon processes.
    Reuse the upstream-generated same-AS host configuration via public file APIs.
    """
    base = emu.getLayer("Base")
    for endpoint in plan["nodes"]:
        asys = base.getAutonomousSystem(4200000000 + endpoint["eid"])
        gateway = asys.getRouter(gateway_node_name(endpoint["city"], multihomed=True))
        probe = asys.getHost(endpoint["city"] + "-probe")
        # Gateways without an IX remain ordinary rnodes; upstream does not
        # install SCION binaries/configuration there. Install using its builder
        # and copy the same-AS host configuration, including trust material.
        emu.getLayer("Routing").getBuilder().installSCION(gateway)
        # Ordinary rnodes do not receive upstream's SCION base provisioning.
        # Copying TOML alone is insufficient: sqlite needs its parent directory.
        gateway.addBuildCommand("mkdir -p /cache")
        gateway.appendStartCommand("mkdir -p /cache")
        for artifact in probe.getFiles():
            path, content = artifact.get()
            if path.startswith("/etc/scion/"):
                gateway.setFile(path, content)
        gateway.appendStartCommand(
            "dispatcher --config /etc/scion/dispatcher.toml >> /var/log/scion-dispatcher.log 2>&1", True
        )
        gateway.appendStartCommand(
            "daemon --config /etc/scion/sciond.toml >> /var/log/sciond.log 2>&1", True
        )


def provision_national(emu, service, plan, snapshot=None):
    base = emu.getLayer("Base")
    targets = service.getPendingTargets()
    cities = {node["city"]: node for node in plan["nodes"]}
    for server in targets.values():
        server.connections.clear()
    for city, endpoint in cities.items():
        server = targets["modal_" + city]
        index = endpoint["eid"]
        asys = base.getAutonomousSystem(4200000000 + index)
        gateway = asys.getRouter(gateway_node_name(endpoint["city"], multihomed=True))
        gateway.appendStartCommand(f"ip route replace default via 10.{index}.1.254")
        host = asys.createHost(endpoint["host"]).joinNetwork(
            "access", address=f"10.{index}.1.30"
        )
        host.setGeo(*gateway.getGeo())
        host.setLabel("city", city)
        host.addSoftware("python3 iproute2 iputils-ping")
        access_v6 = f"fd42:ac:{index:x}"
        gateway_v6, host_v6 = access_v6 + "::10", access_v6 + "::30"
        for node, ipv4, ipv6 in (
            (gateway, f"10.{index}.1.10", gateway_v6),
            (host, f"10.{index}.1.30", host_v6),
        ):
            node.appendStartCommand("sysctl -w net.ipv6.conf.all.disable_ipv6=0")
            node.appendStartCommand("sysctl -w net.ipv6.conf.default.disable_ipv6=0")
            code = (
                "import json,subprocess; "
                "items=json.loads(subprocess.check_output(['ip','-j','addr'])); "
                f"dev=next(i['ifname'] for i in items if any(a.get('local') == {ipv4!r} for a in i['addr_info'])); "
                "subprocess.run(['sysctl','-w','net.ipv6.conf.'+dev+'.disable_ipv6=0'],check=True); "
                f"subprocess.run(['ip','-6','addr','replace',{ipv6 + '/64'!r},'dev',dev,'nodad'],check=True)"
            )
            node.appendStartCommand("python3 -c " + shlex.quote(code))
        host.appendStartCommand(f"ip addr replace {endpoint['business_ipv4']}/32 dev lo")
        host.appendStartCommand(f"ip -6 addr replace {endpoint['business_ipv6']}/128 dev lo nodad")
        host.appendStartCommand(
            f"ip route replace 198.19.0.0/24 via 10.{index}.1.10 src {endpoint['business_ipv4']} mtu 1400"
        )
        host.appendStartCommand(
            f"ip -6 route replace fd00:198:19::/64 via {gateway_v6} src {endpoint['business_ipv6']} mtu 1400"
        )
        # Do not allow the ordinary access router to provide a bypass if the
        # gateway disappears: business prefixes have explicit gateway next hops.
        server.setNativeEndpoint(endpoint["business_ipv4"], endpoint["business_ipv6"],
                                 f"10.{index}.1.30", host_v6)
    segments = []
    # Ethernet-native transports have dedicated two-gateway segments. Routed
    # transports retain access addresses and traverse the city's IP routers.
    for number, link in enumerate(plan["links"], 1):
        left, right = link["from_city"], link["to_city"]
        adjacency = link["adjacency"]
        network = None
        if adjacency["kind"] == "dedicated_ethernet":
            # These isolated two-gateway Ethernet links use their own segments.
            ix_id = 3000 + number
            ix = base.createInternetExchange(ix_id, prefix=adjacency["ipv4_prefix"], create_rs=False)
            network = ix.getPeeringLan().getName()
            for city, key in ((left, "from_ipv4"), (right, "to_ipv4")):
                endpoint = cities[city]
                base.getAutonomousSystem(4200000000 + endpoint["eid"]).getRouter(
                    gateway_node_name(endpoint["city"], multihomed=True)
                ).joinNetwork(network, address=adjacency[key])
            segments.append({"link": link["id"], "network": network,
                             "kind": "dedicated_two_gateway_ethernet"})
        else:
            # IPv4/GeoNet/SCION use the routed city underlay and the gateway
            # access address; only Ethernet-native modes need a shared segment.
            network = None
        for city, peer, v6_key in ((left, right, "from_ipv6"), (right, left, "to_ipv6")):
            server = targets["modal_" + city]
            server.addPeer(link["id"], "modal_" + peer, link["modality"],
                           label=adjacency.get("label"))
            if network is not None:
                server.setLegNetwork(link["id"], network,
                                     adjacency[v6_key] + "/64" if link["modality"] == "ipv6" else None)
    return {"scope": "national-40", "business_endpoints": plan["nodes"],
            "transport_links": plan["links"], "ethernet_segments": segments}
