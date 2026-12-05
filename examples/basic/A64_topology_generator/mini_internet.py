#!/usr/bin/env python3
"""Build five transit AS backbones from IX weights and locations using B00's eBGP peerings."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from seedemu.compiler import Docker, Platform  # noqa: E402
from seedemu.containerBundle import InternetMap  # noqa: E402
from seedemu.core import Emulator, OptionMode, OptionRegistry  # noqa: E402
from seedemu.layers import Base, Ebgp, Ibgp, Ospf, PeerRelationship, Routing  # noqa: E402
from seedemu.utilities import DS3Topology, Makers  # noqa: E402


# Each IX location is a (latitude, longitude, city) tuple.
IX_LOCATIONS = {
    100: (30.5728, 104.0668, "Chengdu"),
    101: (39.9042, 116.4074, "Beijing"),
    102: (34.3416, 108.9398, "Xian"),
    103: (23.1291, 113.2644, "Guangzhou"),
    104: (31.2304, 121.4737, "Shanghai"),
    105: (30.2741, 120.1551, "Hangzhou"),
}
# Each transit AS compares the weights of the IXes it connects to.
IX_WEIGHTS = {100: 12, 101: 5, 102: 1, 103: 1, 104: 1, 105: 1}
# IXes omitted here use the default link medium (None).
IX_MEDIA = {100: "fiber", 101: "copper"}
DEFAULT_OUTPUT = SCRIPT_DIR / "output-mini-internet"
TOPOLOGY_MODELS = {"ds3": DS3Topology, "geo_des": DS3Topology}


def parse_args() -> argparse.Namespace:
    """Parse the platform, output, and transit topology options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("legacy_platform", nargs="?", choices=["amd", "arm"])
    parser.add_argument("--platform", choices=["amd", "arm"])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--dumpfile")
    parser.add_argument("--hosts-per-as", type=int, default=2)
    parser.add_argument("--algorithm", choices=TOPOLOGY_MODELS, default="ds3",
                        help="inter-PoP topology model (geo_des is an alias for ds3)")
    parser.add_argument("--topology-seed", type=int, help="random seed for inter-PoP links")
    parser.add_argument("--planes", type=int, default=2, help="planes per PoP (default 2)")
    parser.add_argument("--rr-num", type=int,
                        help="route reflectors per AS (default based on PoP count, 0 for full mesh)")
    parser.add_argument("--override", dest="override", action="store_true", default=True)
    parser.add_argument("--no-override", dest="override", action="store_false")
    parser.add_argument("--skip-render", dest="render", action="store_false", default=True,
                        help="stop before rendering (use --dumpfile to save the emulator)")
    args = parser.parse_args()
    args.platform = args.platform or args.legacy_platform or "amd"
    return args


def resolve_platform(name: str) -> Platform:
    """Map the command-line architecture to a Docker compiler platform."""
    return Platform.AMD64 if name == "amd" else Platform.ARM64


