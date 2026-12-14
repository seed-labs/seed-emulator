#!/usr/bin/env python3
"""Compare real BayWatch EM snapshots across three Heanet route faults and a planned reweighting."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import random
import re
import subprocess

from runFaultVisibility import ECHO_DF, writeCleanupAudit
from runWcmpExperiments import ECHO_SERVER, now, save
from verifyReachability import LARGE, verifyReachability
from tc_baywatch import AUTHOR_PROBE_ORIGINS, GROUPS, WcmpPaths
from probeSession import openProbeSession
import yaml

# After the second ECMP next hop, use the existing Heanet interfaces to reach the common sink.
DOWNSTREAM = (("873", "e825c2"), ("873", "e205c2"))
EVENTS = ("withdrawal", "weight_error", "downstream_blackhole", "planned_weight")


def extend_second_branch(paths, stack):
    g = paths.group
    chain = (g.branches[1], *DOWNSTREAM, g.sink)
    for prev, node, following in zip(chain, chain[1:], chain[2:]):
        rules = json.loads(paths.run(node, "ip", "-j", "rule"))
        routes = json.loads(paths.run(node, "ip", "-j", "route", "show", "table", "all"))
        if any(
            str(r.get("table")) == paths.table or r.get("priority") == int(paths.table)
            for r in rules + routes
        ):
            raise RuntimeError(f"Test policy or table already in use on {node}")
        rule = ("priority", paths.table, "to", paths.subnet, "lookup", paths.table)
        paths.run(node, "ip", "rule", "add", *rule)
        stack.callback(paths.run, node, "ip", "rule", "del", *rule)
        paths.route(node, g.source_ip, prev)
        stack.callback(paths.run, node, "ip", "route", "flush", "table", paths.table)
        paths.route(node, g.target_ip, following)
        paths.set_sysctl(node, "net.ipv4.icmp_ratelimit", "0")
    paths.route(chain[0], g.target_ip, chain[1])


def forwarding(paths):
    g = paths.group
    return {
        n[1]: json.loads(paths.run(n, "ip", "-j", "route", "show", "table", paths.table))
        for n in (AUTHOR_PROBE_ORIGINS[g.name], g.source, g.ingress, *g.branches, *DOWNSTREAM, g.sink)
    }


def apply_event(paths, event, restore):
    if event == "downstream_blackhole":
        node, following = DOWNSTREAM
        target = paths.group.target_ip
        paths.run(node, "ip", "route", "replace", "blackhole", target + "/32", "table", paths.table)
        restore.callback(paths.route, node, target, following)
    else:
        restore.callback(paths.weights, [1, 1])
        paths.weights([1, 0] if event == "withdrawal" else [9, 1])


def branch_trace(send, ports):
    results = []
    for offset in range(0, len(ports), 128):
        results.extend(send([[p, 3] for p in ports[offset : offset + 128]]))
    return results


def collect(args, paths, stack):
    from authorMeasurement import run_trial

    g = paths.group
    origin = AUTHOR_PROBE_ORIGINS[g.name]
    paths.install(probe_origin=origin)
    extend_second_branch(paths, stack)
    pings = []
    for node, source, target in ((origin, g.source_ip, g.target_ip), (g.sink, g.target_ip, g.source_ip)):
        reply = paths.run(node, "env", "LC_ALL=C", "ping", "-I", source, "-n", "-c", "3", target)
        if not re.search(r"3 packets transmitted, 3 (?:packets )?received", reply):
            raise RuntimeError(reply)
        pings.append(dict(source=source, target=target, output=reply))
    save(args.directory, "endpoint-pings", pings)
    children = [paths.link(g.ingress, branch)[0] for branch in g.branches]
    setup = dict(
        origin=origin,
        ingress=g.ingress,
        branches=g.branches,
        downstream=DOWNSTREAM,
        sink=g.sink,
        source_ip=g.source_ip,
        target_ip=g.target_ip,
        children=children,
        target_port=33434,
        business_port=33435,
        repetitions=args.repetitions,
        events=EVENTS,
    )
    save(args.directory, "setup", setup)
    command = paths.command(origin)
    native = stack.enter_context(openProbeSession(command, g.source_ip, g.target_ip, scheduled=True))
    business = stack.enter_context(
        openProbeSession(command, g.source_ip, g.target_ip, target_port=33435, scheduled=True)
    )
    echo = stack.enter_context(
        subprocess.Popen(
            [*paths.command(g.sink), "python3", "-u", "-c", ECHO_SERVER, g.target_ip],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
    )
    stack.callback(echo.stdin.close)
    if echo.stdout.readline().strip() != "ready":
        raise RuntimeError("Echo listener did not start")
    baseline_fib = forwarding(paths)
    for rep in range(args.repetitions):
        seed = 812100 + rep
        calibration_ports = random.Random(912100 + rep).sample(range(12000, 23000), 640)
        business_ports = random.Random(913100 + rep).sample(range(24000, 30000), 32)

        def snapshot(label):
            fib = forwarding(paths)
            checked_at = now()
            independent = branch_trace(native, calibration_ports)
            service_branches = branch_trace(business, business_ports)
            echoes = json.loads(
                paths.run(
                    origin, "python3", "-c", ECHO_DF, g.source_ip, g.target_ip, json.dumps(business_ports)
                )
            )
            started = now()
            trial = run_trial(
                g.source_ip, g.target_ip, native, seed, args.database, "baywatch_em", args.directory
            )
            ended = now()
            if forwarding(paths) != fib:
                raise RuntimeError(f"Unexpected FIB drift during {label}")
            record = dict(
                rep=rep,
                seed=seed,
                label=label,
                checked_at=checked_at,
                started=started,
                ended=ended,
                fib=fib,
                calibration=independent,
                business_branches=service_branches,
                echoes=echoes,
                bootstrap=trial,
            )
            save(args.directory, f"{rep:02d}-{label}", record)
            print(rep, label, ended, trial["probes"], flush=True)
            return record

        def check_baseline(snap):
            observed = {r["ip"] for r in snap["business_branches"] if r["status"] == "ttl-exceeded"}
            if (
                snap["fib"] != baseline_fib
                or observed != set(children)
                or any(r[2] != "ok" for r in snap["echoes"])
            ):
                raise RuntimeError("Healthy route or business gate failed")

        baseline = snapshot("baseline")
        check_baseline(baseline)
        events = list(EVENTS)
        random.Random(seed).shuffle(events)
        for event in events:
            change = dict(event=event, rep=rep, before=baseline["label"], apply_start=now())
            with ExitStack() as restore:
                apply_event(paths, event, restore)
                change["active_from"] = now()
                save(args.directory, f"{rep:02d}-{event}-event", change)
                during = snapshot(event)
                if during["fib"] == baseline_fib:
                    raise RuntimeError(f"Missing FIB change for {event}")
                change["restore_start"] = now()
            change["restored_at"] = now()
            save(args.directory, f"{rep:02d}-{event}-event", change)
            baseline = snapshot(event + "-restored")
            check_baseline(baseline)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("--kubeconfig", type=Path, required=True)
    p.add_argument("--database", required=True)
    p.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    p.add_argument("--repetitions", type=int, default=3)
    args = p.parse_args()
    if args.repetitions < 1:
        p.error("At least one repetition is required")
    args.directory.mkdir(parents=True, exist_ok=False)
    scratch = args.directory / "scratch"
    scratch.mkdir()
    os.environ["BAYWATCH_OUTPUT_DIR"] = str(scratch.resolve())
    if not verifyReachability(args.config, args.kubeconfig, args.directory / "reachability.json"):
        raise RuntimeError("Base network failed reachability")
    ns = yaml.safe_load(args.config.read_text())["compiler"]["namespace"]
    with ExitStack() as stack:
        paths = WcmpPaths(GROUPS[0], args.kubeconfig, ns, stack)

        def verify_restored_network():
            if not verifyReachability(args.config, args.kubeconfig, args.directory / "restored.json"):
                raise RuntimeError("Post-experiment reachability failed")

        stack.callback(verify_restored_network)
        stack.callback(writeCleanupAudit, paths, args.directory / "cleanup.json", DOWNSTREAM)
        collect(args, paths, stack)


if __name__ == "__main__":
    main()
