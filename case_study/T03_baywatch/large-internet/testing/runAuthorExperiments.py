#!/usr/bin/env python3
"""Run the published BayWatch bootstrap and Diamond-Miner on calibrated SEED paths."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
import csv
import gzip
import json
import multiprocessing
import os
from pathlib import Path

import yaml
from verifyReachability import LARGE, verifyReachability
from tc_baywatch import AUTHOR_PROBE_ORIGINS, GROUPS, WcmpPaths

# Load the full distribution before the earlier experiment adds its standalone mda.py.
import diamond_miner.queries
from runWcmpExperiments import EMPIRICAL, Measurement, experiment_c, save, skew
from probeSession import openProbeSession


def write_probabilities(directory):
    rows = []
    for path in sorted(directory.glob("calibration-*.json.gz")):
        with gzip.open(path, "rt") as stream:
            data = json.load(stream)
        if not data["passed"]:
            raise RuntimeError(f"Failed probability gate in {path}")
        for branch in data["branches"]:
            rows.append(
                dict(
                    profile=path.name[12:-8],
                    group=data["group"],
                    branch=branch["ip"],
                    weight=branch["weight"],
                    target=branch["target"],
                    observed=branch["observed"],
                    low=branch["ci95"][0],
                    high=branch["ci95"][1],
                    complete=data["complete"],
                    attempts=data["attempts"],
                    measured_gc=data["observed_gini"]["normalized"],
                )
            )
    with (directory / "path-probabilities.csv").open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def run_site(group, args, namespace, gate):
    try:
        with ExitStack() as cleanup:
            paths = WcmpPaths(group, args.kubeconfig, namespace, cleanup)
            origin = AUTHOR_PROBE_ORIGINS[group.name]
            paths.install(probe_origin=origin)
            checks = []
            for node, src, dst in [
                (origin, group.source_ip, group.target_ip),
                (group.sink, group.target_ip, group.source_ip),
            ]:
                route = json.loads(paths.run(node, "ip", "-j", "route", "get", dst, "from", src))
                ping = paths.run(
                    node, "env", "LC_ALL=C", "ping", "-n", "-I", src, "-c", "3", "-W", "2", dst
                )
                if not route or not ("3 received" in ping or "3 packets received" in ping):
                    raise RuntimeError(f"Bidirectional reachability failed at {node}: {ping}")
                checks.append(dict(node=node, source=src, target=dst, route=route, ping=ping))
            save(args.directory, "reachability-" + group.name, checks)
            gate.wait()
            trace = cleanup.enter_context(
                openProbeSession(
                    paths.command(origin), group.source_ip, group.target_ip, first_ttl=2, terminal=True
                )
            )
            site = Measurement(paths, None, trace, args.directory)
            tenths = [0] if args.pilot or args.events_only else range(11)
            for tenth in tenths:
                key = f"A-{tenth:02d}-{group.name}"
                site.calibrate(
                    skew(len(group.branches), tenth),
                    1000 + 20 * tenth + group.index,
                    key,
                    args.calibration_flows,
                )
            if group.name == "inter_as":
                for i, weights in enumerate(EMPIRICAL):
                    site.calibrate(weights, 300000 + i, f"B-eq{16+i}", max(1200, args.calibration_flows))
            print(f"Calibrated {group.name}", flush=True)
            if gate.wait() == 0:
                write_probabilities(args.directory)
            gate.wait()
            from authorMeasurement import run_trial

            send = cleanup.enter_context(
                openProbeSession(paths.command(origin), group.source_ip, group.target_ip, scheduled=True)
            )
            for tenth in ([] if args.events_only else tenths):
                weights = skew(len(group.branches), tenth)
                key = f"A-{tenth:02d}-{group.name}"
                profile = site.activate(weights, key)
                for rep in range(args.repetitions):
                    seed = 20000 + 1000 * tenth + 20 * rep + group.index
                    methods = ["baywatch_em", "diamond_miner"]
                    if rep % 2:
                        methods.reverse()
                    for method in methods:
                        result = run_trial(
                            group.source_ip,
                            group.target_ip,
                            send,
                            seed,
                            args.database,
                            method,
                            args.directory,
                        )
                        save(
                            args.directory,
                            f"{key}-{rep:02d}-{method}",
                            dict(
                                group=group.name,
                                seed=seed,
                                repetition=rep,
                                target_gc=tenth / 10,
                                measured_gc=profile["observed_gini"],
                                weights=weights,
                                method=method,
                                parent=site.parent,
                                children=site.children,
                                **result,
                            ),
                        )
                print(f"{key} finished", flush=True)
            gate.wait()
            if group.name == "inter_as":
                for rep in range(args.repetitions):
                    previous = None
                    for i, profile in enumerate((0, 0, 0, 0, 1, 1, 2, 2, 3, 3)):
                        weights = list(EMPIRICAL[profile])
                        key = f"B-{rep:02d}-{i:02d}"
                        if profile != previous:
                            site.activate(weights, key)
                        seed = 400000 + 100 * rep + i
                        result = run_trial(
                            group.source_ip,
                            group.target_ip,
                            send,
                            seed,
                            args.database,
                            "baywatch_em",
                            args.directory,
                        )
                        save(
                            args.directory,
                            key,
                            dict(
                                group=group.name,
                                seed=seed,
                                repetition=rep,
                                snapshot=i,
                                equation=16 + profile,
                                weights=weights,
                                parent=site.parent,
                                children=site.children,
                                method="baywatch_em",
                                **result,
                            ),
                        )
                        previous = profile
                    print(f"B repetition {rep+1} finished", flush=True)
            gate.wait()
            if group.name == "heanet" and not args.pilot:

                def measure_event(event):
                    result = run_trial(
                        group.source_ip,
                        group.target_ip,
                        send,
                        510001,
                        args.database,
                        "baywatch_em",
                        args.directory,
                    )
                    save(args.directory, "bootstrap-C-" + event, result)
                    return dict(edges=result["edges"], probes=result["probes"], seed=510001)

                # Keep the return path on the healthy branch throughout the three interventions.
                paths.route(group.sink, group.source_ip, group.branches[-1])
                experiment_c(
                    site, args.directory, origin=origin, first_ttl=2, measure_snapshot=measure_event
                )
    except BaseException:
        gate.abort()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    parser.add_argument("--database", required=True, help="URL of an isolated ClickHouse instance")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--calibration-flows", type=int, default=640)
    stages = parser.add_mutually_exclusive_group()
    stages.add_argument("--pilot", action="store_true", help="Run only Heanet at GC=0")
    stages.add_argument("--events-only", action="store_true", help="Recalibrate Heanet and repeat C")
    args = parser.parse_args()
    if args.repetitions < 1 or not 200 <= args.calibration_flows <= 12000:
        parser.error("Require positive repetitions and 200–12000 calibration flows")
    args.directory = args.directory.resolve()
    args.directory.mkdir(parents=True, exist_ok=False)
    os.environ["BAYWATCH_OUTPUT_DIR"] = str(args.directory / "scratch")
    namespace = yaml.safe_load(args.config.read_text())["compiler"]["namespace"]
    if not verifyReachability(args.config, args.kubeconfig, args.directory / "reachability.json"):
        raise RuntimeError("Baseline reachability failed")
    groups = GROUPS[:1] if args.pilot or args.events_only else GROUPS
    ctx = multiprocessing.get_context("spawn")
    try:
        with ctx.Manager() as manager, ProcessPoolExecutor(len(groups), mp_context=ctx) as pool:
            gate = manager.Barrier(len(groups))
            work = [pool.submit(run_site, group, args, namespace, gate) for group in groups]
            for future in work:
                future.result()
    finally:
        if not verifyReachability(args.config, args.kubeconfig, args.directory / "restored.json"):
            raise RuntimeError("Post-experiment reachability failed")


if __name__ == "__main__":
    main()
