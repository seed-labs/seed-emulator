#!/usr/bin/env python3
"""Apply a T03 global A route batch on a K3s worker; journal and restore only the test state."""
import argparse
import ctypes
import gzip
import json
import os
from pathlib import Path
import subprocess

TABLE = "20319"
SUBNET = "198.19.0.0/16"
NS = "seedemu-t03-baywatch-topozoo"
ROOT = Path(__file__).resolve().parent


def run(*args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, **kwargs)


def output(*args):
    return subprocess.check_output(args, text=True)


def currentSandboxes():
    rows = json.loads(output("k3s", "crictl", "pods", "--namespace", NS, "-o", "json"))["items"]
    tasks = {
        cols[0]: int(cols[1])
        for line in output("k3s", "ctr", "-n", "k8s.io", "tasks", "ls").splitlines()[1:]
        if len(cols := line.split()) >= 3 and cols[2] == "RUNNING"
    }
    return {
        p["metadata"]["name"]: (p["id"], tasks[p["id"]])
        for p in rows
        if p["id"] in tasks and p["state"] == "SANDBOX_READY" and p["metadata"]["namespace"] == NS
    }


def enter(fd):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.setns(fd, 0) < 0:
        raise OSError(ctypes.get_errno(), "setns failed")


def batch(lines):
    if lines:
        p = run("ip", "-4", "-batch", "-", input="\n".join(lines) + "\n")
        if p.returncode:
            raise RuntimeError(p.stderr[:1500])


def sysfile(key):
    return Path("/proc/sys/net/ipv4") / key


def initNode(spec, sandbox, statepath):
    rules = json.loads(output("ip", "-j", "-4", "rule"))
    if any(
        str(r.get("table")) == TABLE or r.get("priority") == int(TABLE) or r.get("dst") == SUBNET
        for r in rules
    ):
        raise RuntimeError("Existing experiment rule")
    previous = run("ip", "-4", "route", "show", "table", TABLE)
    if previous.stdout.strip() or (
        previous.returncode and "FIB table does not exist" not in previous.stderr
    ):
        raise RuntimeError("Existing/unreadable experiment table")
    addresses = {a["local"] for l in json.loads(output("ip", "-j", "-4", "addr")) for a in l["addr_info"]}
    if addresses.intersection(spec["aliases"]):
        raise RuntimeError("Existing experiment address")
    keys = {"icmp_ratelimit": "0", "icmp_msgs_per_sec": "100000", "icmp_msgs_burst": "10000"}
    if spec["multi"]:
        keys["fib_multipath_hash_policy"] = "1"
    for f in Path("/proc/sys/net/ipv4/conf").glob("ix*/send_redirects"):
        keys[str(f.relative_to("/proc/sys/net/ipv4"))] = "0"
    keys["conf/all/send_redirects"] = "0"
    old = {k: sysfile(k).read_text().strip() for k in keys if sysfile(k).exists()}
    state = dict(
        sandbox=sandbox, ino=os.stat("/proc/self/ns/net").st_ino, sysctls=old, aliases=spec["aliases"]
    )
    with statepath.open("x") as fp:
        json.dump(state, fp)
    for k, v in old.items():
        if v != keys[k]:
            sysfile(k).write_text(keys[k])
    batch(
        [f"addr add {a}/32 dev lo" for a in spec["aliases"]]
        + spec["base"]
        + spec["levels"][0]
        + [f"rule add priority {TABLE} to {SUBNET} lookup {TABLE}"]
    )


def ownedRule(rule):
    dst = rule.get("dst", "")
    if "/" not in dst and "dstlen" in rule:
        dst = f"{dst}/{rule['dstlen']}"
    return (
        str(rule.get("table")) == TABLE
        and rule.get("priority") == int(TABLE)
        and dst == SUBNET
        and rule.get("src") == "all"
    )


def verifyCleared(aliases):
    rules = json.loads(output("ip", "-j", "-4", "rule"))
    if any(ownedRule(r) for r in rules):
        raise RuntimeError("Experiment policy rule still active")
    table = run("ip", "-4", "route", "show", "table", TABLE)
    if table.stdout.strip() or (table.returncode and "FIB table does not exist" not in table.stderr):
        raise RuntimeError("Experiment route table active or unreadable")
    owned = {
        a["local"]
        for link in json.loads(output("ip", "-j", "-4", "addr", "show", "dev", "lo"))
        for a in link["addr_info"]
    }
    if owned.intersection(aliases):
        raise RuntimeError("Experiment loopback alias still active")


def cleanNode(state, statepath):
    rules = json.loads(output("ip", "-j", "-4", "rule"))
    if any(ownedRule(r) for r in rules):
        batch([f"rule del priority {TABLE} to {SUBNET} lookup {TABLE}"])
    existing = run("ip", "-4", "route", "show", "table", TABLE)
    if existing.stdout.strip():
        output("ip", "-4", "route", "flush", "table", TABLE)
    owned = {
        a["local"]
        for l in json.loads(output("ip", "-j", "-4", "addr", "show", "dev", "lo"))
        for a in l["addr_info"]
    }
    batch([f"addr del {a}/32 dev lo" for a in state["aliases"] if a in owned])
    for k, v in state["sysctls"].items():
        if sysfile(k).read_text().strip() != v:
            sysfile(k).write_text(v)
    verifyCleared(state["aliases"])
    statepath.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["init", "level", "clean", "audit"])
    parser.add_argument("level", type=int, nargs="?", default=0)
    args = parser.parse_args()
    with gzip.open(ROOT / "batch.gz", "rt") as fp:
        plan = json.load(fp)
    initial = os.open("/proc/self/ns/net", os.O_RDONLY)
    pods = currentSandboxes()
    done = 0
    for pod, spec in plan.items():
        statepath = ROOT / (pod + ".json")
        if args.stage == "clean" and not statepath.exists():
            continue
        identity, pid = pods[pod]
        fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
        try:
            enter(fd)
            if args.stage == "audit":
                if statepath.exists():
                    raise RuntimeError("Active experiment journal")
                verifyCleared(spec["aliases"])
            elif args.stage == "init":
                initNode(spec, identity, statepath)
            else:
                state = json.loads(statepath.read_text())
                if state["sandbox"] != identity or os.fstat(fd).st_ino != state["ino"]:
                    raise RuntimeError(f"Sandbox replaced: {pod}")
                if args.stage == "clean":
                    cleanNode(state, statepath)
                else:
                    batch(spec["levels"][args.level])
            done += 1
        except Exception as err:
            raise RuntimeError(f"{pod}: {err}") from err
        finally:
            enter(initial)
            os.close(fd)
    os.close(initial)
    print(done)


if __name__ == "__main__":
    main()
