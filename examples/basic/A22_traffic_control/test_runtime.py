#!/usr/bin/env python3
"""Check A22's live HTB and NetEm settings, then exercise them with UDP."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import select
import socket
import statistics
import struct
import subprocess
import sys
import time
from typing import NamedTuple


class Expected(NamedTuple):
    profile: str
    mbps: int
    delay_ms: float
    loss_pct: float


def expected_networks():
    """Independent reference values, so an incorrect generated rate cannot pass."""
    expected = {}
    for category, systems, rate, delay in [
        ("cat5",  (150, 154, 163),   100, 0.8),
        ("cat5e", (151, 160, 164),  1000, 0.4),
        ("cat6",  (152, 161, 170),  1000, 0.2),
        ("cat6a", (153, 162, 171), 10000, 0.1),
    ]:
        for asn in systems:
            expected[f"net_{asn}_net0"] = Expected(category, rate, delay, 0.05)
    for ix in range(100, 106):
        expected[f"net_ix_ix{ix}"] = Expected("multimode", 10000, 0.1, 0)

    # A22's intercity distances give these one-way delays (ms) and losses (%).
    for asn, span, delay, loss in [
        (2, "100_101", 21.059, 0.0511),
        (2, "101_102", 15.324, 0.0396),
        (2, "100_105", 11.916, 0.0328),
        (3, "100_103",  9.270, 0.0275),
        (3, "100_105", 11.916, 0.0328),
        (3, "103_105",  8.296, 0.0256),
        (3, "103_104", 10.610, 0.0302),
        (4, "100_104",  2.034, 0.0131),
        (4, "102_104",  7.346, 0.0237),
        (11, "102_105", 8.071, 0.0251),
        (12, "101_104", 22.103, 0.0532),
    ]:
        rate = 500 if asn in (11, 12) else 1000
        expected[f"net_{asn}_net_{span}"] = Expected("singlemode", rate, delay, loss)
    return expected


EXPECTED = expected_networks()


def check_topology(test, networks):
    ports = [p for net in networks for p in net["ports"]]
    nodes = {p["container"] for p in ports}
    addresses = {p["address"] for p in ports}
    names = {net["network"] for net in networks}
    test.structural_check(
        "A22 topology", len(nodes) == 58 and len(ports) == len(addresses) == 92 and
        len(networks) == 29 and names == set(EXPECTED) and all(len(n["ports"]) >= 2 for n in networks),
        f"{len(nodes)} nodes, {len(ports)} interfaces, {len(addresses)} addresses, {len(networks)} networks. "
        f"Unexpected or missing networks: {sorted(names ^ set(EXPECTED))}",
    )
    labels = test.compose["networks"]
    for net in networks:
        name = net["network"]
        if name not in EXPECTED:
            continue
        profile = labels.get(name, {}).get("labels", {}).get("org.seedsecuritylabs.seedemu.meta.tc.profile")
        ref = EXPECTED[name]
        test.structural_check(
            f"{name} profile and shared rate",
            profile == ref.profile and net["bandwidth_bps"] == ref.mbps * 1_000_000,
            f"{profile}, {net['bandwidth_bps']} bit/s, expected {ref.profile}, {ref.mbps} Mbit/s",
        )


def output(*args):
    return subprocess.check_output(args, text=True, timeout=15)


def htb_rates(device):
    """Return class IDs mapped to their (guaranteed, maximum) rates in Mbit/s."""
    def mbps(value):
        number, unit = re.fullmatch(r"([0-9.]+)([KMG])bit", value).groups()
        return float(number) * {"K": 0.001, "M": 1, "G": 1000}[unit]

    rates = {}
    for line in output("tc", "class", "show", "dev", device).splitlines():
        if line.startswith("class htb "):
            fields = line.split()
            rates[fields[2]] = (mbps(fields[fields.index("rate") + 1]), mbps(fields[fields.index("ceil") + 1]))
    return rates


def check_queues(networks, pids):
    """Read the live host classes and every container's queues using host iproute2."""
    queues = {}
    for container, pid in pids.items():
        for q in json.loads(output("nsenter", "-t", pid, "-n", "tc", "-j", "qdisc", "show")):
            if q["kind"] == "netem":
                queues[container, q["dev"]] = q

    for net in networks:
        name, dev = net["network"], net["interface"]
        ref = EXPECTED[name]
        rates = htb_rates(net["ifb"])
        root = rates.pop("1:1", None)
        share = ref.mbps / len(net["ports"])
        # tc rounds displayed rates, e.g. 10 Gbit/s divided by six reads 1666 Mbit/s.
        ok = (root == (ref.mbps, ref.mbps) and
              set(rates) == {p["class"] for p in net["ports"]} and
              all(math.isclose(rate, share, rel_tol=0.001) and ceil == ref.mbps
                  for rate, ceil in rates.values()))
        yield f"{name} HTB", ok, (
            f"Expected {ref.mbps} Mbit/s, {share:.3f} guaranteed per port. "
            f"Actual (rate, ceil) for root {root}, ports {rates}"
        )

        errors = []
        for port in net["ports"]:
            node = port["container"]
            queue = queues.get((node, dev), {})
            opts = queue.get("options", {})
            # tc -j reports seconds and a probability between 0 and 1.
            delay = opts.get("delay", {}).get("delay", 0) * 1000
            loss = opts.get("loss-random", {}).get("loss", 0) * 100
            placement = queue.get("parent") == "10:1" if ref.profile == "singlemode" else queue.get("root")
            if not placement or abs(delay - ref.delay_ms) > 0.002 or abs(loss - ref.loss_pct) > 0.0001:
                errors.append(f"{node}/{dev} got {queue}")
        yield f"{name} NetEm", not errors, (
            f"Expected {ref.delay_ms} ms, {ref.loss_pct}% loss on {len(net['ports'])} ports. " +
            " ".join(errors)
        )


