"""Build the city-AS IP underlay; modal services are added in the next phase."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))


ROUTER_ROLE_SUFFIX = {"border": "r1", "internal": "r2", "gateway": "r3"}


def router_name(city_id, role):
    """Return the AS-local router ID corresponding to a city role."""
    try:
        return ROUTER_ROLE_SUFFIX[role]
    except KeyError as exc:
        raise ValueError(f"unknown router role: {role}") from exc


def gateway_node_name(city_id, multihomed=False):
    """Resolve the canonical router or legacy non-multihomed Host gateway."""
    return router_name(city_id, "gateway") if multihomed else f"{city_id}-gateway"


def build_emulator(data, scion_binaries=None, multihomed_gateways=False, scion_delivery="copy"):
    from seedemu.core import Emulator
    from seedemu.layers import Base, Routing, Ebgp, Ibgp, Ospf, PeerRelationship

    if scion_binaries:
        from seedemu.layers import ScionBase, ScionIsd, Scion
        from seedemu.layers.Scion import LinkType
        from dataplane.scion_stack import OfflineScionRouting

        base = ScionBase()
        base.createIsolationDomain(1)
        scion_isd, scion = ScionIsd(), Scion()
        routing = OfflineScionRouting(scion_binaries, delivery=scion_delivery)
    else:
        base, routing = Base(), Routing()
    ebgp = Ebgp()
    routers, resolved = {}, []
    for city in data["cities"]:
        index = city["asn"] - 4200000000
        if not 1 <= index <= 254:
            raise ValueError("P2 city address pool requires ASN offset between 1 and 254")
        asys = base.createAutonomousSystem(city["asn"])
        asys.createNetwork("transit", prefix=f"10.{index}.0.0/24")
        asys.createNetwork("access", prefix=f"10.{index}.1.0/24")
        city_id = city["id"]
        city_point = (
            city["location"]["lat"], city["location"]["lon"], city["name"]
        )
        if scion_binaries:
            scion_isd.addIsdAs(1, city["asn"], is_core=True)
            asys.createControlService("cs1").joinNetwork("access", address=f"10.{index}.1.71")
        border = asys.createRouter(router_name(city_id, "border")).joinNetwork(
            "transit", address=f"10.{index}.0.254"
        )
        internal = asys.createRouter(router_name(city_id, "internal")).joinNetwork(
            "transit", address=f"10.{index}.0.253"
        )
        internal.joinNetwork("access", address=f"10.{index}.1.254")
        # SEED Routing deliberately permits only one interface on Host nodes.
        # A national modal gateway has several Ethernet interfaces, so use the
        # public Router node API while keeping ModalGatewayService binding.
        gateway = (
            asys.createRouter(router_name(city_id, "gateway"))
            if multihomed_gateways else asys.createHost(f"{city_id}-gateway")
        ).joinNetwork(
            "access", address=f"10.{index}.1.10"
        )
        probe = asys.createHost(f"{city_id}-probe").joinNetwork(
            "access", address=f"10.{index}.1.20"
        )
        for node, role in (
            (border, "border"), (internal, "internal"),
            (gateway, "gateway"), (probe, "probe"),
        ):
            node.setGeo(*city_point)
            node.setLabel("city", city_id)
            node.setDisplayName(f"{city_id}-{role}")
        routers[city_id] = border
        resolved.append(
            {
                "city": city_id,
                "asn": city["asn"],
                "transit_prefix": f"10.{index}.0.0/24",
                "access_prefix": f"10.{index}.1.0/24",
                "gateway_address": f"10.{index}.1.10",
                "probe_address": f"10.{index}.1.20",
                "location": city["location"],
                "nodes": {
                    "border": border.getName(),
                    "internal": internal.getName(),
                    "gateway": gateway.getName(),
                    "probe": probe.getName(),
                },
            }
        )
    by_city = {city["city"]: city for city in resolved}
    links = []
    for index, link in enumerate(data["underlay_links"]):
        if not link["bidirectional"]:
            raise ValueError("P2 cross-connects require bidirectional underlay links")
        src, dst = link["from_city"], link["to_city"]
        third, fourth = divmod(index * 8, 256)
        if third > 255:
            raise ValueError("cross-connect address pool exhausted")
        # Docker reserves the first usable address for its bridge gateway.
        left, right = f"172.20.{third}.{fourth + 2}/29", f"172.20.{third}.{fourth + 3}/29"
        peer_border = by_city[dst]["nodes"]["border"]
        reverse_peer_border = by_city[src]["nodes"]["border"]
        routers[src].crossConnect(by_city[dst]["asn"], peer_border, left)
        routers[dst].crossConnect(by_city[src]["asn"], reverse_peer_border, right)
        ebgp.addCrossConnectPeering(
            by_city[src]["asn"], by_city[dst]["asn"], PeerRelationship.Unfiltered
        )
        if scion_binaries:
            scion.addXcLink((1, by_city[src]["asn"]), (1, by_city[dst]["asn"]), LinkType.Core)
        links.append(
            {
                "id": link["id"],
                "from_city": src,
                "to_city": dst,
                "from_address": left,
                "to_address": right,
                "relationship": "unfiltered_experiment",
                "shaping_applied": False,
            }
        )
    emu = Emulator()
    layers = [base, routing, ebgp, Ibgp(), Ospf()]
    if scion_binaries:
        layers += [scion_isd, scion]
    for layer in layers:
        emu.addLayer(layer)
    snapshot = {
        "profile": data["profile_id"],
        "stage": "P2_IP_underlay_only",
        "cities": resolved,
        "underlay_links": links,
        "modal_connections": data["modal_connections"],
        "modal_services_installed": False,
        "scion_installed": bool(scion_binaries),
        "legacy_delay_bandwidth_applied": False,
    }
    return emu, snapshot


def add_gateway_service(emu, data, multihomed_gateways=False):
    from seedemu.core import Binding, Filter
    from dataplane.service import ModalGatewayService

    service = ModalGatewayService()
    for city in data["cities"]:
        name = "modal_" + city["id"]
        service.install(name).setNetwork("access")
        emu.addBinding(
            Binding(name, filter=Filter(asn=city["asn"], nodeName=gateway_node_name(city["id"], multihomed_gateways)))
        )
    for connection in data["modal_connections"]:
        source = "modal_" + connection["from_city"]
        destination = "modal_" + connection["to_city"]
        service.getPendingTargets()[source].addPeer(
            connection["id"], destination, connection["modality"]
        )
        if connection["bidirectional"]:
            service.getPendingTargets()[destination].addPeer(
                connection["id"], source, connection["modality"]
            )
    emu.addLayer(service)
    return service


def add_cross_modal_relay(emu, data, service):
    from seedemu.core import Binding, Filter

    city = next(city for city in data["cities"] if city["id"] == "beijing")
    asys = emu.getLayer("Base").getAutonomousSystem(city["asn"])
    index = city["asn"] - 4200000000
    relay = asys.createHost("beijing-modal-relay").joinNetwork(
        "access", address=f"10.{index}.1.11"
    )
    relay.setGeo(city["location"]["lat"], city["location"]["lon"], city["name"])
    name = "modal_beijing_relay"
    gateway = "modal_beijing"
    targets = service.getPendingTargets()
    service.install(name).setNetwork("access")
    emu.addBinding(
        Binding(
            name,
            filter=Filter(asn=city["asn"], nodeName="beijing-modal-relay"),
        )
    )
    targets[name].connections = targets[gateway].connections
    targets[gateway].connections = {}
    for server in targets.values():
        for connection in server.connections.values():
            if connection["peer"] == gateway:
                connection["peer"] = name
    targets[gateway].addPeer("mpls-local", name, "mpls", label=16001)
    targets[name].addPeer("mpls-local", gateway, "mpls", label=16001)


def add_five_mode_peers(service):
    """Add explicit parallel transports on Beijing's shared access Ethernet.

    Other cities retain both GeoNet and SCION legs. This does not imply a
    nationwide IPv6 underlay or replace real SCION with a synthetic header.
    """
    targets = service.getPendingTargets()
    for server in targets.values():
        server.enableDualStack()
    left, right = targets["modal_beijing"], targets["modal_beijing_relay"]
    left.setUnderlayIPv6("fd42:1::10/64")
    right.setUnderlayIPv6("fd42:1::11/64")
    for source, peer in ((left, "modal_beijing_relay"), (right, "modal_beijing")):
        source.addPeer("ipv4-local", peer, "ipv4")
        source.addPeer("ipv6-local", peer, "ipv6")
    for server in targets.values():
        for leg_id, connection in list(server.connections.items()):
            if connection["modality"] == "scion":
                server.addPeer("geonet-" + leg_id, connection["peer"], "geonet")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--national-transport-plan", type=Path,
        help="Explicit 40-city heterogeneous deployment JSON; requires both SCION tools",
    )
    parser.add_argument("--data", type=Path, default=SCRIPT_DIR / "data")
    parser.add_argument("--profile", choices=["ci", "national"], default="national")
    parser.add_argument("--platform", choices=["amd", "arm"], default="amd")
    parser.add_argument("--output", type=Path, default=SCRIPT_DIR / "output-p2")
    parser.add_argument("--seed-root", type=Path, help="Use a specific SEED source checkout")
    parser.add_argument(
        "--gateway-config",
        action="store_true",
        help="Resolve P3 gateway bindings without starting a runtime",
    )
    parser.add_argument(
        "--gateway-runtime", action="store_true", help="Run static IPv4 over GeoNet gateways"
    )
    parser.add_argument(
        "--cross-modal",
        action="store_true",
        help="Add a local MPLS relay before the inter-city GeoNet network",
    )
    parser.add_argument(
        "--scion-binaries", type=Path, help="Optional offline SCION v0.12 binary directory"
    )
    parser.add_argument(
        "--scion-netcat", type=Path, help="SCION netcat executable for explicit SCION legs"
    )
    parser.add_argument(
        "--scion-delivery", choices=["copy", "shared"], default="copy",
        help="Copy binaries into node images (portable) or bind-mount a read-only host directory (same-host only)",
    )
    parser.add_argument(
        "--five-mode-demo", action="store_true",
        help="Opt-in CI dual-stack MPLS/IPv4/IPv6/GeoNet/SCION demo; requires SCION tools",
    )
    parser.add_argument(
        "--internet-map",
        action="store_true",
        help="Add optional upstream topology/geographic/observer bundle",
    )
    parser.add_argument(
        "--map-ports",
        type=int,
        nargs=3,
        default=[18081, 18082, 18083],
        metavar=("OBSERVER", "TOPOLOGY", "GEOGRAPHIC"),
    )
    parser.add_argument(
        "--map-network",
        default="172.29.240.0/24",
        help="Private subnet for the optional map bundle",
    )
    parser.add_argument(
        "--map-offline",
        action="store_true",
        help="Stage map configuration without apt; requires preloaded compatible official images",
    )
    parser.add_argument(
        "--offline-build",
        action="store_true",
        help="Use verified preloaded amd64 images without package downloads",
    )
    parser.add_argument(
        "--isolated-project",
        help="Candidate Compose project: use SEED self-managed networks, unique container/image names and project-scoped maps",
    )
    args = parser.parse_args()
    if args.isolated_project:
        import re
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.isolated_project):
            parser.error("invalid isolated Compose project")
    if args.five_mode_demo and (
        args.profile != "ci" or not args.gateway_runtime
        or not args.cross_modal or not args.scion_binaries or not args.scion_netcat
    ):
        parser.error("--five-mode-demo requires --profile ci --gateway-runtime "
                     "--cross-modal and both SCION tools")
    if args.national_transport_plan and (
        args.profile != "national" or not args.gateway_runtime or not args.scion_binaries
        or args.cross_modal or args.five_mode_demo
    ):
        parser.error("national transport plan requires national runtime and SCION tools, without legacy relay/demo")
    if args.offline_build and (args.platform != "amd" or args.scion_binaries and not (args.five_mode_demo or args.national_transport_plan)):
        parser.error("--offline-build currently supports amd64 GeoNet/MPLS; "
                     "SCION requires the explicit --five-mode-demo adapter")
    if args.offline_build and args.internet_map and not args.map_offline:
        parser.error("--offline-build with maps requires --map-offline")
    if args.map_offline and not args.internet_map:
        parser.error("--map-offline requires --internet-map")
    if bool(args.scion_binaries) != bool(args.scion_netcat):
        parser.error("--scion-binaries and --scion-netcat must be supplied together")
    if args.scion_binaries and not args.gateway_runtime:
        parser.error("SCION transport requires --gateway-runtime")
    if args.scion_netcat and not args.scion_netcat.is_file():
        parser.error("SCION netcat executable not found")
    if args.cross_modal and not args.gateway_runtime:
        parser.error("--cross-modal requires --gateway-runtime")
    if args.seed_root:
        sys.path.insert(0, str(args.seed_root.resolve()))
    from seedemu.compiler import Docker, Platform

    from topology_data import load_topology

    data = load_topology(args.data, args.profile)
    emu, snapshot = build_emulator(data, args.scion_binaries,
                                   multihomed_gateways=bool(args.national_transport_plan),
                                   scion_delivery=args.scion_delivery)
    service = (
        add_gateway_service(emu, data, multihomed_gateways=bool(args.national_transport_plan)) if args.gateway_config or args.gateway_runtime else None
    )
    if args.gateway_runtime:
        for link in data["underlay_links"]:
            source = "modal_" + link["from_city"]
            destination = "modal_" + link["to_city"]
            for left, right in ((source, destination), (destination, source)):
                server = service.getPendingTargets()[left]
                if not any(peer["peer"] == right for peer in server.connections.values()):
                    server.addPeer("test-" + link["id"], right)
        if args.national_transport_plan:
            from transport_plan import load_transport_plan
            from national_deployment import provision_national

            plan = load_transport_plan(data, args.national_transport_plan)
            snapshot["national_deployment"] = provision_national(emu, service, plan)
        snapshot["additional_overlay_policy"] = (
            "explicit_national_transport_plan" if args.national_transport_plan
            else "explicit_test_geonet_on_underlay_edges"
        )
        if args.cross_modal:
            add_cross_modal_relay(emu, data, service)
            snapshot["cross_modal_relay"] = "modal_beijing_relay"
        if args.scion_binaries:
            from seedemu.core.OptionRegistry import OptionRegistry

            no_envsubst = OptionRegistry().scion_use_envsubst("false")
            for asn in emu.getLayer("Base").getAsns():
                asys = emu.getLayer("Base").getAutonomousSystem(asn)
                nodes = [asys.getHost(name) for name in asys.getHosts()]
                nodes.extend(asys.getRouter(name) for name in asys.getRouters())
                nodes.extend(
                    asys.getControlService(name) for name in asys.getControlServices()
                )
                for node in nodes:
                    node.setOption(no_envsubst)
            for server in service.getPendingTargets().values():
                server.scion_netcat = args.scion_netcat.resolve()
                for connection in server.connections.values():
                    if connection["modality"] == "geonet" and not args.national_transport_plan:
                        connection["modality"] = "scion"
            service.addDependency("Scion", False, False)
            snapshot["scion_transport"] = True
        if args.five_mode_demo:
            from seedemu.core.OptionRegistry import OptionRegistry

            option = OptionRegistry().scion_use_envsubst("false")
            for asn in emu.getLayer("Base").getAsns():
                asys = emu.getLayer("Base").getAutonomousSystem(asn)
                nodes = [asys.getHost(name) for name in asys.getHosts()]
                nodes.extend(asys.getRouter(name) for name in asys.getRouters())
                for node in nodes:
                    node.setOption(option)
            add_five_mode_peers(service)
            snapshot["five_mode_demo"] = {
                "inner_families": ["ipv4", "ipv6"],
                "outer_modalities": ["ipv4", "ipv6", "geonet", "scion", "mpls"],
                "ipv6_underlay_scope": "Beijing shared access Ethernet only",
                "default_routing": "static; select individual legs via route API for validation",
            }
        service.enableRuntime()
    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to replace existing output: {output}")
    emu.render()
    if args.national_transport_plan:
        from national_deployment import install_gateway_scion_clients
        install_gateway_scion_clients(emu, plan)
        # Cross-connect networks are materialized during render. Set the MTU
        # through the public Network API before compiler emits Docker bridges.
        from seedemu.core import Network
        for obj in emu.getRegistry().getAll().values():
            if isinstance(obj, Network):
                obj.setMtu(2560)
    if service:
        snapshot["stage"] = (
            "national_heterogeneous_configured" if args.national_transport_plan else
            "P4_static_geonet" if args.gateway_runtime else "P3_bound_gateway_configuration"
        )
        snapshot["modal_services_installed"] = args.gateway_runtime
        snapshot["gateway_configurations"] = {
            name: server.resolved for name, server in service.getPendingTargets().items()
        }
    if args.five_mode_demo or args.national_transport_plan:
        for (_, kind, _), node in emu.getRegistry().getAll().items():
            if kind not in {"hnode", "rnode", "brdnode", "csnode"}:
                continue
            node.addHostName(f"as{node.getAsn()}-{node.getName()}")
    compiler_class = Docker
    if args.offline_build:
        from offline_build import OfflineDocker

        compiler_class = OfflineDocker
    compiler_kwargs = {}
    if args.isolated_project:
        compiler_kwargs.update(
            selfManagedNetwork=True,
            dummyNetworksPool="10.128.0.0/9",
            namingScheme="as{asn}{role}-{displayName}-{primaryIp}",
        )
    compiler = compiler_class(
        platform=Platform.AMD64 if args.platform == "amd" else Platform.ARM64,
        **compiler_kwargs,
    )
    if args.five_mode_demo or args.national_transport_plan:
        from offline_build import configure_offline

        configure_offline(compiler, emu)
        for (_, kind, _), node in emu.getRegistry().getAll().items():
            if kind == "csnode":
                compiler.setImageOverride(node, "handsonsecurity/seedemu-router:2.0")
                node.addBuildCommand("command -v python3")
    if args.offline_build and not (args.five_mode_demo or args.national_transport_plan):
        from offline_build import configure_offline

        configure_offline(compiler, emu)
    snapshot["offline_build"] = args.offline_build
    snapshot["visualization"] = {"enabled": False}
    if args.internet_map:
        from visualization import add_internet_map

        snapshot["visualization"] = add_internet_map(
            emu, compiler, args.map_ports, args.map_network, offline=args.map_offline,
            project=args.isolated_project,
        )
    emu.compile(compiler, str(output))
    if args.isolated_project:
        from candidate_isolation import namespace_compose

        snapshot["candidate_isolation"] = namespace_compose(output, args.isolated_project)
    if args.national_transport_plan:
        # Dummy base-image builds use the output root as their context. Do not
        # send all per-node copies of SCION binaries with those tiny builds.
        (output / ".dockerignore").write_text("*\n!dummies/\n!dummies/**\n")
    (output / "resolved_topology.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"Generated {len(snapshot['cities'])} city ASes and "
        f"{len(snapshot['underlay_links'])} cross-connects in {output}"
    )


if __name__ == "__main__":
    main()
