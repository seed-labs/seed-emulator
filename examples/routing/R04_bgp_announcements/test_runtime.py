#!/usr/bin/env python3
"""Check provider-customer policy and large communities on live routers."""

from __future__ import annotations

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from seedemu.testing import ComposeRuntimeTest

BACKEND_LABEL = "org.seedsecuritylabs.seedemu.meta.seedemu_routing_backend"


def route_check(backend: str, origin: int, communities: list[str], local_pref: int | None) -> str:
    prefix = f"172.20.{origin}.0/24"
    if backend == "frr":
        # Match the preference and all communities on the same valid path.
        pref = f" and .localpref == {local_pref}" if local_pref is not None else ""
        return f"""vtysh -c 'show bgp ipv4 unicast {prefix} json' | jq -e '
            .paths[]? | select(.valid{pref}) | (.largeCommunity.string // "")
            | split(" ") | select(({json.dumps(communities)} - .) == [])'"""

    # BIRD prints (ASN, value, 0) tuples. Filter on the BGP attribute,
    # independent of the preference assigned to the BIRD static protocol.
    where = f"net = {prefix}"
    if local_pref is not None:
        where += f" && (bgp_local_pref = {local_pref})"
    command = (
        f"birdc 'show route table t_bgp all where {where}' | "
        "tr -d '[:blank:]' | grep -F 'BGP.large_community:'"
    )
    for tag in communities:
        command += f" | grep -F '({tag.replace(':', ',')})'"
    return command


def no_leak_check(backend: str, blocked: int) -> str:
    # Repeat both customer routes as positive controls in the same snapshot.
    prefix = f"172.20.{blocked}.0/24"
    if backend == "frr":
        return f"""vtysh -c 'show bgp ipv4 unicast json' | jq -e '.routes |
            has("172.20.150.0/24") and has("172.20.180.0/24")
            and (has("{prefix}") | not)'"""
    return f"""birdc 'show route table t_bgp' | awk -v blocked={prefix} '
        $1 == "172.20.150.0/24" {{ customer = 1 }}
        $1 == "172.20.180.0/24" {{ speaker = 1 }}
        $1 == blocked {{ leak = 1 }}
        END {{ exit !(customer && speaker && !leak) }}'"""


def check_routes(test: ComposeRuntimeTest, routers: dict) -> None:
    # BIRD and FRR originate LOCAL. AS180 starts with next-hop self and
    # receives its first policy community when AS3 imports the announcement.
    as3_preferences = {3: 40, 2: 10, 4: 10, 150: 30, 180: 30}
    routes = [
        (3, 3, []),
        (3, 2, ["3:3:0"]),
        (3, 4, ["3:3:0"]),
        (3, 150, ["3:1:0"]),
        (3, 180, ["3:1:0"]),
        (150, 2, ["3:3:0", "150:3:0"]),
        (150, 4, ["3:3:0", "150:3:0"]),
        (150, 3, ["150:3:0"]),
        (150, 180, ["3:1:0", "150:3:0"]),
    ]
    for provider in (2, 4):
        routes.append((provider, 3, [f"{provider}:1:0"]))
        for customer in (150, 180):
            routes.append((provider, customer, ["3:1:0", f"{provider}:1:0"]))

    for receiver, origin, tags in routes:
        expected = tags if origin == 180 else [f"{origin}:0:0", *tags]
        local_pref = as3_preferences[origin] if receiver == 3 else None
        backend = routers[receiver].labels[BACKEND_LABEL]
        name = f"AS{receiver} has 172.20.{origin}.0/24 with {' '.join(expected)}"
        if local_pref is not None:
            name += f" and LOCAL_PREF {local_pref}"
        result = test.exec_check(
            name, routers[receiver], route_check(backend, origin, expected, local_pref),
            retries=30,
            interval=3,
        )
        if result["exit"]:
            return

    # Wait for all expected paths before testing provider-to-provider leaks.
    for receiver, blocked in [(2, 4), (4, 2)]:
        backend = routers[receiver].labels[BACKEND_LABEL]
        test.exec_check(
            f"AS{receiver} does not learn AS{blocked} through AS3",
            routers[receiver],
            no_leak_check(backend, blocked),
            retries=1,
        )


def main() -> int:
    test = ComposeRuntimeTest(__file__)
    routers = {asn: test.require_service(asn, "r") for asn in (2, 3, 4, 150, 180)}
    if all(routers.values()):
        backend = routers[180].labels.get(BACKEND_LABEL)
        test.structural_check("AS180 uses ExaBGP", backend == "exabgp", str(backend))
        check_routes(test, routers)
    test.write_summary("bgp-announcements-runtime-test.json")
    return test.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
