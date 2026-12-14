#!/usr/bin/env python3
"""Stage, activate or remove isolated T03 global-A test routes on the cluster's own workers."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path
import shlex
import subprocess
import yaml

from planGlobalA import readJson, weightVector, TABLE

WORKER = Path(__file__).with_name("globalAWorker.py")


def routeLine(address, choices, weights):
    active = [(gw, dev, w) for (gw, dev), w in zip(choices, weights) if w]
    base = f"route replace {address}/32 table {TABLE}"
    if len(active) == 1:
        gw, dev, _ = active[0]
        return f"{base} via {gw} dev {dev} onlink"
    return base + "".join(f" nexthop via {gw} dev {dev} weight {w} onlink" for gw, dev, w in active)


def buildBatches(directory):
    plan = readJson(directory / "plan.json.gz")
    placement = {
        f"{asn}/{node}": (host, pod)
        for line in (directory / "pods.txt").read_text().splitlines()
        for asn, node, host, pod, ready in [line.split()]
        if ready == "True"
    }
    hosts = defaultdict(dict)
    for node, spec in plan["routes"].items():
        host, pod = placement[node]
        base = [routeLine(a, [hop], [1]) for a, hop in spec["backward"]]
        levels = [[] for _ in range(11)]
        for addr, opts, main in spec["forward"]:
            if len(opts) == 1:
                base.append(routeLine(addr, opts, [1]))
            else:
                for i, level in enumerate(spec["levels"]):
                    levels[i].append(routeLine(addr, opts, weightVector(len(opts), level, main)))
        hosts[host][pod] = dict(base=base, levels=levels, aliases=spec["aliases"], multi=bool(levels[0]))
    return hosts


def deploy(directory, cluster, stage, level=0):
    filename = directory / "workers.json"
    remote = "/var/tmp/t03-" + directory.name
    if not directory.name.replace("-", "").isalnum():
        raise ValueError("Use an alphanumeric experiment directory name")
    if stage == "level" and level not in {r["level"] for r in readJson(directory / "plan.json.gz")["gc"]}:
        raise ValueError(f"GC level {level} is absent from the experiment plan")
    if stage in ("stage", "restage"):
        batches = buildBatches(directory)
        hosts = {
            n["name"]: dict(ip=n["ip"], user=n["ssh"]["user"], key=n["ssh"]["key"])
            for n in yaml.safe_load(cluster.read_text())["nodes"]
            if n["name"] in batches
        }
        if hosts.keys() != batches.keys():
            raise ValueError("Missing K3s worker")
        filename.write_text(json.dumps(hosts, indent=2))
    else:
        hosts = json.loads(filename.read_text())

    def execute(name):
        h = hosts[name]
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-i",
            h["key"],
            h["user"] + "@" + h["ip"],
        ]
        if stage in ("stage", "restage"):
            prepare = (
                f"mkdir {remote}"
                if stage == "stage"
                else f"test -d {remote} && test -z \"$(find {remote} -name '*.json' -print -quit)\""
            )
            subprocess.run(
                cmd + [f"umask 077 && {prepare} && cat > {remote}/globalAWorker.py"],
                input=WORKER.read_bytes(),
                check=True,
            )
            payload = gzip.compress(
                json.dumps(batches[name], separators=(",", ":")).encode(), compresslevel=3
            )
            subprocess.run(cmd + [f"cat > {remote}/batch.gz"], input=payload, check=True)
            return len(batches[name])
        script = remote + "/globalAWorker.py"
        if stage == "audit":
            script = remote + "/audit.py"
            subprocess.run(cmd + [f"umask 077 && cat > {script}"], input=WORKER.read_bytes(), check=True)
        args = ["sudo", "-n", "python3", script, stage, str(level)]
        return int(subprocess.check_output(cmd + [shlex.join(args)], text=True))

    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        done = list(pool.map(execute, sorted(hosts)))
    print(stage, level, sum(done), flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("cluster", type=Path)
    p.add_argument("stage", choices=("stage", "restage", "init", "level", "clean", "audit"))
    p.add_argument("level", nargs="?", type=int, choices=range(11), default=0)
    a = p.parse_args(argv)
    deploy(a.directory, a.cluster, a.stage, a.level)


if __name__ == "__main__":
    main()
