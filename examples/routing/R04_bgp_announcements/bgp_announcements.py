#!/usr/bin/env python3
"""Originate five IPv4 prefixes across four private provider-customer links."""

import argparse
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parents[2]))

from seedemu.compiler import Docker, Platform
from seedemu.core import Emulator
from seedemu.layers import Base, Ebgp, PeerRelationship, Routing


def build_emulator(transit_backend: str = "frr") -> Emulator:
    emu = Emulator()
    base = Base()
    ebgp = Ebgp()

    routers = {}
    for asn, backend in [(2, "bird"), (4, "frr"), (3, transit_backend), (150, "bird"), (180, "exabgp")]:
        system = base.createAutonomousSystem(asn)
        router = system.createRouter("r", routingBackend=backend)
        # No interface owns this prefix. Only addAnnouncement can originate it.
        router.addAnnouncement(f"172.20.{asn}.0/24")
        routers[asn] = router

    for ix, provider, customer in [(100, 2, 3), (101, 4, 3), (102, 3, 150), (103, 3, 180)]:
        base.createInternetExchange(ix, create_rs=False)
        routers[provider].joinNetwork(f"ix{ix}")
        routers[customer].joinNetwork(f"ix{ix}")
        ebgp.addPrivatePeering(ix, provider, customer, PeerRelationship.Provider)

    emu.addLayer(base)
    emu.addLayer(Routing())
    emu.addLayer(ebgp)
    return emu


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=["amd", "arm"], default="amd")
    parser.add_argument("--transit-backend", choices=["bird", "frr"], default="frr",
                        help="routing backend for AS3 (default FRR)")
    parser.add_argument("--output", type=Path, default=SCRIPT_DIR / "output")
    args = parser.parse_args()
    platform = Platform.ARM64 if args.platform == "arm" else Platform.AMD64
    emu = build_emulator(args.transit_backend)
    emu.render()
    emu.compile(Docker(platform=platform), str(args.output.resolve()), override=True)


if __name__ == "__main__":
    main()
