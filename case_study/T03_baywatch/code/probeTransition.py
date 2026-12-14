#!/usr/bin/env python3
"""From a SEED source node, read port batches on stdin and emit TTL replies on stdout.

One UDP datagram is sent per TTL per flow to the case's fixed destination.
The Linux socket error queue ties each ICMP response to the originating socket.
"""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
import json
import select
import socket
import struct
import sys
import time
from threading import Lock

IP_RECVERR = 11  # Linux uapi/linux/in.h


def readHop(sock, ttl):
    """Send once with ttl on connected UDP socket sock and record the ICMP sender."""
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, ttl)
    payload = struct.pack("!QB", time.monotonic_ns(), ttl)
    sock.send(payload)
    poller = select.poll()
    poller.register(sock, select.POLLERR)
    deadline = time.monotonic() + 0.25
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not poller.poll(max(1, int(remaining * 1000))):
            return {"ip": None, "status": "timeout"}
        echo, messages, _, _ = sock.recvmsg(128, 256, socket.MSG_ERRQUEUE)
        if echo == payload:
            break
    for level, kind, data in messages:
        if level == socket.IPPROTO_IP and kind == IP_RECVERR and len(data) >= 24:
            _, origin, icmp_type, code = struct.unpack_from("=IBBB", data)
            ip = socket.inet_ntoa(data[20:24])
            if (origin, icmp_type, code) == (2, 11, 0):
                return {"ip": ip, "status": "ttl-exceeded"}
            return {"ip": None, "status": f"icmp-{origin}-{icmp_type}-{code}", "sender": ip}
    raise RuntimeError("Linux error queue did not contain an IPv4 extended error")


def traceFlow(port, source, target, terminal=False, target_port=33434, first_ttl=1, ttls=None):
    """Read the two router replies and optionally a third probe to the destination."""
    hops = []
    for ttl in ttls if ttls is not None else range(first_ttl, first_ttl + (3 if terminal else 2)):
        # TTLs use the same five-tuple. readHop also matches the quoted payload.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((source, port))
            sock.setsockopt(socket.IPPROTO_IP, IP_RECVERR, 1)
            sock.connect((target, target_port))
            hops.append(readHop(sock, ttl))
        if ttls is None:
            time.sleep(0.002)
    return {"port": port, "hops": hops}


def scheduledBatch(requests, args, pool):
    """Keep one outstanding socket per five-tuple while overlapping waits on distinct flows."""
    groups = defaultdict(list)
    for index, (port, ttl) in enumerate(requests):
        if not (1 <= ttl <= 32 and 1024 <= port <= 65535):
            raise ValueError("Invalid scheduled probe")
        groups[port].append((index, ttl))
    results = [None] * len(requests)
    lock = Lock()
    next_send = time.monotonic()

    def measure(flow):
        nonlocal next_send
        port, entries = flow
        for index, ttl in entries:
            with lock:
                delay = next_send - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                next_send = time.monotonic() + 0.001
            (hop,) = traceFlow(
                port, str(args.source), str(args.target), target_port=args.target_port, ttls=[ttl]
            )["hops"]
            results[index] = {"port": port, "ttl": ttl, "timestamp": int(time.time()), **hop}

    list(pool.map(measure, groups.items()))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=IPv4Address)
    parser.add_argument("target", type=IPv4Address)
    parser.add_argument("--terminal", action="store_true")
    parser.add_argument("--target-port", type=int, default=33434)
    parser.add_argument("--first-ttl", type=int, default=1)
    parser.add_argument("--scheduled", action="store_true")
    args = parser.parse_args()
    with ThreadPoolExecutor(max_workers=16) as pool:
        for line in sys.stdin:
            requests = json.loads(line)
            if args.scheduled:
                rows = scheduledBatch(requests, args, pool)
            else:
                rows = [
                    traceFlow(
                        port,
                        str(args.source),
                        str(args.target),
                        args.terminal,
                        args.target_port,
                        args.first_ttl,
                    )
                    for port in requests
                ]
            print(json.dumps(rows), flush=True)
