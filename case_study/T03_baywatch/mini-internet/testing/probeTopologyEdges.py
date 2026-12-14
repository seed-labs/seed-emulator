#!/usr/bin/env python3
"""Run inside one mini-internet network namespace. Exchange JSON batches on stdin/stdout.

Read the IPv4 FIB or transmit tagged UDP datagrams and collect native-interface
ingress records. All destinations are representative addresses from this case.
"""
import errno
import json
import socket
import struct
import subprocess
import sys

SINK = 49310
TTL = 64
ADDRESSES = {
    "source": "198.18.30.10",
    "ingress": "198.18.30.254",
    "major": "198.18.31.20",
    "minor": "198.18.34.10",
    "merge": "198.18.35.254",
    "target": "198.18.35.10",
}


def readIp(*args):
    """Read netns IPv4 interface or route records using iproute2 JSON."""
    return json.loads(subprocess.check_output(["ip", "-j", "-4", *args]))


def collectIngress(sock, tag):
    """Drain this worker's tagged ingress queue and retain packet/interface identities."""
    events = []
    while True:
        try:
            data, addr = sock.recvfrom(256)
        except BlockingIOError:
            return events
        if (
            addr[2] != socket.PACKET_HOST
            or len(data) != 48
            or data[:1] != b"\x45"
            or data[9] != socket.IPPROTO_UDP
            or data[22:24] != struct.pack("!H", SINK)
            or data[28:44] != tag
        ):
            continue
        events.append(
            [
                struct.unpack("!I", data[-4:])[0],
                data[8],
                addr[0],
                socket.inet_ntoa(data[12:16]),
                socket.inet_ntoa(data[16:20]),
                struct.unpack("!H", data[20:22])[0],
            ]
        )


def sendFlows(name, jobs, tag):
    """Send (id, destination node, source port) jobs from this case address."""
    results = []
    for number, destination, port in jobs:
        if name == destination or not 40000 <= port < 49000:
            raise ValueError("Invalid mini-internet endpoint or source port")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((ADDRESSES[name], port))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, TTL)
            try:
                size = sock.sendto(tag + struct.pack("!I", number), (ADDRESSES[destination], SINK))
                if size != 20:
                    raise ValueError("Incomplete send")
                results.append([number, 0])
            except OSError as error:
                if error.errno not in {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN}:
                    raise
                results.append([number, error.errno])
    return results


def serveNode(name, tag):
    """Provide packet capture, injection and FIB inventory for one verified container."""
    addrs = readIp("addr")
    local = [a["local"] for it in addrs if it["ifname"] != "lo" for a in it["addr_info"]]
    if ADDRESSES[name] not in local:
        raise ValueError(f"Expected {name} address in this namespace")
    with socket.socket(
        socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(0x0800)
    ) as capture, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink:
        capture.setblocking(False)
        capture.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        sink.bind(("", SINK))
        sink.setblocking(False)
        print(json.dumps({"node": name, "addresses": local}), flush=True)
        for line in sys.stdin:
            cmd, arg = json.loads(line)
            if cmd == "state":
                out = {"addresses": readIp("addr"), "routes": readIp("route", "show")}
            elif cmd == "send":
                out = sendFlows(name, arg, tag)
            elif cmd == "drain":
                out = collectIngress(capture, tag)
                while True:
                    try:
                        sink.recv(256)
                    except BlockingIOError:
                        break
            elif cmd == "drops":
                out = struct.unpack("II", capture.getsockopt(263, 6, 8))[1]
            else:
                raise ValueError(cmd)
            print(json.dumps(out, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    serveNode(sys.argv[1], bytes.fromhex(sys.argv[2]))
