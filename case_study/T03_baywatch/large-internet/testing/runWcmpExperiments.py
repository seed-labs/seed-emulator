#!/usr/bin/env python3
"""Measure controlled WCMP paths on the running T03 backbone, in A, B, C order."""
import argparse
from collections import Counter
from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import gzip
import json
from math import gcd, sqrt
from pathlib import Path
import random
import subprocess
import sys

import yaml

from verifyReachability import verifyReachability
from tc_baywatch import GROUPS, LARGE, WcmpPaths

sys.path.insert(0, str(LARGE.parent / "code"))
from authorEm import EM_PARAMETERS, loadEstimator

# The legacy two-hop test uses the vendored stopping rule in a fresh interpreter.
sys.path.insert(0, str(LARGE.parent / "upstream"))
try:
    from diamond_miner.mda import stopping_point
finally:
    sys.path.pop(0)
from estimateBudget import monitorSnapshot
from probeSession import openProbeSession

# Integer multiples of eqs. 16–19 in Appendix G, ordered by descending probability.
EMPIRICAL = (
    (14, 13, 12, 11, 10, 10, 9, 8, 7, 6),
    (24, 17, 12, 10, 9, 8, 7, 6, 4, 3),
    (32, 20, 13, 10, 8, 6, 4, 3, 2, 2),
    (90, 46, 24, 14, 10, 6, 4, 3, 2, 1),
)