def enter_namespace(fd):
    if hasattr(os, "setns"):
        os.setns(fd, os.CLONE_NEWNET)
    else:
        # The repository also runs on Python 3.10 and 3.11, before os.setns.
        import ctypes
        if ctypes.CDLL(None, use_errno=True).setns(fd, 0) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


def udp_socket(stack, pid):
    """Keep sockets from different network namespaces on the same host clock."""
    with open("/proc/self/ns/net", "rb") as host, open(f"/proc/{pid}/ns/net", "rb") as node:
        enter_namespace(node.fileno())
        try:
            return stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        finally:
            enter_namespace(host.fileno())


def probe(pids, flows, *, saturate=False):
    """Send low-rate probes on all links, or offer 120 Mbit/s per AS154 flow."""
    with ExitStack() as stack:
        senders, receivers = [], {}
        for src, dst in flows:
            rx = udp_socket(stack, pids[dst])
            rx.bind((dst, 0))
            rx.setblocking(False)
            receivers[rx] = (src, dst)
            tx = udp_socket(stack, pids[src])
            tx.bind((src, 0))
            tx.connect(rx.getsockname())
            senders.append(tx)

        samples = {flow: [] for flow in flows}
        batch, period = (5, 0.0004) if saturate else (1, 0.001)
        sent = 0
        payload = bytes(1192 if saturate else 112)
        tick = time.monotonic()
        start = tick + (0.5 if saturate else 0)
        stop = start + (3 if saturate else 40)
        # Drain in-flight delay probes. Count only the steady-state window for rates.
        while (now := time.monotonic()) < stop + (0 if saturate else 0.3):
            if now >= tick and tick < stop:
                for _ in range(batch):
                    for tx in senders:
                        tx.send(struct.pack("d", time.monotonic()) + payload)
                    sent += 1
                tick += period
            timeout = max(0, tick - time.monotonic()) if tick < stop else 0.01
            for rx in select.select(list(receivers), [], [], timeout)[0]:
                while True:
                    try:
                        packet = rx.recv(2048)
                    except BlockingIOError:
                        break
                    received = time.monotonic()
                    if received >= start:
                        samples[receivers[rx]].append(
                            (received - struct.unpack_from("d", packet)[0]) * 1000
                        )
    return samples, sent, stop - start