def build_emulator(hosts_per_as=2, *, plane_num=2, model=None, topology_seed=None,
                   rr_num=None) -> Emulator:
    """Configure six IXes and generate a backbone for each of the five transit ASes."""
    emu = Emulator()
    ebgp = Ebgp()
    base = Base()

    for ix, (lat, lon, city) in IX_LOCATIONS.items():
        exchange = base.createInternetExchange(ix).setWeight(IX_WEIGHTS[ix])
        lan = exchange.getPeeringLan()
        lan.setDisplayName(f"{city}-IX{ix}")
        lan.setLabel("geo.lat", f"{lat:.6f}")
        lan.setLabel("geo.lon", f"{lon:.6f}")
        lan.setBandwidthType(IX_MEDIA.get(ix))
        lan.setDisplayName(city)
        server = exchange.getRouteServerNode()
        server.setGeo(lat, lon, city)
        server.setLabel("geo.lat", f"{lat:.6f}")
        server.setLabel("geo.lon", f"{lon:.6f}")

    # Create the IX-facing routers before the model adds each AS's internal links.
    transit_exchanges = {
        2: [100, 101, 102, 105],
        3: [100, 103, 104, 105],
        4: [100, 102, 104],
        11: [102, 105],
        12: [101, 104],
    }
    for asn, exchanges in transit_exchanges.items():
        ix_locations = {ix: IX_LOCATIONS[ix] for ix in exchanges}
        Makers.makeTransitAsWithLocation(base, asn, ix_locations)

    # Connect the twelve B00 stub ASes to their original IXes.
    Makers.makeStubAsWithHosts(emu, base, 150, 100, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 151, 100, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 152, 101, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 153, 101, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 154, 102, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 160, 103, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 161, 103, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 162, 103, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 163, 104, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 164, 104, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 170, 105, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 171, 105, hosts_per_as)

    # Preserve the extra B00 host's fixed address and runtime kernel settings.
    as154 = base.getAutonomousSystem(154)
    new_host = as154.createHost("host_new").joinNetwork("net0", address="10.154.0.129")
    o = OptionRegistry().sysctl_netipv4_conf_rp_filter(
        {"all": False, "default": False, "net0": False},
        mode=OptionMode.RUN_TIME,
    )
    new_host.setOption(o)

    o = OptionRegistry().sysctl_netipv4_udp_rmem_min(5000, mode=OptionMode.RUN_TIME)
    new_host.setOption(o)

    # Route server sessions from B00.
    ebgp.addRsPeers(100, [2, 3, 4])
    ebgp.addRsPeers(102, [2, 4])
    ebgp.addRsPeers(104, [3, 4])
    ebgp.addRsPeers(105, [2, 3])

    # Private provider-customer sessions from B00.
    ebgp.addPrivatePeerings(100, [2], [150, 151], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(100, [3], [150], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(101, [2], [12], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(101, [12], [152, 153], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(102, [2, 4], [11, 154], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(102, [11], [154], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(103, [3], [160, 161, 162], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(104, [3, 4], [12], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(104, [4], [163], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(104, [12], [164], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(105, [3], [11, 170], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(105, [11], [171], PeerRelationship.Provider)

    emu.addLayer(base)
    emu.addLayer(Routing())
    emu.addLayer(ebgp)
    emu.addLayer(Ibgp())
    emu.addLayer(Ospf())
    if model is None:
        model = DS3Topology()
    for asn in transit_exchanges:
        transit = base.getAutonomousSystem(asn)
        transit.generateNetworkTopology(
            model=model, plane_num=plane_num, topologySeed=topology_seed,
        )
        transit.generateRRTopology(rr_num)
    return emu


def run(
    dumpfile=None,
    hosts_per_as=2,
    output=None,
    platform=Platform.AMD64,
    override=True,
    render=True,
    *,
    plane_num=2,
    model=None,
    topology_seed=None,
    rr_num=None,
):
    """Save the emulator or render and compile the Docker deployment with InternetMap."""
    emu = build_emulator(hosts_per_as, plane_num=plane_num, model=model,
                         topology_seed=topology_seed, rr_num=rr_num)
    if dumpfile is not None:
        emu.dump(dumpfile)
        return
    if not render:
        return

    emu.render()

    docker = Docker(platform=platform)
    # Ports for the traffic collector, topology view, and geographic view.
    internet_map_bundle = InternetMap(emu, ".map.seed")
    internet_map_bundle.setPorts([8081, 8082, 8083])
    docker.addContainerBundle(internet_map_bundle)
    output_dir = Path(output or DEFAULT_OUTPUT).resolve()
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    emu.compile(docker, str(output_dir), override=override)


def main() -> int:
    """Build the mini Internet using the requested topology and platform."""
    args = parse_args()
    run(
        dumpfile=args.dumpfile,
        hosts_per_as=args.hosts_per_as,
        output=args.output,
        platform=resolve_platform(args.platform),
        override=args.override,
        render=args.render,
        plane_num=args.planes,
        model=TOPOLOGY_MODELS[args.algorithm](),
        topology_seed=args.topology_seed,
        rr_num=args.rr_num,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
