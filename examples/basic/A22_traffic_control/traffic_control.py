#!/usr/bin/env python3
"""A22: apply copper access, multi-mode IX and single-mode backbone profiles to B00."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from examples.internet.B00_mini_internet import mini_internet
from seedemu.compiler import Docker, Platform
from seedemu.containerBundle import InternetMap
from seedemu.core import CopperCategory, CopperProfile, Emulator, FiberMode, FiberProfile
from seedemu.layers import TrafficControl


# Approximate site coordinates for B00's six exchanges.
SITES = {
    100: (40.71, -74.01, "New York"),
    101: (37.34, -121.89, "San Jose"),
    102: (41.88, -87.63, "Chicago"),
    103: (25.76, -80.19, "Miami"),
    104: (42.36, -71.06, "Boston"),
    105: (29.76, -95.37, "Houston"),
}

# Stub AS -> (local IX, access medium). AS154 includes B00's extra host at .129.
ACCESS = {
    150: (100, CopperCategory.CAT5),
    151: (100, CopperCategory.CAT5E),
    152: (101, CopperCategory.CAT6),
    153: (101, CopperCategory.CAT6A),
    154: (102, CopperCategory.CAT5),
    160: (103, CopperCategory.CAT5E),
    161: (103, CopperCategory.CAT6),
    162: (103, CopperCategory.CAT6A),
    163: (104, CopperCategory.CAT5),
    164: (104, CopperCategory.CAT5E),
    170: (105, CopperCategory.CAT6),
    171: (105, CopperCategory.CAT6A),
}

# Illustrative access delays in ms. Each category keeps its preset bandwidth.
ACCESS_DELAY = {
    CopperCategory.CAT5: 0.8,
    CopperCategory.CAT5E: 0.4,
    CopperCategory.CAT6: 0.2,
    CopperCategory.CAT6A: 0.1,
}


def build_emulator() -> Emulator:
    """Reuse B00's route servers, private peerings, eBGP, iBGP and OSPF."""
    # Two hosts in each stub plus AS154's extra host give A22 its 58 nodes.
    emu = mini_internet.build_emulator(hosts_per_as=2)
    base = emu.getLayer("Base")

    # 1. All ports at an exchange share a local multi-mode fabric.
    for ix, location in SITES.items():
        exchange = base.getInternetExchange(ix)
        exchange.getRouteServerNode().setGeo(*location)
        lan = exchange.getPeeringLan()
        lan.setDisplayName(f"{location[2]}-IX{ix}")
        lan.setProfile(FiberProfile(mode=FiberMode.MULTI_MODE, baseLatency=0.1, jitter=5))
        lan.setLabel("tc.profile", FiberMode.MULTI_MODE.value)

    # 2. B00 names each transit router r<IX>. The two endpoint locations drive
    # the delay, jitter and loss for each inter-city single-mode link.
    for asn in (2, 3, 4, 11, 12):
        system = base.getAutonomousSystem(asn)
        for name in system.getRouters():
            ix = int(name.removeprefix("r"))
            system.getRouter(name).setGeo(*SITES[ix])
        for name in system.getNetworks():
            link = system.getNetwork(name)
            link.setProfile(FiberProfile(
                mode=FiberMode.SINGLE_MODE,
                bandwidth=500_000_000 if asn in (11, 12) else None,
                baseLatency=0.5, jitter=2, packetDrop=0.01, lossPer100Km=0.001,
                propagationSpeed=200_000_000,
            ))
            link.setLabel("tc.profile", FiberMode.SINGLE_MODE.value)

    # 3. A stub's hosts and its gateway share the same copper access LAN.
    for asn, (ix, category) in ACCESS.items():
        system = base.getAutonomousSystem(asn)
        system.getRouter("router0").setGeo(*SITES[ix])
        for name in system.getHosts():
            system.getHost(name).setGeo(*SITES[ix])
        lan = system.getNetwork("net0")
        lan.setProfile(CopperProfile(
            category=category, baseLatency=ACCESS_DELAY[category], jitter=5, packetDrop=0.05,
        ))
        lan.setLabel("tc.profile", category.value)

    emu.addLayer(TrafficControl())
    return emu


def print_links(emu: Emulator) -> None:
    """All local ports are uniform and B00 backbone links are symmetric."""
    print("Network               Profile        Mbit/s    Delay(ms)   Jitter(ms)    Loss(%)")
    for (scope, kind, name), net in emu.getRegistry().getAll().items():
        if kind != "net" or net.getProfile() is None:
            continue
        (_, src), (_, dst) = net.getEndpoints()[:2]
        medium = net.getLabel()["tc.profile"]
        rate = net.getProfile().calculateBandwidth() / 1_000_000
        print(f"{scope + '/' + name:<22}{medium:<14}{rate:>7.0f}"
              f"{src.getLatency(dst):>13.3f}{src.getJitter(dst):>13.3f}"
              f"{src.getPacketDrop(dst):>11.4f}")


def run(output=None, platform=Platform.AMD64, override=True, dumpfile=None):
    emu = build_emulator()
    if dumpfile is not None:
        emu.dump(str(dumpfile))
        return
    emu.render()
    print_links(emu)
    docker = Docker(platform=platform)
    internet_map = InternetMap(emu, ".map.seed")
    internet_map.setPorts(list(range(8081, 8089)))
    docker.addContainerBundle(internet_map)
    directory = Path(output or SCRIPT_DIR / "output").resolve()
    directory.parent.mkdir(parents=True, exist_ok=True)
    emu.compile(docker, str(directory), override=override)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("legacy_platform", nargs="?", choices=("amd", "arm"))
    parser.add_argument("--platform", choices=("amd", "arm"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dumpfile", type=Path)
    parser.add_argument("--no-override", action="store_true")
    args = parser.parse_args()
    run(output=args.output, platform=mini_internet.resolve_platform(args.platform or args.legacy_platform),
        override=not args.no_override, dumpfile=args.dumpfile)