def check_links(networks, pids):
    # Use one directly connected pair per network to avoid multi-hop effects.
    pairs = {net["network"]: tuple(p["address"] for p in net["ports"][:2]) for net in networks}
    samples, sent, _ = probe(pids, pairs.values())
    for name, pair in pairs.items():
        ref = EXPECTED[name]
        values = samples[pair]
        delay = statistics.median(values) if values else float("inf")
        yield f"{name} UDP delay", ref.delay_ms - 0.04 <= delay <= ref.delay_ms + 0.5, (
            f"{pair[0]} -> {pair[1]} median {delay:.3f} ms, expected {ref.delay_ms} ms"
        )

        # Random drops follow a binomial distribution. With rare losses a
        # small sample may have zero drops even when NetEm is working.
        p = ref.loss_pct / 100
        mean = sent * p
        dropped = sent - len(values)
        tolerance = 5 * math.sqrt(mean * (1 - p))
        ok = abs(dropped - mean) <= tolerance and (mean < 15 or dropped > 0)
        yield f"{name} UDP loss", ok, (
            f"{dropped}/{sent} lost ({100 * dropped / sent:.4f}%), expected {ref.loss_pct}%"
        )


def check_sharing(pids):
    a, b, c = "10.154.0.71", "10.154.0.72", "10.154.0.129"
    ring = [(a, b), (b, c), (c, a)]
    for flows in (ring[:1], ring[:2], ring, ring + [(a, c)]):
        samples, _, duration = probe(pids, flows, saturate=True)
        rates = Counter()
        for (src, _), observations in samples.items():
            # Count Ethernet, IPv4 and UDP headers. Two flows from A share one class.
            rates[src] += len(observations) * (1200 + 42) * 8 / duration / 1e6
        expected = 100 / len(rates)
        total = sum(rates.values())
        ok = abs(total - 100) <= 4 and all(abs(rate - expected) <= 4 for rate in rates.values())
        measured = {src: round(rate, 2) for src, rate in rates.items()}
        yield f"AS154 UDP bandwidth, flows={len(flows)}", ok, (
            f"Mbit/s per sender {measured}, {total:.2f} total, "
            f"expected {expected:.2f} per sender, 100 total"
        )
        time.sleep(0.6)


def measure(networks):
    ports = [p for net in networks for p in net["ports"]]
    nodes = sorted({p["container"] for p in ports})
    lines = output("docker", "inspect", "-f", "{{.Name}} {{.State.Pid}}", *nodes)
    pids = dict(line.lstrip("/").split() for line in lines.splitlines())
    yield from check_queues(networks, pids)
    by_address = {p["address"]: pids[p["container"]] for p in ports}
    yield from check_links(networks, by_address)
    yield from check_sharing(by_address)


def run_test(test):
    import yaml

    folder = test.compose_file.parent / "traffic_control"
    networks = yaml.safe_load((folder / "networks.yaml").read_text())["networks"]
    check_topology(test, networks)
    if test.exit_code():
        return

    # host_tc.sh replaces matching IFBs. Do not take over an existing setup.
    ifbs = {n["ifb"] for n in networks}
    active = ifbs.intersection(name for _, name in socket.if_nameindex())
    if active:
        raise RuntimeError(f"Host shaping already active on {active}. Clean it before testing.")

    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    host_tc = [*sudo, str(folder / "host_tc.sh")]
    try:
        subprocess.run([*host_tc, "apply"], check=True, timeout=150)
        # Only the namespace worker needs elevated Python. Keep the repository
        # imports and the test report in the original runner process.
        result = subprocess.check_output(
            [*sudo, sys.executable, "-I", __file__, "--measure"],
            input=json.dumps(networks), text=True, timeout=150,
        )
        for name, passed, message in json.loads(result):
            test.results.append({
                "name": name, "status": "passed" if passed else "failed",
                "exit": 0 if passed else 1, "stdout": message, "stderr": "",
                "service": "A22", "command": "tc" if "UDP" not in name else "UDP probe",
            })
    finally:
        subprocess.run([*host_tc, "clean"], check=True, timeout=90)
        remaining = ifbs.intersection(name for _, name in socket.if_nameindex())
        if remaining:
            raise RuntimeError(f"host_tc.sh clean left active IFBs: {remaining}")


def main():
    # Also support running test_runtime.py directly from a source checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from seedemu.testing import ComposeRuntimeTest

    test = ComposeRuntimeTest(__file__)
    try:
        run_test(test)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        test.structural_check("A22 runtime setup, measurement or cleanup", False, str(error))
    test.write_summary("a22-runtime-test.json")
    return test.exit_code()


if __name__ == "__main__":
    if sys.argv[1:] == ["--measure"]:
        print(json.dumps(list(measure(json.load(sys.stdin)))))
    else:
        raise SystemExit(main())
