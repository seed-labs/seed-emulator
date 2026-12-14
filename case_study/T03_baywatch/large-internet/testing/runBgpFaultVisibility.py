#!/usr/bin/env python3
"""Measure two fixed T03 Heanet vantage points against a private, single-prefix eBGP experiment."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import re
import subprocess
import time

import verifyReachability  # Sets the example's shared module search paths.
from tc_baywatch import GROUPS, WcmpPaths
from runFaultVisibility import ECHO_DF
from runWcmpExperiments import ECHO_SERVER, save
from probeSession import openProbeSession

NS = "seedemu-t03-baywatch-topozoo"
NET, DST = "198.19.251.0/29", "198.19.251.2"
SOURCES = {"S": "198.19.251.1", "V": "198.19.251.3"}
TABLE, PART, PORT = "20487", "20486", 21987
NODES = {
    "S": "r1",
    "F": "e1c2",
    "M": "e1c1",
    "A": "e22c1",
    "C": "e825c1",
    "P": "e205c1",
    "O": "e205c2",
    "V": "e825c2",
}
ASNS = {"M": 64512, "A": 64513, "C": 64514, "P": 64515, "O": 64516}
PEERS = {"M": "AC", "A": "MCP", "C": "AM", "P": "AO", "O": "P"}
REVERSE = {
    "S": {"F": "S", "M": "F", "A": "M", "C": "M", "P": "A", "O": "P", "V": "C"},
    "V": {"S": "F", "F": "M", "M": "C", "A": "C", "C": "V", "P": "A", "O": "P"},
}


def now():
    return datetime.now(timezone.utc).isoformat()


class Lab:
    def __init__(self, paths, directory, stack, covering_route=False):
        self.paths, self.out, self.stack = paths, directory, stack
        self.tmp = "/tmp/t03-" + directory.name
        self.capture = {}
        self.paused = False
        self.covering_route = covering_route

    def site(self, key):
        return ("873", NODES[key])

    def run(self, key, *cmd):
        return self.paths.run(self.site(key), *cmd)

    def command(self, key):
        return self.paths.command(self.site(key))

    def via(self, node, peer):
        return self.paths.link(self.site(node), self.site(peer))

    def ctl(self, node, *args):
        return self.run(node, "birdc", "-s", self.tmp + "/bird.ctl", *args)

    def write(self, key, filename, content):
        subprocess.run(
            [*self.command(key), "sh", "-c", 'cat > "$1"', "write", self.tmp + "/" + filename],
            input=content,
            text=True,
            check=True,
        )

    def route(self, node, prefix, peer):
        gw, dev = self.via(node, peer)
        self.run(node, "ip", "route", "add", prefix, "via", gw, "dev", dev, "onlink", "table", TABLE)

    def config(self, node, leak=False, prefer_customer=False):
        asn = ASNS[node]
        lines = [
            f"router id 10.254.0.{asn-64510};",
            f'log "{self.tmp}/bird.log" all;',
            "debug protocols { states, routes };",
            "protocol device devs {scan time 2;}",
            f"protocol kernel lab_kernel {{ kernel table {TABLE}; scan time 1; ipv4 {{ import none; export where net = {DST}/32 && source = RTS_BGP; }}; }}",
        ]
        if node == "O":
            lines.append(f"protocol static originate {{ ipv4; route {DST}/32 blackhole; }}")
        for peer in PEERS[node]:
            local = self.via(peer, node)[0]
            remote = self.via(node, peer)[0]
            # Only this test /32 is ever eligible. In the declared policy C is a customer of A and M.
            exports = (node, peer) in {("O", "P"), ("P", "A"), ("A", "C"), ("A", "M")} or (
                (node, peer) == ("C", "M") and leak
            )
            local_pref = (
                200
                if node == "M" and peer == "C" and prefer_customer
                else (80 if node == "M" and peer == "C" else 100)
            )
            exp = f"where net = {DST}/32" if exports else "none"
            lines.append(
                f"""protocol bgp peer_{peer} {{
                local {local} port {PORT} as {asn}; neighbor {remote} port {PORT} as {ASNS[peer]};
                strict bind on; connect retry time 2; hold time 1800; keepalive time 10;
                graceful restart off;
                ipv4 {{ next hop self; import table on;
                    import filter {{ if net != {DST}/32 then reject; bgp_local_pref = {local_pref}; accept; }};
                    export {exp}; }};
            }}"""
            )
        return "\n".join(lines) + "\n"

    def configure(self, node, **settings):
        self.write(node, "bird.conf", self.config(node, **settings))
        response = self.ctl(node, "configure")
        if not re.search("Reconfigured|Reconfiguration in progress", response):
            raise RuntimeError(response)

    def cleanup_tables(self, node):
        self.run(node, "ip", "route", "flush", "table", TABLE)

    def install(self):
        for node in NODES:
            rules = json.loads(self.run(node, "ip", "-j", "rule"))
            routes = json.loads(self.run(node, "ip", "-j", "route", "show", "table", "all"))
            if any(
                str(r.get("table")) in (TABLE, PART) or str(r.get("priority")) in (TABLE, PART)
                for r in rules + routes
            ):
                raise RuntimeError(f"Test table already in use at {node}")
            self.run(node, "ip", "route", "add", "unreachable", NET, "table", TABLE)
            self.stack.callback(self.cleanup_tables, node)
            self.run(node, "ip", "rule", "add", "pref", TABLE, "to", NET, "lookup", TABLE)
            self.stack.callback(
                self.run, node, "ip", "rule", "del", "pref", TABLE, "to", NET, "lookup", TABLE
            )
        for origin, ip in {**SOURCES, "O": DST}.items():
            self.run(origin, "ip", "addr", "add", ip + "/32", "dev", "lo")
            self.stack.callback(self.run, origin, "ip", "addr", "del", ip + "/32", "dev", "lo")
        for source, peers in REVERSE.items():
            for node, peer in peers.items():
                self.route(node, SOURCES[source] + "/32", peer)
        for node, peer in (("S", "F"), ("F", "M"), ("V", "C")):
            self.route(node, DST + "/32", peer)
        if self.covering_route:
            # An independent, less-specific route survives withdrawal of the BGP /32.
            self.route("P", "198.19.251.0/30", "O")
        for node in NODES:
            self.paths.set_sysctl(self.site(node), "net.ipv4.icmp_ratelimit", "0")
        for node in ASNS:
            self.run(node, "mkdir", "-m", "700", self.tmp)
            self.stack.callback(self.run, node, "rmdir", self.tmp)
            self.stack.callback(
                self.run,
                node,
                "rm",
                "-f",
                *(
                    self.tmp + "/" + f
                    for f in ("bird.conf", "bird.log", "bird.ctl", "bird.pid", "wire.pcap", "cap.log")
                ),
            )
            self.write(node, "bird.conf", self.config(node))
            self.run(node, "bird", "-p", "-c", self.tmp + "/bird.conf")
            if node in ("M", "P"):
                pid = self.run(
                    node,
                    "sh",
                    "-c",
                    'tcpdump -p -n -i any -s 0 -U -w "$1/wire.pcap" "tcp port $2" </dev/null >"$1/cap.log" 2>&1 & echo $!',
                    "capture",
                    self.tmp,
                    str(PORT),
                ).strip()
                self.capture[node] = pid
                self.stack.callback(self.finish_capture, node)
            self.run(
                node,
                "bird",
                "-c",
                self.tmp + "/bird.conf",
                "-s",
                self.tmp + "/bird.ctl",
                "-P",
                self.tmp + "/bird.pid",
            )
            self.stack.callback(self.stop_bird, node)
        self.stack.callback(self.resume)

    def stop_bird(self, node):
        self.ctl(node, "down")
        # The daemon closes the log on exit. Preserve its route-event log before removing staging files.
        time.sleep(0.15)
        (self.out / f"bird-{node}.log").write_text(self.run(node, "cat", self.tmp + "/bird.log"))

    def finish_capture(self, node):
        pid = self.capture[node]
        self.run(
            node,
            "sh",
            "-c",
            'kill -INT "$1"; for i in $(seq 1 30); do test ! -e "/proc/$1/fd/1" && break; sleep .1; done',
            "finish",
            pid,
        )
        with (self.out / f"wire-{node}.pcap").open("wb") as fp:
            subprocess.run([*self.command(node), "cat", self.tmp + "/wire.pcap"], stdout=fp, check=True)

    def pause_transit(self):
        pid = self.run("A", "cat", self.tmp + "/bird.pid").strip()
        args = self.run("A", "cat", f"/proc/{pid}/cmdline")
        if self.tmp + "/bird.ctl" not in args.split("\x00"):
            raise RuntimeError("Unexpected fixture daemon identity")
        self.run("A", "kill", "-STOP", pid)
        self.paused = pid

    def resume(self):
        if self.paused:
            self.run("A", "kill", "-CONT", self.paused)
            self.paused = False

    def partial(self, restore):
        self.run("P", "ip", "route", "add", "blackhole", DST + "/32", "table", PART)
        restore.callback(self.run, "P", "ip", "route", "del", "blackhole", DST + "/32", "table", PART)
        rule = ("pref", PART, "from", SOURCES["S"] + "/32", "to", DST + "/32", "lookup", PART)
        self.run("P", "ip", "rule", "add", *rule)
        restore.callback(self.run, "P", "ip", "rule", "del", *rule)

    def evidence(self):
        state = {}
        for n in ASNS:
            load = float(self.run(n, "cat", "/proc/loadavg").split()[0])
            if load >= 50:
                raise RuntimeError(f"Worker load at {n}: {load}")
            fib = json.loads(self.run(n, "ip", "-j", "route", "show", "table", TABLE, "exact", DST + "/32"))
            record = dict(fib=fib, load=load, utc=now())
            if n == "A" and self.paused:
                record["process_state"] = self.run(
                    n, "sh", "-c", 'sed -n "/^State:/p" "/proc/$1/status"', "state", self.paused
                )
            else:
                record["protocols"] = self.ctl(n, "show", "protocols")
                record["rib"] = self.ctl(n, "show", "route", "all")
            state[n] = record
        state["M"]["customer_received"] = self.ctl(
            "M", "show", "route", "import", "table", "peer_C.ipv4", "all"
        )
        state["P"]["rules"] = json.loads(self.run("P", "ip", "-j", "rule"))
        state["P"]["source_scoped_fib"] = [
            r
            for r in json.loads(self.run("P", "ip", "-j", "route", "show", "table", "all"))
            if str(r.get("table")) == PART
        ]
        if self.covering_route:
            state["P"]["matched"] = json.loads(self.run("P", "ip", "-j", "route", "get", "fibmatch", DST))
        return state

    def verify(self, label):
        zombie = label in ("zombie", "withdraw_converged")
        converged = label == "withdraw_converged"
        leak = label in ("leak_unselected", "leak_selected")
        expected_path = [ASNS[n] for n in ("CAPO" if label == "leak_selected" else "APO")]
        expected = {
            "P": None if zombie else "O",
            "M": None if converged else ("C" if label == "leak_selected" else "A"),
            "C": None if converged else "A",
            "A": None if converged else "P",
        }
        deadline = time.monotonic() + 75
        while True:
            state = self.evidence()
            ok = True
            for n, r in state.items():
                if "protocols" in r:
                    for peer in PEERS[n]:
                        ok &= bool(re.search(rf"^peer_{peer}\s+.*Established", r["protocols"], re.M))
            for n, hop in expected.items():
                entries = state[n]["fib"]
                ok &= [e.get("gateway") for e in entries] == ([self.via(n, hop)[0]] if hop else [])
            ok &= (DST + "/32" in state["O"]["rib"]) != zombie
            ok &= (DST + "/32" in state["P"]["rib"]) != zombie
            ok &= (DST + "/32" in state["M"]["rib"]) != converged
            ok &= (DST + "/32" in state["M"]["customer_received"]) == leak
            if not converged:
                chosen = state["M"]["rib"].split("BGP.as_path:", 1)[-1].splitlines()[0].strip()
                ok &= chosen == " ".join(map(str, expected_path))
            if leak:
                ok &= bool(
                    re.search(r"BGP\.as_path:\s+64514 64513 64515 64516\b", state["M"]["customer_received"])
                )
            ok &= bool(state["P"]["source_scoped_fib"]) == (label == "partial")
            if self.covering_route:
                match = state["P"]["matched"]
                ok &= len(match) == 1 and str(match[0].get("table")) == TABLE
                ok &= bool(match) and match[0].get("gateway") == self.via("P", "O")[0]
                ok &= bool(match) and match[0].get("dst") in (
                    ("198.19.251.0/30",) if zombie else (DST, DST + "/32")
                )
            if ok:
                return state
            if time.monotonic() > deadline:
                raise RuntimeError(f"{label} convergence failed: {json.dumps(state)}")
            time.sleep(0.5)


def measure(lab, args):
    from authorMeasurement import run_trial

    directory = lab.out
    echo = lab.stack.enter_context(
        subprocess.Popen(
            [*lab.command("O"), "python3", "-u", "-c", ECHO_SERVER, DST],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
    )
    lab.stack.callback(echo.stdin.close)
    if echo.stdout.readline().strip() != "ready":
        raise RuntimeError("Echo server failed")
    sessions = {
        n: lab.stack.enter_context(openProbeSession(lab.command(n), ip, DST, scheduled=True))
        for n, ip in SOURCES.items()
    }
    plan = {
        "nodes": NODES,
        "asns": ASNS,
        "peers": PEERS,
        "prefix": DST + "/32",
        "sources": SOURCES,
        "allowable_export": "C is the customer of both A and M; the A-learned prefix must not be exported to M.",
        "ingress": {n: lab.via("M", n)[0] for n in ("A", "C")},
        "port": PORT,
        "covering_route_at_P": lab.covering_route,
    }
    save(directory, "setup", plan)
    for rep in range(args.repetitions):
        seed = 817110 + rep
        ports = random.Random(seed + 10000).sample(range(18000, 27000), 24)

        def snapshot(label):
            start = now()
            before = lab.verify(label)
            obs = {}
            for n, addr in SOURCES.items():
                # The transport sends real UDP probes. Both vantage points share the same sampled source ports.
                echoes = json.loads(lab.run(n, "python3", "-c", ECHO_DF, addr, DST, json.dumps(ports)))
                trial = run_trial(
                    addr,
                    DST,
                    sessions[n],
                    seed,
                    args.database,
                    "baywatch_em",
                    directory,
                    topology_pair=dict(source_ip=addr, target_ip=DST),
                )
                obs[n] = dict(echo=echoes, trial=trial)
            after = lab.verify(label)
            save(
                directory,
                f"{rep:02}-{label}",
                dict(
                    label=label,
                    rep=rep,
                    seed=seed,
                    start=start,
                    end=now(),
                    before=before,
                    after=after,
                    observations=obs,
                ),
            )
            print(rep, label, now(), flush=True)

        lab.configure("M", prefer_customer=False)
        snapshot("healthy")
        if not lab.covering_route:
            with ExitStack() as restore:
                lab.partial(restore)
                snapshot("partial")
            snapshot("partial_restored")
        with ExitStack() as restore:
            lab.pause_transit()
            restore.callback(lab.resume)
            lab.ctl("O", "disable", "originate")
            try:
                snapshot("zombie")
                lab.resume()
                save(directory, f"{rep:02}-withdraw_converged", lab.verify("withdraw_converged"))
            finally:
                lab.resume()
                lab.ctl("O", "enable", "originate")
        snapshot("zombie_restored")
        if lab.covering_route:
            continue
        for preferred in (False, True):
            suffix = "selected" if preferred else "unselected"
            lab.configure("M", prefer_customer=preferred)
            if preferred:
                snapshot("preferred_healthy")
            try:
                lab.configure("C", leak=True)
                snapshot("leak_" + suffix)
            finally:
                lab.configure("C", leak=False)
            snapshot("restored_" + suffix)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("--kubeconfig", required=True, type=Path)
    p.add_argument("--database", required=True)
    p.add_argument("--repetitions", type=int, default=3)
    p.add_argument(
        "--covering-route",
        action="store_true",
        help="Measure a withdrawn /32 with a working less-specific route at P",
    )
    args = p.parse_args()
    out = args.directory.resolve()
    if (
        not re.fullmatch(r"bgp-faults-[0-9-]+", out.name)
        or not json.loads((out / "base.json").read_text())["passed"]
    ):
        raise ValueError("Use a fresh base-verified BGP experiment directory")
    (out / "scratch").mkdir(exist_ok=False)
    os.environ["BAYWATCH_OUTPUT_DIR"] = str(out / "scratch")
    with ExitStack() as stack:
        lab = Lab(WcmpPaths(GROUPS[0], args.kubeconfig, NS, stack), out, stack, args.covering_route)
        lab.install()
        save(out, "initial-control", lab.verify("healthy"))
        for n, src in SOURCES.items():
            ping = lab.run(n, "ping", "-I", src, "-c", "3", "-W", "1", DST)
            if not re.search(r"3 packets transmitted, 3 (?:packets )?received", ping):
                raise RuntimeError(ping)
            (out / f"initial-ping-{n}.txt").write_text(ping)
        measure(lab, args)
    after = {}
    for n in NODES:
        rules = json.loads(lab.run(n, "ip", "-j", "rule"))
        routes = json.loads(lab.run(n, "ip", "-j", "route", "show", "table", "all"))
        aliases = lab.run(n, "ip", "-4", "-o", "addr", "show", "dev", "lo")
        if any(
            str(r.get("table")) in (PART, TABLE) or str(r.get("priority")) in (PART, TABLE)
            for r in rules + routes
        ):
            raise RuntimeError(f"Residual routing state {n}")
        if any(ip + "/32" in aliases for ip in [DST, *SOURCES.values()]):
            raise RuntimeError(f"Residual aliases {n}")
        after[n] = lab.run(n, "birdc", "show", "status")
    save(out, "cleanup", after)


if __name__ == "__main__":
    main()
