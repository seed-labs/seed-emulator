#!/usr/bin/env python3
"""Measure route-fault visibility on T03 Heanet. Requires kubeconfig and isolated ClickHouse.
Installs scoped test routes, verifies independent traffic, restores routes and writes raw snapshots.
"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import random
import re
import subprocess

import diamond_miner.queries
import yaml
from verifyReachability import LARGE, verifyReachability
from tc_baywatch import AUTHOR_PROBE_ORIGINS, GROUPS, WcmpPaths
from runWcmpExperiments import ECHO_SERVER, Measurement, now, sample, save
from probeSession import openProbeSession

# Use identical five-tuples at both payload sizes. Linux IP_PMTUDISC_DO sets DF.
ECHO_DF = """
import errno, json, socket, sys
src, dst = sys.argv[1:3]
rows = []
for port in json.loads(sys.argv[3]):
    for size in (64, 1200):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.IPPROTO_IP, 10, 2)
            sock.settimeout(0.4)
            sock.bind((src, port))
            sock.connect((dst, 33435))
            payload = bytes([size % 255]) * size
            try:
                sock.send(payload)
                status = 'ok' if sock.recv(2048) == payload else 'wrong_reply'
            except socket.timeout:
                status = 'timeout'
            except OSError as e:
                status = errno.errorcode.get(e.errno, str(e.errno))
            rows.append([port, size, status])
print(json.dumps(rows))
"""


def readRoutes(paths, origin):
    """Read installed destination, return and standby FIB entries in this site's test table."""
    g = paths.group
    sites = {
        "origin": (origin, g.target_ip),
        "ingress": (g.ingress, g.target_ip),
        "return": (g.sink, g.source_ip),
        "standby": (g.branches[1], g.target_ip),
    }
    return {
        label: json.loads(
            paths.run(site, "ip", "-j", "route", "show", "table", paths.table, "exact", address + "/32")
        )
        for label, (site, address) in sites.items()
    }


def checkStandby(paths):
    """Test the backup branch's route from its own interface to the fixed sink."""
    g = paths.group
    peer = g.branches[1]
    local, _ = paths.link(g.sink, peer)
    result = subprocess.run(
        [
            *paths.command(peer),
            "env",
            "LC_ALL=C",
            "ping",
            "-n",
            "-I",
            local,
            "-c",
            "2",
            "-i",
            "0.2",
            "-W",
            "1",
            g.target_ip,
        ],
        capture_output=True,
        text=True,
    )
    return dict(
        ok=result.returncode == 0
        and bool(re.search(r"2 packets transmitted, 2 (?:packets )?received", result.stdout)),
        code=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
    )


def measureTraffic(paths, origin, reverse, ports):
    """Measure DF echoes at origin, the observed reverse first hop, and an independent standby canary."""
    g = paths.group
    echo = json.loads(
        paths.run(origin, "python3", "-c", ECHO_DF, g.source_ip, g.target_ip, json.dumps(ports))
    )
    rev = reverse([[p, 1] for p in ports[:8]])
    return dict(echo=echo, reverse=rev, standby=checkStandby(paths))


def checkHealthy(traffic, expected):
    """Require full business reachability, the expected reverse hop and a working standby canary."""
    if not (
        all(status == "ok" for _, _, status in traffic["echo"])
        and all(obs["ip"] == expected for obs in traffic["reverse"])
        and traffic["standby"]["ok"]
    ):
        raise RuntimeError(f"Traffic gate failed: {traffic}")


def applyEvent(event, paths, origin, restore):
    """Apply the specified intervention. Register its inverse in the supplied cleanup stack."""
    g = paths.group
    if event in ("withdrawal", "weight_error"):
        restore.callback(paths.weights, [1, 1])
        paths.weights([0, 1] if event == "withdrawal" else [9, 1])
    elif event == "rare_withdrawal":
        restore.callback(paths.weights, [256, 1])
        paths.weights([1, 0])
    elif event == "return_switch":
        restore.callback(paths.route, g.sink, g.source_ip, g.branches[0])
        paths.route(g.sink, g.source_ip, g.branches[1])
    elif event == "route_mtu":
        restore.callback(paths.route, origin, g.target_ip, g.source)
        paths.route(origin, g.target_ip, g.source, mtu=900)
    elif event == "standby_failure":
        paths.blackhole(g.branches[1], restore)
    elif event != "no_change":
        raise ValueError(event)


