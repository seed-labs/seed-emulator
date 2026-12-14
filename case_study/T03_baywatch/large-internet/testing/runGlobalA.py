#!/usr/bin/env python3
"""Measure all global-A GC levels using a prepared plan, worker batches and independent ClickHouse instances."""
import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import os
import random
from pathlib import Path
import time

from deployGlobalA import deploy
from planGlobalA import readJson, saveJson

DATABASES = "database-hosts.txt"


def measurePair(pair, pod, level, database, directory, kubeconfig, reps):
    """Collect both native methods with paired flow IDs in the selected source Pod."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "code"))
    from authorMeasurement import run_trial
    from probeSession import openProbeSession

    command = [
        "kubectl",
        "--kubeconfig",
        str(kubeconfig),
        "-n",
        "seedemu-t03-baywatch-topozoo",
        "exec",
        "-i",
        pod,
        "--",
    ]
    with openProbeSession(command, pair["source_ip"], pair["target_ip"], scheduled=True) as send:
        for rep in reps:
            methods = ["baywatch_em", "diamond_miner"]
            if rep % 2:
                methods.reverse()
            for method in methods:
                path = directory / "trials" / f'{level:02d}-{pair["id"]:02d}-{rep:02d}-{method}.json.gz'
                if path.exists():
                    continue
                start = time.time()
                seed = 1211000 + 100 * pair["id"] + rep
                result = run_trial(
                    pair["source_ip"],
                    pair["target_ip"],
                    send,
                    seed,
                    database,
                    method,
                    directory,
                    topology_pair=pair,
                )
                saveJson(
                    path,
                    dict(
                        pair=pair["id"],
                        level=level,
                        rep=rep,
                        method=method,
                        seed=seed,
                        start=start,
                        end=time.time(),
                        **result,
                    ),
                )
    return pair["id"]


def runGlobal(args):
    d = args.directory.resolve()
    os.environ["BAYWATCH_OUTPUT_DIR"] = str(d / "scratch")
    (d / "scratch").mkdir(exist_ok=True)
    (d / "trials").mkdir(exist_ok=True)
    plan = readJson(d / "plan.json.gz")
    if [row["level"] for row in plan["gc"]] != list(range(11)):
        raise ValueError("The full A sweep requires a plan with all eleven weight profiles")
    pods = {
        f"{a}/{n}": p
        for l in (d / "pods.txt").read_text().splitlines()
        for a, n, h, p, r in [l.split()]
        if r == "True"
    }
    gates = json.loads((d / "pair-reachability.json").read_text())
    endpoints = {
        (p[a], p[b])
        for p in plan["pairs"]
        for a, b in (("source_ip", "target_ip"), ("target_ip", "source_ip"))
    }
    verified = {(r["source"], r["target"]) for r in gates if r["pass_gate"]}
    if len(gates) != len(endpoints) or verified != endpoints:
        raise ValueError("Endpoint reachability gate failed")
    databases = ["http://" + host for host in (d / DATABASES).read_text().splitlines()]
    import multiprocessing

    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "code"))
    import authorMeasurement  # Load the native libraries once before shared, read-mostly fork.

    pairs = list(plan["pairs"])
    random.Random(261211).shuffle(pairs)
    batches = [[rep] for rep in range(args.repetitions)] if args.pass_major else [range(args.repetitions)]
    with ProcessPoolExecutor(args.parallel, mp_context=multiprocessing.get_context("fork")) as pool:
        for reps, level in ((batch, g) for batch in batches for g in range(11)):
            start = time.time()
            todo = [
                p
                for p in pairs
                if not all(
                    (d / "trials" / f'{level:02d}-{p["id"]:02d}-{r:02d}-{m}.json.gz').exists()
                    for r in reps
                    for m in ("baywatch_em", "diamond_miner")
                )
            ]
            if not todo:
                continue
            deploy(d, args.cluster, "level", level)
            futures = {
                pool.submit(
                    measurePair,
                    p,
                    pods[p["source"]],
                    level,
                    databases[p["id"] % len(databases)],
                    d,
                    args.kubeconfig,
                    reps,
                ): p["id"]
                for p in todo
            }
            errors = {}
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as err:
                    errors[futures[fut]] = repr(err)
                    print("FAILED", level, futures[fut], repr(err), flush=True)
                    import traceback

                    traceback.print_exc()
            if errors:
                raise RuntimeError(f"Level {level} incomplete: {errors}")
            print(
                "COMPLETED GC",
                level / 10,
                "seconds",
                round(time.time() - start, 1),
                "repetitions",
                list(reps),
                flush=True,
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("--kubeconfig", required=True, type=Path)
    p.add_argument("--cluster", required=True, type=Path)
    p.add_argument("--parallel", default=16, type=int)
    p.add_argument("--repetitions", default=5, type=int)
    p.add_argument("--pass-major", action="store_true", help="Sweep all GC levels once per repetition")
    runGlobal(p.parse_args())