def weight_ratio(weights):
    divisor = gcd(*weights)
    return tuple(w // divisor for w in weights)


def now():
    return datetime.now(timezone.utc).isoformat()


def save(directory, name, data):
    path = directory / (name + ".json.gz")
    temporary = path.with_suffix(".tmp")
    with gzip.open(temporary, "wt") as stream:
        json.dump(data, stream, allow_nan=False)
    temporary.replace(path)


def gini(weights):
    n = len(weights)
    standard = sum(abs(a - b) for a in weights for b in weights) / (2 * n * sum(weights))
    return dict(standard=standard, normalized=standard * n / (n - 1))


def skew(n, tenth):
    if tenth == 10:
        return [1] + [0] * (n - 1)
    # For (a,b,...,b), normalized G=(a-b)/(a+(n-1)b).
    return [10 + (n - 1) * tenth] + [10 - tenth] * (n - 1)


def sample(seed, count, calibration=False):
    domain = range(12000, 30000) if calibration else range(35000, 61000)
    return random.Random(seed).sample(domain, count)


def wilson(hits, n):
    p = hits / n
    z = 1.96
    center = (p + z * z / (2 * n)) / (1 + z * z / n)
    width = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [max(0, center - width), min(1, center + width)]


class Measurement:
    def __init__(self, paths, probe, trace, directory):
        self.paths = paths
        self.g = paths.group
        self.probe = probe
        self.trace = trace
        self.directory = directory
        self.parent = paths.link(self.g.source, self.g.ingress)[0]
        self.children = [paths.link(self.g.ingress, b)[0] for b in self.g.branches]
        self.em = loadEstimator()
        self.profiles = {}

    def fit_distribution(self, counts):
        children = sorted(counts)
        n = len(children)
        outcomes = [i for i, ip in enumerate(children) for _ in range(counts[ip])]
        _, matrices = self.em([1.0], [[[1 / n] * n]], [1, n], outcomes, **EM_PARAMETERS)
        return dict(zip(children, map(float, matrices[0][0])))

    def observed(self, record):
        a, b, end = record["hops"]
        return [a["ip"], b["ip"], end.get("sender") if end["status"] == "icmp-2-3-3" else None]

    def calibrate(self, weights, seed, key, count):
        route = self.paths.weights(weights)
        ports = sample(seed, count, True)
        rows = self.trace(ports[:8])
        if not any(
            parent == self.parent and child in self.children and end == self.g.target_ip
            for parent, child, end in map(self.observed, rows)
        ):
            save(
                self.directory,
                "calibration-" + key,
                dict(
                    passed=False,
                    seed=seed,
                    fib=route,
                    rows=rows,
                    reason="no complete expected path in first 8 flows",
                ),
            )
            raise RuntimeError(f"{key}: no three-TTL trace reached the expected target")
        for offset in range(8, count, 128):
            rows.extend(self.trace(ports[offset : offset + 128]))
        repeated = self.trace(ports[:24][::-1])
        paths = [self.observed(row) for row in rows]
        complete = [
            b for a, b, c in paths if a == self.parent and c == self.g.target_ip and b in self.children
        ]
        hits = Counter(complete)
        n = len(complete)
        fractions = [v / sum(weights) for v in weights]
        repeated_paths = [self.observed(row) for row in repeated][::-1]
        comparable = [(a, b) for a, b in zip(paths[:24], repeated_paths) if all(a) and all(b)]
        stable = len(comparable) >= 23 and all(a == b for a, b in comparable)
        unexpected = [
            p
            for p in paths
            if (p[0] and p[0] != self.parent)
            or (p[1] and p[1] not in self.children)
            or (p[2] and p[2] != self.g.target_ip)
        ]
        branches = [
            dict(
                ip=ip,
                weight=w,
                target=p,
                flows=hits[ip],
                observed=hits[ip] / n if n else None,
                per_attempt=hits[ip] / count,
                ci95=wilson(hits[ip], n) if n else None,
            )
            for ip, w, p in zip(self.children, weights, fractions)
        ]
        passed = (
            stable
            and not unexpected
            and n >= count * 0.97
            and all(
                (hits[ip] > 0 if p else hits[ip] == 0)
                and abs(hits[ip] / n - p) <= 4.5 * sqrt(p * (1 - p) / n) + 1 / n
                for ip, p in zip(self.children, fractions)
            )
        )
        result = dict(
            group=self.g.name,
            time=now(),
            seed=seed,
            source=self.g.source_ip,
            target=self.g.target_ip,
            rule_table=self.paths.table,
            fib=route,
            branches=branches,
            attempts=count,
            complete=n,
            stable=stable,
            comparable_repeats=len(comparable),
            unexpected=unexpected,
            passed=passed,
            rows=rows,
            repeat=repeated,
            weight_gini=gini(weights),
            observed_gini=gini([hits[ip] for ip in self.children]) if n else None,
        )
        save(self.directory, "calibration-" + key, result)
        if not passed:
            raise RuntimeError(f"{key} failed: complete={n}/{count}, stable={stable}, branches={branches}")
        self.profiles[weight_ratio(weights)] = dict(
            key=key,
            observed_gini=result["observed_gini"],
            witnesses={row["port"]: self.observed(row) for row in rows[:24] if all(self.observed(row))},
        )
        return result

    def activate(self, weights, name):
        """Reapply a calibrated FIB and repeat held-out calibration flows on each profile change."""
        profile = self.profiles[weight_ratio(weights)]
        route = self.paths.weights(weights)
        witnesses = profile["witnesses"]
        repeats = self.trace(list(witnesses))
        received = [(self.observed(r), witnesses[r["port"]]) for r in repeats if all(self.observed(r))]
        passed = len(received) >= len(witnesses) - 1 and all(a == b for a, b in received)
        save(
            self.directory,
            "recheck-" + name,
            dict(time=now(), calibration=profile["key"], fib=route, passed=passed, rows=repeats),
        )
        if not passed:
            raise RuntimeError(f"{name}: measured paths changed since probability calibration")
        return profile

    def adaptive(self, ports, history=None):
        audit = []

        def measure(batch):
            rows = self.probe(batch)
            audit.extend(rows)
            return [[hop["ip"] for hop in row["hops"]] for row in rows]

        result = monitorSnapshot(
            measure, ports, history, pilot=6, cap=len(ports), distribution_fit=self.fit_distribution
        )
        result["raw"] = audit
        return result

    def mda(self, ports):
        rows = []
        edges = set()
        # At this one branching hop D-Miner tests one more successor than observed.
        while len(rows) < len(ports):
            target = stopping_point(max(2, len(edges) + 1), 0.05)
            if len(rows) >= target:
                break
            batch = self.probe(ports[len(rows) : min(target, len(ports))])
            edges.update(tuple(h["ip"] for h in r["hops"]) for r in batch if all(h["ip"] for h in r["hops"]))
            rows.extend(batch)
        return dict(raw=rows, probes=2 * len(rows), edges=sorted(edges))

    def score(self, result, weights):
        # Report the two observed TTL layers, with and without zero-weight physical branches.
        nodes = {h["ip"] for r in result["raw"] for h in r["hops"] if h["ip"]}
        edges = {tuple(e) for e in result["edges"]}
        scores = {}
        for label, children in (
            ("active", set(ip for ip, w in zip(self.children, weights) if w)),
            ("physical", set(self.children)),
        ):
            truth = {(self.parent, ip) for ip in children}
            expected = {self.parent, *children}
            scores[label] = dict(
                nodes_found=len(nodes & expected),
                node_total=len(expected),
                edges_found=len(edges & truth),
                edge_total=len(truth),
            )
        return scores


def calibrate_profiles(sites, directory, count):
    rows = []

    def measure(site, weights, key, seed, flows):
        result = site.calibrate(weights, seed, key, flows)
        for branch in result["branches"]:
            rows.append(
                dict(
                    profile=key,
                    group=site.g.name,
                    source=site.g.source_ip,
                    destination=site.g.target_ip,
                    ingress=site.parent,
                    branch=branch["ip"],
                    weight=branch["weight"],
                    expected=branch["target"],
                    observed=branch["observed"],
                    ci95_low=branch["ci95"][0],
                    ci95_high=branch["ci95"][1],
                    complete_flows=result["complete"],
                    total_flows=result["attempts"],
                )
            )

    for site in sites:
        for tenth in range(11):
            key = f"A-{tenth:02d}-{site.g.name}"
            measure(site, skew(len(site.children), tenth), key, 1000 + 20 * tenth + site.g.index, count)
    for i, weights in enumerate(EMPIRICAL):
        measure(sites[-1], weights, f"B-eq{16+i}", 300000 + i, max(1200, count))
    with (directory / "path-probabilities.csv").open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print("All GC and LBR profiles passed path calibration", flush=True)


def experiment_a(sites, directory, repeats):
    for tenth in range(11):
        for site in sites:
            ident = f"A-{tenth:02d}-{site.g.name}"
            weights = skew(len(site.children), tenth)
            cal = site.activate(weights, ident)
            trials = []
            for rep in range(repeats):
                ports = sample(20000 + 1000 * tenth + 20 * rep + site.g.index, 256)
                methods = [("mda", site.mda), ("adaptive", site.adaptive)]
                if rep % 2:
                    methods.reverse()
                result = {}
                for name, method in methods:
                    value = method(ports)
                    value["recall"] = site.score(value, weights)
                    result[name] = value
                trials.append(result)
            save(
                directory,
                ident,
                dict(group=site.g.name, target_gc=tenth / 10, gini=cal["observed_gini"], trials=trials),
            )
            print(f"{ident} saved", flush=True)


def experiment_b(site, directory, repeats):
    # Three cold snapshots initialize history. The measured vectors drive a designed time series.
    profiles = (0, 0, 0, 0, 1, 1, 2, 2, 3, 3)
    for rep in range(repeats):
        previous = None
        last_profile = None
        for index, profile in enumerate(profiles):
            weights = list(EMPIRICAL[profile])
            key = f"B-{rep:02d}-{index:02d}"
            if profile != last_profile:
                site.activate(weights, key)
            ports = sample(400000 + rep * 100 + index, 256)
            methods = ["bootstrap", "history"] if (rep + index) % 2 == 0 else ["history", "bootstrap"]
            results = {}
            for method in methods:
                history = previous if method == "history" and index >= 3 else None
                value = site.adaptive(ports, history)
                value["recall"] = site.score(value, weights)
                results[method] = value
            previous = results["history"]
            save(
                directory,
                key,
                dict(
                    time=now(),
                    trial=rep,
                    index=index,
                    profile=profile,
                    equation=16 + profile,
                    warmup=index < 3,
                    weights=weights,
                    gini=gini(weights),
                    methods=results,
                ),
            )
            last_profile = profile
        print(f"B repetition {rep+1} saved", flush=True)


ECHO_SERVER = """
import select, socket, sys
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind((sys.argv[1], 33435))
print('ready',flush=True)
while True:
    readable, _, _ = select.select([sock,sys.stdin], [], [])
    if sys.stdin in readable: break
    payload, addr = sock.recvfrom(65535)
    sock.sendto(payload,addr)
"""
ECHO_CLIENT = """
import json,socket,sys
src,dst=sys.argv[1:3]
rows=[]
for port in json.loads(sys.argv[3]):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.bind((src,port))
        sock.settimeout(.3)
        sock.connect((dst,33435))
        payload=str(port).encode()
        sock.send(payload)
        try: ok = sock.recv(128)==payload
        except OSError: ok = False
        rows.append([port,ok])
print(json.dumps(rows))
"""


def experiment_c(site, directory, *, independent_return=False, origin=None, first_ttl=1, measure_snapshot=None):
    g = site.g
    peer = g.branches[0]
    key = "C-independent-return" if independent_return else "C-healthy"
    site.activate([1, 1], key)
    witness_ports = sample(510000, 64)
    traffic_ports = sample(520000, 32)
    command = [
        *site.paths.kubectl,
        "exec",
        "-i",
        site.paths.pod(g.sink),
        "--",
        "python3",
        "-u",
        "-c",
        ECHO_SERVER,
        g.target_ip,
    ]
    results = []
    events = (
        ("branch_blackhole",)
        if independent_return
        else ("no_change", "route_withdrawal", "branch_blackhole", "silent_ttl")
    )
    return_fib = json.loads(
        site.paths.run(g.sink, "ip", "-j", "route", "get", g.source_ip, "from", g.target_ip)
    )
    with openProbeSession(
        site.paths.command(origin), g.source_ip, g.target_ip, target_port=33435, first_ttl=first_ttl
    ) as probe_business:
        business_witnesses = {r["port"]: r["hops"][1]["ip"] for r in probe_business(traffic_ports)}
    if not all(ip in site.children for ip in business_witnesses.values()):
        raise RuntimeError("Could not identify every UDP echo flow's healthy forward branch")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as server:
        try:
            if server.stdout.readline().strip() != "ready":
                raise RuntimeError("UDP echo endpoint did not start")

            def snapshot(event, started):
                paths = [site.observed(r) for r in site.trace(witness_ports)]
                sent = json.loads(
                    site.paths.run(
                        origin or g.source,
                        "python3",
                        "-c",
                        ECHO_CLIENT,
                        g.source_ip,
                        g.target_ip,
                        json.dumps(traffic_ports),
                    )
                )
                row = dict(
                    event=event,
                    started=started,
                    finished=now(),
                    paths=paths,
                    flow_ports=witness_ports,
                    business_forward_branches=business_witnesses,
                    return_fib=return_fib,
                    echo=sent,
                    echo_success=sum(ok for _, ok in sent) / len(sent),
                )
                if results:
                    baseline = results[0]["paths"]
                    changed = sum(old[1] != new[1] for old, new in zip(baseline, paths) if old[1] and new[1])
                    missing = sum(not p[1] for p in paths)
                    row.update(
                        branch_changed=changed,
                        branch_missing=missing,
                        rehash_alarm=changed / len(paths) >= 0.10,
                        reply_alarm=missing / len(paths) >= 0.10,
                        service_alarm=row["echo_success"] < 0.90,
                    )
                if measure_snapshot is not None:
                    row["bootstrap"] = measure_snapshot(event)
                results.append(row)
                save(directory, "C-return-control" if independent_return else "C-events", results)
                return row

            initial = snapshot("healthy", now())
            if initial["echo_success"] != 1 or not all(all(p) for p in initial["paths"]):
                raise RuntimeError("Initial C end-to-end/witness health check failed")
            for event in events:
                started = now()
                with ExitStack() as restore:
                    if event == "route_withdrawal":
                        site.paths.weights([0, 1])
                        restore.callback(site.paths.weights, [1, 1])
                    elif event == "branch_blackhole":
                        site.paths.blackhole(peer, restore)
                    elif event == "silent_ttl":
                        site.paths.silence_ttl(peer, restore)
                    snapshot(event, started)
                recovered = snapshot("restored_after_" + event, now())
                if recovered["paths"] != initial["paths"] or recovered["echo_success"] != 1:
                    raise RuntimeError(f"C failed to restore forwarding after {event}")
        finally:
            server.stdin.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--kubeconfig", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--calibration-flows", type=int, default=640)
    parser.add_argument(
        "--return-control-only", action="store_true", help="Repeat the blackhole with a healthy return branch"
    )
    args = parser.parse_args()
    if args.repetitions < 1 or not 200 <= args.calibration_flows <= 12000:
        parser.error("Require positive repetitions and 200–12000 calibration flows")
    namespace = yaml.safe_load(args.config.read_text())["compiler"]["namespace"]
    args.directory.mkdir(parents=True, exist_ok=False)
    if not verifyReachability(args.config, args.kubeconfig, args.directory / "reachability.json"):
        raise RuntimeError("Bidirectional baseline reachability failed")
    with ExitStack() as cleanup:
        sites = []
        for g in GROUPS[:1] if args.return_control_only else GROUPS:
            paths = WcmpPaths(g, args.kubeconfig, namespace, cleanup)
            paths.install()
            for src, dst, from_ip, to_ip in [
                (g.source, g.sink, g.source_ip, g.target_ip),
                (g.sink, g.source, g.target_ip, g.source_ip),
            ]:
                ping = paths.run(
                    src, "env", "LC_ALL=C", "ping", "-n", "-I", from_ip, "-c", "3", "-W", "2", to_ip
                )
                if not ("3 received" in ping or "3 packets received" in ping):
                    raise RuntimeError(f"Incomplete reachability on {src} to {dst}: {ping}")
            probe = cleanup.enter_context(openProbeSession(paths.command(), g.source_ip, g.target_ip))
            trace = cleanup.enter_context(
                openProbeSession(paths.command(), g.source_ip, g.target_ip, terminal=True)
            )
            site = Measurement(paths, probe, trace, args.directory)
            site.calibrate([1] * len(g.branches), g.index, "baseline-" + g.name, args.calibration_flows)
            sites.append(site)
        if not args.return_control_only:
            calibrate_profiles(sites, args.directory, args.calibration_flows)
            experiment_a(sites, args.directory, args.repetitions)
            experiment_b(sites[-1], args.directory, args.repetitions)
            experiment_c(sites[0], args.directory)
        site = sites[0]
        g = site.g
        site.paths.route(g.sink, g.source_ip, g.branches[-1])
        with ExitStack() as restore:
            restore.callback(site.paths.route, g.sink, g.source_ip, g.branches[0])
            experiment_c(site, args.directory, independent_return=True)
    if not verifyReachability(args.config, args.kubeconfig, args.directory / "restored.json"):
        raise RuntimeError("Post-experiment baseline reachability failed")
    print("Measurement complete. Baseline reachability restored.", flush=True)


if __name__ == "__main__":
    main()