def measureFaults(args, paths, stack):
    """Calibrate four profiles and capture independently injected events using paired seeds."""
    from authorMeasurement import run_trial

    g = paths.group
    origin = AUTHOR_PROBE_ORIGINS[g.name]
    paths.install(probe_origin=origin)
    for node, src, dst in [(origin, g.source_ip, g.target_ip), (g.sink, g.target_ip, g.source_ip)]:
        reply = paths.run(node, "env", "LC_ALL=C", "ping", "-I", src, "-n", "-c", "3", dst)
        if not re.search(r"3 packets transmitted, 3 (?:packets )?received", reply):
            raise RuntimeError(reply)
        save(args.directory, "ping-" + src, dict(reply=reply, timestamp=now()))
    command = paths.command(origin)
    trace = stack.enter_context(
        openProbeSession(command, g.source_ip, g.target_ip, terminal=True, first_ttl=2)
    )
    site = Measurement(paths, None, trace, args.directory)
    profiles = ([256, 1], [1, 0]) if args.rare_withdrawal else ([1, 1], [9, 1], [0, 1], [1, 0])
    rare_ports = []
    for i, weights in enumerate(profiles):
        calibration = site.calibrate(
            weights, 61100 + i, f"weights-{weights[0]}-{weights[1]}", 4096 if weights == [256, 1] else 640
        )
        if weights == [256, 1]:
            rare_ports = [
                r["port"]
                for r in calibration["rows"]
                if site.observed(r) == [site.parent, site.children[1], g.target_ip]
            ]
            if not rare_ports:
                raise RuntimeError("Calibration did not establish a live rare branch")

    scheduled = stack.enter_context(openProbeSession(command, g.source_ip, g.target_ip, scheduled=True))
    reverse = stack.enter_context(
        openProbeSession(paths.command(g.sink), g.target_ip, g.source_ip, scheduled=True)
    )
    server = stack.enter_context(
        subprocess.Popen(
            [*paths.command(g.sink), "python3", "-u", "-c", ECHO_SERVER, g.target_ip],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
    )
    stack.callback(server.stdin.close)
    if server.stdout.readline().strip() != "ready":
        raise RuntimeError("Echo server did not start")
    normal_reverse = paths.link(g.sink, g.branches[0])[0]
    for rep in range(args.repetitions):
        seed = (731000 if args.rare_withdrawal else 721000) + rep
        ports = sample(890000 + rep, 32, calibration=True)
        layouts = [("rare", [256, 1])] if args.rare_withdrawal else [("equal", [1, 1]), ("primary", [1, 0])]
        for layout, weights in layouts:
            tag = f"{rep:02d}-{layout}"
            site.activate(weights, tag)
            baseline_fib = readRoutes(paths, origin)

            def snapshot(name, started):
                before = readRoutes(paths, origin)
                traffic = measureTraffic(paths, origin, reverse, ports)
                if rare_ports:
                    witnesses = trace(rare_ports)
                    expected = site.children[0 if name == "rare_withdrawal" else 1]
                    if {r["port"] for r in witnesses} != set(rare_ports) or not all(
                        site.observed(r) == [site.parent, expected, g.target_ip] for r in witnesses
                    ):
                        raise RuntimeError(
                            f"{name}: an independent rare branch witness missed the expected path"
                        )
                    traffic["rare_witnesses"] = witnesses
                snap_start = now()
                trial = run_trial(
                    g.source_ip, g.target_ip, scheduled, seed, args.database, "baywatch_em", args.directory
                )
                snap_end = now()
                after = readRoutes(paths, origin)
                if before != after:
                    raise RuntimeError("Test FIB changed during measurement")
                save(
                    args.directory,
                    tag + "-" + name,
                    dict(
                        name=name,
                        layout=layout,
                        repetition=rep,
                        seed=seed,
                        started=started,
                        snap_start=snap_start,
                        snap_end=snap_end,
                        fib=before,
                        traffic=traffic,
                        bootstrap=trial,
                    ),
                )
                print(f"{tag} {name} {snap_end}", flush=True)
                return traffic, before

            baseline, _ = snapshot("baseline", now())
            checkHealthy(baseline, normal_reverse)
            events = {
                "equal": ["no_change", "withdrawal", "weight_error", "return_switch", "route_mtu"],
                "primary": ["standby_failure"],
                "rare": ["rare_withdrawal"],
            }[layout]
            random.Random(seed).shuffle(events)
            for event in events:
                started = now()
                with ExitStack() as restore:
                    applyEvent(event, paths, origin, restore)
                    traffic, fib = snapshot(event, started)
                    if event != "no_change" and fib == baseline_fib:
                        raise RuntimeError(f"{event}: no FIB change")
                    if event == "return_switch" and not all(
                        o["ip"] == paths.link(g.sink, g.branches[1])[0] for o in traffic["reverse"]
                    ):
                        raise RuntimeError("Reverse path did not switch")
                    if event == "standby_failure" and (
                        fib["standby"][0].get("type") != "blackhole" or traffic["standby"]["ok"]
                    ):
                        raise RuntimeError("Standby failure unverified")
                recovered = measureTraffic(paths, origin, reverse, ports)
                recovered_fib = readRoutes(paths, origin)
                save(
                    args.directory,
                    tag + "-" + event + "-restored",
                    dict(timestamp=now(), fib=recovered_fib, traffic=recovered),
                )
                checkHealthy(recovered, normal_reverse)
                if recovered_fib != baseline_fib:
                    raise RuntimeError(f"{event}: recovery FIB differs")
            checkHealthy(snapshot("recovered", now())[0], normal_reverse)


def writeCleanupAudit(paths, output, extra_sites=()):
    """After cleanup, check the participating router namespaces for test policy, FIB and loopback state."""
    g = paths.group
    checks = []
    for site in (AUTHOR_PROBE_ORIGINS[g.name], g.source, g.ingress, *g.branches, g.sink, *extra_sites):
        rules = json.loads(paths.run(site, "ip", "-j", "rule"))
        routes = json.loads(paths.run(site, "ip", "-j", "route", "show", "table", "all"))
        loopbacks = json.loads(paths.run(site, "ip", "-j", "addr", "show", "dev", "lo"))
        checks.append(
            dict(
                site=site,
                pod=paths.pod(site),
                rules=[
                    r
                    for r in rules
                    if str(r.get("table")) == paths.table or r.get("priority") == int(paths.table)
                ],
                routes=[r for r in routes if str(r.get("table")) == paths.table],
                aliases=[
                    a["local"]
                    for link in loopbacks
                    for a in link.get("addr_info", [])
                    if a.get("local") in {g.source_ip, g.target_ip}
                ],
            )
        )
    states = subprocess.check_output(
        [
            *paths.kubectl,
            "get",
            "pods",
            "--no-headers",
            "-o",
            'custom-columns=NAME:.metadata.name,READY:.status.conditions[?(@.type=="Ready")].status',
        ],
        text=True,
    ).splitlines()
    ready = sum(line.split()[-1] == "True" for line in states)
    passed = all(not (r["rules"] or r["routes"] or r["aliases"]) for r in checks)
    output.write_text(
        json.dumps(
            dict(
                timestamp=now(),
                namespace=paths.kubectl[-1],
                table=paths.table,
                pods=len(states),
                ready=ready,
                passed=passed,
                checks=checks,
            ),
            indent=2,
        )
        + "\n"
    )
    if not passed:
        raise RuntimeError("Test routing state remains after cleanup")


def main():
    """Run reachability gates around the scoped test, using a new evidence directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--kubeconfig", required=True, type=Path)
    parser.add_argument("--database", required=True)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument(
        "--rare-withdrawal",
        action="store_true",
        help="Test withdrawal of a calibrated, active 1/257-probability branch",
    )
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("Positive repetitions required")
    args.directory.mkdir(parents=True, exist_ok=False)
    scratch = args.directory / "scratch"
    scratch.mkdir()
    os.environ["BAYWATCH_OUTPUT_DIR"] = str(scratch.resolve())
    if not verifyReachability(args.config, args.kubeconfig, args.directory / "reachability.json"):
        raise RuntimeError("Baseline network reachability failed")
    namespace = yaml.safe_load(args.config.read_text())["compiler"]["namespace"]
    with ExitStack() as stack:
        paths = WcmpPaths(GROUPS[0], args.kubeconfig, namespace, stack)
        stack.callback(writeCleanupAudit, paths, args.directory / "cleanup.json")

        def checkBaseNetwork():
            """Check base routes even when the fault run exits early."""
            if not verifyReachability(args.config, args.kubeconfig, args.directory / "restored.json"):
                raise RuntimeError("Final network reachability failed")

        stack.callback(checkBaseNetwork)
        measureFaults(args, paths, stack)


if __name__ == "__main__":
    main()
