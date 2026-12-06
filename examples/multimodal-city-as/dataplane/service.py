"""Bind logical gateways and resolve peer addresses during SEED rendering."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from seedemu.core import Server, Service


class ModalGatewayServer(Server):
    def __init__(self):
        super().__init__()
        self.network = "access"
        self.connections = {}
        self.resolved = None
        self.runtime_enabled = False
        self.scion_netcat = None
        self.dual_stack = False
        self.underlay_ipv6 = None
        self.native_endpoint = None
        self.leg_networks = {}

    def setNativeEndpoint(self, ipv4, ipv6, host_ipv4, host_ipv6):
        """Deliver this city's EID to a separate access host, not gateway lo."""
        self.native_endpoint = {
            "ipv4": str(ipaddress.IPv4Address(ipv4)),
            "ipv6": str(ipaddress.IPv6Address(ipv6)),
            "host_ipv4": str(ipaddress.IPv4Address(host_ipv4)),
            "host_ipv6": str(ipaddress.IPv6Address(host_ipv6)),
        }
        self.dual_stack = True
        return self

    def setLegNetwork(self, leg_id, network, ipv6=None):
        if leg_id not in self.connections:
            raise ValueError("configure peer before its Ethernet network")
        self.leg_networks[leg_id] = (network, ipaddress.IPv6Interface(ipv6) if ipv6 else None)
        return self

    def enableDualStack(self):
        self.dual_stack = True
        return self

    def setUnderlayIPv6(self, address):
        """Assign an explicit /64 address to the selected bound Ethernet."""
        interface = ipaddress.IPv6Interface(address)
        ip = interface.ip
        if interface.network.prefixlen != 64 or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.ipv4_mapped:
            raise ValueError("underlay IPv6 requires a non-link-local unicast /64")
        self.underlay_ipv6 = interface
        return self

    def enableRuntime(self):
        self.runtime_enabled = True
        return self

    def setNetwork(self, name):
        if not isinstance(name, str) or not name:
            raise ValueError("gateway network must be a nonempty name")
        self.network = name
        return self

    def addPeer(self, leg_id, peer, modality="geonet", label=None):
        if modality not in {"ipv4", "ipv6", "geonet", "mpls", "scion"}:
            raise ValueError("unsupported gateway modality")
        if modality == "mpls" and (type(label) is not int or not 16 <= label <= 1048575):
            raise ValueError("MPLS label must be an integer from 16 to 1048575")
        if modality != "mpls" and label is not None:
            raise ValueError("labels apply only to MPLS")
        if not all(isinstance(value, str) and value for value in (leg_id, peer)):
            raise ValueError("leg and peer names must be nonempty strings")
        if leg_id in self.connections:
            raise ValueError(f"duplicate leg: {leg_id}")
        self.connections[leg_id] = {"peer": peer, "modality": modality}
        if label is not None:
            self.connections[leg_id]["label"] = label
        return self

    def install(self, node):
        if self.resolved is None:
            raise ValueError("gateway configuration has not been resolved")
        node.setFile("/modal/config.json", json.dumps(self.resolved, indent=2) + "\n")
        node.appendClassName("ModalGateway")
        if self.underlay_ipv6 is not None:
            # Discover the interface by its resolved address, never assume net0.
            node.addSoftware("python3 iproute2")
            node.appendStartCommand("sysctl -w net.ipv6.conf.all.disable_ipv6=0")
            node.appendStartCommand("sysctl -w net.ipv6.conf.default.disable_ipv6=0")
            setup = (
                "import json,subprocess; "
                "items=json.loads(subprocess.check_output(['ip','-j','addr'])); "
                f"dev=next(i['ifname'] for i in items if any(a.get('local') == {self.resolved['local_ip']!r} for a in i['addr_info'])); "
                "subprocess.run(['sysctl','-w','net.ipv6.conf.'+dev+'.disable_ipv6=0'],check=True); "
                f"subprocess.run(['ip','-6','addr','replace',{str(self.underlay_ipv6)!r},'dev',dev,'nodad'],check=True)"
            )
            import shlex
            node.appendStartCommand("python3 -c " + shlex.quote(setup))
        for leg_id, (network, ipv6) in self.leg_networks.items():
            if ipv6 is None:
                continue
            import shlex
            address = self.resolved["legs"][leg_id]["interface_ipv4"]
            setup = (
                "import json,subprocess; "
                "items=json.loads(subprocess.check_output(['ip','-j','addr'])); "
                f"dev=next(i['ifname'] for i in items if any(a.get('local') == {address!r} for a in i['addr_info'])); "
                "subprocess.run(['sysctl','-w','net.ipv6.conf.'+dev+'.disable_ipv6=0'],check=True); "
                # Router forwarding disables the host default of retaining
                # permanent IPv6 addresses across administrative link faults.
                "subprocess.run(['sysctl','-w','net.ipv6.conf.'+dev+'.keep_addr_on_down=1'],check=True); "
                f"subprocess.run(['ip','-6','addr','replace',{str(ipv6)!r},'dev',dev,'nodad'],check=True)"
            )
            node.addSoftware("python3 iproute2")
            node.appendStartCommand("sysctl -w net.ipv6.conf.all.disable_ipv6=0")
            node.appendStartCommand("sysctl -w net.ipv6.conf.default.disable_ipv6=0")
            node.appendStartCommand("python3 -c " + shlex.quote(setup))
        if self.runtime_enabled:
            if any(leg["modality"] == "scion" for leg in self.resolved["legs"].values()):
                if self.scion_netcat is None:
                    raise ValueError("SCION runtime requires an explicit netcat executable")
                node.importFile(str(self.scion_netcat), "/modal/scion-netcat")
                node.appendStartCommand("chmod +x /modal/scion-netcat")
            node.setPrivileged(True)
            node.addSoftware("python3 iproute2 curl")
            node.setFile(
                "/modal/agent.py", (Path(__file__).parent / "runtime/agent.py").read_text()
            )
            node.appendStartCommand("ip tuntap add dev modal0 mode tun")
            node.appendStartCommand("ip link set modal0 mtu 1400 up")
            if self.native_endpoint is None:
                node.appendStartCommand(f"ip addr add {self.resolved['business_ip']}/32 dev lo")
            else:
                node.appendStartCommand("sysctl -w net.ipv4.ip_forward=1")
                node.appendStartCommand("sysctl -w net.ipv6.conf.all.forwarding=1")
                node.appendStartCommand(
                    f"ip route replace {self.resolved['business_ip']}/32 via {self.native_endpoint['host_ipv4']}"
                )
                node.appendStartCommand(
                    f"ip -6 route replace {self.resolved['business_ipv6']}/128 via {self.native_endpoint['host_ipv6']}"
                )
            node.appendStartCommand("sysctl -w net.ipv4.conf.all.rp_filter=0")
            node.appendStartCommand("sysctl -w net.ipv4.conf.default.rp_filter=0")
            node.appendStartCommand("ip route replace 198.18.0.0/15 dev modal0")
            if self.dual_stack:
                node.appendStartCommand("sysctl -w net.ipv6.conf.all.disable_ipv6=0")
                node.appendStartCommand("sysctl -w net.ipv6.conf.default.disable_ipv6=0")
                if self.native_endpoint is None:
                    node.appendStartCommand(f"ip -6 addr replace {self.resolved['business_ipv6']}/128 dev lo nodad")
                node.appendStartCommand("ip -6 route replace fd00:198:18::/64 dev modal0")
                node.appendStartCommand("ip -6 route replace fd00:198:19::/64 dev modal0")
            node.appendStartCommand(
                "python3 /modal/agent.py /modal/config.json > /modal/agent.log 2>&1", True
            )

    def print(self, indent=0):
        return " " * indent + "Modal gateway configuration\n"


