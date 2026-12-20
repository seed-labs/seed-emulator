#!/usr/bin/env python3

from __future__ import annotations

from seedemu.testing import ComposeRuntimeTest


def main() -> int:
    test = ComposeRuntimeTest(__file__)

    router = test.require_service(2, "router0")
    speaker = test.require_service(180, "exabgp")

    if router:
        test.exec_check("AS2 router starts BIRD", router, "pgrep -x bird >/dev/null")
        test.exec_check(
            "AS2 router peers with ExaBGP speaker",
            router,
            "grep -q 'neighbor 10.100.0.180 as 180' /etc/bird/bird.conf",
        )
        test.exec_check(
            "AS2 learns the static route from AS180",
            router,
            "birdc show route 198.51.100.0/24 | grep -q 'c_as180'",
            retries=15,
        )

    if speaker:
        backend = speaker.labels.get("org.seedsecuritylabs.seedemu.meta.seedemu_routing_backend")
        test.structural_check("AS180 uses ExaBGP", backend == "exabgp", str(backend))
        test.exec_check("AS180 disables IP forwarding", speaker, "grep -qx 0 /proc/sys/net/ipv4/ip_forward")
        test.exec_check("AS180 runs no BIRD or FRR daemons", speaker, "! pgrep -x 'bird|bgpd|ospfd' >/dev/null")
        test.exec_check("ExaBGP speaker process is running", speaker, "pgrep -f '[e]xabgp /etc/exabgp/exabgp.conf' >/dev/null")
        test.exec_check("ExaBGP manual control FIFO is available", speaker, "test -p /run/exabgp/manual.in")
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

    if speaker and router:
        prefix = "203.0.113.0/24"
        for action in ("announce", "withdraw"):
            test.exec_check(
                "ExaBGP accepts a manual {}".format(action), speaker,
                "timeout 5 sh -c 'echo {} route {} next-hop self > /run/exabgp/manual.in'".format(action, prefix),
                retries=2,
            )
            test.exec_check(
                "AS2 observes the manual {}".format(action), router,
                "routes=$(birdc show route protocol c_as180) && "
                "echo \"$routes\" | grep -Fq 198.51.100.0/24 && "
                "{}echo \"$routes\" | grep -Fq {}".format("! " if action == "withdraw" else "", prefix),
                retries=10, interval=1,
            )

    test.write_summary("a13-runtime-test.json")
    return test.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
