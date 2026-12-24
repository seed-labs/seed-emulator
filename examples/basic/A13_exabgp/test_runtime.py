#!/usr/bin/env python3

from __future__ import annotations

import time

from seedemu.testing import ComposeRuntimeTest


def main() -> int:
    test = ComposeRuntimeTest(__file__)

    router = test.require_service(2, "router0")
    speaker = test.require_service(180, "exabgp")

    if speaker:
        # Give the routers time to converge before initiating BGP sessions.
        time.sleep(60)
        test.exec_check("Start ExaBGP on AS180", speaker, "sh /etc/exabgp/start.sh", retries=1)
        test.exec_check(
            "ExaBGP speaker process is running", speaker, "pgrep -x exabgp >/dev/null", retries=1
        )
        test.exec_check(
            "ExaBGP manual control FIFO is available", speaker, "test -p /run/exabgp/manual.in",
            retries=1,
        )

    if router:
        test.exec_check("AS2 router starts BIRD", router, "pgrep -x bird >/dev/null")
        test.exec_check(
            "AS2 router peers with ExaBGP speaker",
            router,
            "grep -q 'neighbor 10.100.0.180 as 180' /etc/bird/bird.conf",
        )
        test.exec_check(
            "AS2 router keeps ExaBGP out of routing backend",
            router,
            "test ! -e /etc/frr/frr.conf",
        )
        test.exec_check(
            "AS2 router eBGP session with AS180 is established",
            router,
            "birdc show protocols c_as180 | grep -q 'Established'",
            retries=15,
        )
        test.exec_check(
            "AS2 router receives AS180 announcement",
            router,
            "birdc show route table t_bgp 198.51.100.0/24 | grep -Fq '[c_as180 '",
            retries=15,
        )

    if speaker:
        test.exec_check(
            "ExaBGP config peers with AS2 router",
            speaker,
            "grep -q 'neighbor 10.100.0.2' /etc/exabgp/exabgp.conf",
        )
        test.exec_check(
            "ExaBGP config enables manual-control process",
            speaker,
            "grep -q 'processes \\[ manual-control \\]' /etc/exabgp/exabgp.conf",
        )
        test.exec_check(
            "ExaBGP config announces static IPv4 route",
            speaker,
            "grep -q 'route 198.51.100.0/24 next-hop self' /etc/exabgp/exabgp.conf",
        )
        test.exec_check("ExaBGP speaker reaches AS2 router", speaker, "ping -c 3 10.100.0.2 >/dev/null")

    test.write_summary("a13-runtime-test.json")
    return test.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