class ModalGatewayService(Service):
    def __init__(self):
        super().__init__()
        self.addDependency("Base", False, False)

    def _createServer(self):
        return ModalGatewayServer()

    def getName(self):
        return "ModalGatewayService"

    def enableRuntime(self):
        for server in self.getPendingTargets().values():
            server.enableRuntime()
        return self

    def _resolve_routes(self, targets):
        endpoint_map = {}
        enabled = [server for server in targets.values() if server.runtime_enabled]
        if any(server.dual_stack for server in enabled) and not all(server.dual_stack for server in enabled):
            raise ValueError("dual-stack business endpoints must be enabled on all runtime gateways")
        for index, name in enumerate(sorted(targets), 1):
            if not targets[name].runtime_enabled:
                continue
            config = targets[name].resolved
            config["endpoint_id"] = index
            endpoint = targets[name].native_endpoint
            config["business_ip"] = endpoint["ipv4"] if endpoint else f"198.18.0.{index}"
            endpoint_map[config["business_ip"]] = index
            if targets[name].dual_stack:
                config["business_ipv6"] = endpoint["ipv6"] if endpoint else str(ipaddress.IPv6Address(int(ipaddress.IPv6Address("fd00:198:18::")) + index))
                endpoint_map[config["business_ipv6"]] = index
        for name, server in targets.items():
            if not server.runtime_enabled:
                continue
            config = server.resolved
            config["endpoints"] = dict(endpoint_map)
            if server.native_endpoint is not None:
                config["tun_mtu"] = 1400
                config["underlay_mtu"] = 2560
                config["native_endpoint"] = dict(server.native_endpoint)
            config["runtime_status"] = "static_dual_stack_msh" if server.dual_stack else "static_ipv4_msh"
            config["replication_topology"] = {
                str(target.resolved["endpoint_id"]): {
                    leg_id: targets[connection["peer"]].resolved["endpoint_id"]
                    for leg_id, connection in target.connections.items()
                }
                for target in targets.values()
                if target.runtime_enabled
            }
            for leg_id, connection in server.connections.items():
                config["legs"][leg_id]["peer_eid"] = targets[connection["peer"]].resolved["endpoint_id"]
            for destination, target in targets.items():
                if not target.runtime_enabled:
                    raise ValueError("all connected gateways must enable runtime together")
                eid = str(target.resolved["endpoint_id"])
                if destination == name:
                    config["routes_by_id"][eid] = {"action": "deliver"}
                    continue
                pending, visited = [(name, None)], {name}
                for current, first_leg in pending:
                    if current == destination:
                        config["routes_by_id"][eid] = {"action": "forward", "leg": first_leg}
                        break
                    for leg_id, connection in sorted(targets[current].connections.items()):
                        peer = connection["peer"]
                        if peer not in visited:
                            visited.add(peer)
                            pending.append((peer, first_leg if first_leg is not None else leg_id))
                else:
                    raise ValueError(f"no overlay route from {name} to {destination}")

    def configure(self, emulator):
        super().configure(emulator)
        targets = self.getPendingTargets()
        addresses = {}
        underlays = [server.underlay_ipv6.ip for server in targets.values() if server.underlay_ipv6 is not None]
        if len(set(underlays)) != len(underlays):
            raise ValueError("duplicate explicit IPv6 underlay address")
        for name, server in targets.items():
            node = emulator.getBindingFor(name)
            interfaces = [
                interface
                for interface in node.getInterfaces()
                if interface.getNet().getName() == server.network
            ]
            if len(interfaces) != 1:
                raise ValueError(f"{name}: expected exactly one interface on {server.network}")
            addresses[name] = str(interfaces[0].getAddress())
        for name, server in targets.items():
            node = emulator.getBindingFor(name)
            legs = {}
            for leg_id, connection in server.connections.items():
                peer = connection["peer"]
                if peer not in targets or peer == name:
                    raise ValueError(f"{name}: invalid peer {peer}")
                peer_node = emulator.getBindingFor(peer)
                selected_network, selected_v6 = server.leg_networks.get(
                    leg_id, (server.network, server.underlay_ipv6)
                )
                peer_network, peer_v6 = targets[peer].leg_networks.get(
                    leg_id, (targets[peer].network, targets[peer].underlay_ipv6)
                )
                local_interfaces = [i for i in node.getInterfaces()
                                    if i.getNet().getName() == selected_network]
                peer_interfaces = [i for i in peer_node.getInterfaces()
                                   if i.getNet().getName() == peer_network]
                if len(local_interfaces) != 1 or len(peer_interfaces) != 1:
                    raise ValueError("transport leg requires one resolved interface per endpoint")
                if connection["modality"] in {"mpls", "ipv6"}:
                    if (
                        not peer_interfaces
                        or local_interfaces[0].getNet() is not peer_interfaces[0].getNet()
                        or peer_interfaces[0].getAddress()
                        not in local_interfaces[0].getNet().getPrefix()
                    ):
                        raise ValueError("MPLS/IPv6 peer must share the bound local Ethernet network")
                if connection["modality"] == "ipv6":
                    local_v6 = selected_v6
                    if local_v6 is None or peer_v6 is None or local_v6.network != peer_v6.network:
                        raise ValueError("IPv6 peers require explicit addresses in the same /64")
                legs[leg_id] = {
                    **connection,
                    "peer_ip": str(peer_interfaces[0].getAddress()),
                    "local_ip": str(local_interfaces[0].getAddress()),
                    "peer_location": peer_node.getGeo(),
                }
                if connection["modality"] == "ipv6":
                    legs[leg_id]["peer_ip"] = str(peer_v6.ip)
                    legs[leg_id]["interface_ipv4"] = str(local_interfaces[0].getAddress())
                    legs[leg_id]["local_ip"] = str(local_v6.ip)
                if connection["modality"] == "scion":
                    legs[leg_id]["peer_ia"] = f"1-{peer_node.getAsn()}"
            server.resolved = {
                "schema_version": "1.0",
                "name": name,
                "asn": node.getAsn(),
                "node": node.getName(),
                "local_ip": addresses[name],
                "location": node.getGeo(),
                "legs": legs,
                "routes_by_id": {},
                "runtime_status": "configuration_only_P3",
            }
            if server.underlay_ipv6 is not None:
                server.resolved["local_ipv6"] = str(server.underlay_ipv6.ip)
            if any(leg["modality"] == "mpls" for leg in legs.values()):
                # Container/peer startup is parallel in Compose. A cold peer
                # can take longer than the route API's historical retry to
                # attach its Ethernet network and populate the neighbor table.
                server.resolved["mpls_resolution_timeout"] = 300
        self._resolve_routes(targets)

    def print(self, indent=0):
        return " " * indent + "Modal gateway service\n"
