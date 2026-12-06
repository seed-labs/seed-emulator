"""EID-routed dual-stack TUN gateway with five explicit outer modalities."""

from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import os
import queue
import selectors
import secrets
import socket
import struct
import subprocess
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from collections import OrderedDict

MSH = struct.Struct("!BBBBBBHII")
GEO = struct.Struct("!hhhh")
# Opt-in extension following the existing MSH marker. Per-hop path indexes
# prevent ambiguous routing; each path is limited to 64 links.
REPL = struct.Struct("!4sB16sQBB")
REPL_MAGIC = b"SRP1"
MAX_PATHS = 4
MAX_PATH_HOPS = 64
DEDUP_TTL = 60.0
DEDUP_MAX_ENTRIES = 10000
PORT = 19790


UDP_MODES = {"ipv4": (1, 19789), "ipv6": (2, 19789), "geonet": (5, PORT)}


def packet_destination(packet):
    """Validate a complete native IP datagram and extract its destination."""
    if not packet:
        raise ValueError("empty IP packet")
    version = packet[0] >> 4
    if version == 4:
        if len(packet) < 20:
            raise ValueError("short IPv4 packet")
        header_size = (packet[0] & 15) * 4
        if header_size < 20 or len(packet) < header_size:
            raise ValueError("invalid IPv4 header")
        if struct.unpack_from("!H", packet, 2)[0] != len(packet):
            raise ValueError("invalid IPv4 length")
        return str(ipaddress.IPv4Address(packet[16:20]))
    if version == 6:
        if len(packet) < 40 or struct.unpack_from("!H", packet, 4)[0] + 40 != len(packet):
            raise ValueError("invalid IPv6 length (jumbograms unsupported)")
        next_header = packet[6]
        if next_header == 44:
            raise ValueError("IPv6 fragment headers are not supported")
        return str(ipaddress.IPv6Address(packet[24:40]))
    raise ValueError("unsupported inner IP version")


def encode(packet, src, dst, hops=64, modality=5):
    inner = 2 if packet and packet[0] >> 4 == 6 else 1
    return MSH.pack(0x8D, 1, modality, 1, inner, hops, 0, dst, src) + packet


def decode(payload, expected_modality=5):
    if len(payload) < MSH.size + 20:
        raise ValueError("short IPv4 frame")
    magic, version, modality, flags, inner, hops, flow, dst, src = MSH.unpack_from(payload)
    packet = payload[MSH.size :]
    if (magic, version, modality) != (0x8D, 1, expected_modality) or flags & 2:
        raise ValueError("unsupported MSH")
    packet_destination(packet)
    if inner != (1 if packet[0] >> 4 == 4 else 2):
        raise ValueError("MSH inner family mismatch")
    return packet, src, dst, hops


def leg_local_ip(config, leg):
    """A leg override is family-specific; legacy configs retain their defaults."""
    return str(ipaddress.ip_address(
        leg.get("local_ip", config.get("local_ipv6" if leg["modality"] == "ipv6" else "local_ip"))
    ))


def envelope_budget(config, modality):
    # scion-netcat (without -u) carries a QUIC byte stream: it segments our
    # uint16-length-prefixed frames rather than sending them as IP datagrams.
    if modality == "scion":
        return 65535
    overhead = {"ipv4": 28, "ipv6": 48, "geonet": 36, "mpls": 4}[modality]
    return config.get("underlay_mtu", 1500) - overhead


def validate_config(config):
    mpls_resolution_timeout = config.get("mpls_resolution_timeout", 300)
    if (isinstance(mpls_resolution_timeout, bool)
            or not isinstance(mpls_resolution_timeout, (int, float))
            or not 0 < mpls_resolution_timeout < float("inf")):
        raise ValueError("mpls_resolution_timeout must be a positive finite number of seconds")
    if type(config.get("underlay_mtu", 1500)) is not int or not 1280 <= config.get("underlay_mtu", 1500) <= 65535:
        raise ValueError("underlay_mtu must be an integer in 1280..65535")
    ipaddress.IPv4Address(config["local_ip"])
    if type(config.get("tun_mtu", 1400)) is not int or not 1280 <= config.get("tun_mtu", 1400) <= 65535:
        raise ValueError("tun_mtu must be an integer in 1280..65535")
    peers = set()
    for leg in config["legs"].values():
        mode = leg["modality"]
        if mode == "ipv6":
            own = ipaddress.IPv6Address(leg_local_ip(config, leg))
            peer = ipaddress.IPv6Address(leg["peer_ip"])
            if own.scope_id is not None or peer.scope_id is not None:
                raise ValueError("IPv6 underlay requires explicit unicast addresses without scope")
            if own.is_link_local or peer.is_link_local or own.is_unspecified or peer.is_unspecified or own.is_multicast or peer.is_multicast or own.is_loopback or peer.is_loopback or own.ipv4_mapped or peer.ipv4_mapped:
                raise ValueError("IPv6 underlay requires explicit unicast addresses without scope")
        else:
            own = ipaddress.IPv4Address(leg_local_ip(config, leg))
            peer = ipaddress.IPv4Address(leg["peer_ip"])
        # SCION's stream framing carries only sender IPv4, not local address.
        identity = (mode, peer) if mode == "scion" else (mode, own, peer)
        if mode not in {"ipv4", "ipv6", "geonet", "mpls", "scion"} or peer == own or identity in peers:
            raise ValueError("invalid or ambiguous peer")
        if leg["modality"] == "mpls" and (
            type(leg.get("label")) is not int or not 16 <= leg["label"] <= 1048575
        ):
            raise ValueError("invalid MPLS label")
        if leg["modality"] == "scion":
            ia = leg.get("peer_ia", "")
            try:
                isd, asn = ia.split("-", 1)
                if not 1 <= int(isd) <= 65535 or not 0 < int(asn) <= 0xFFFFFFFF:
                    raise ValueError("invalid SCION IA")
            except (ValueError, AttributeError) as exc:
                raise ValueError("invalid SCION IA for this private-AS example") from exc
        peers.add(identity)
    validate_routes(config, config["routes_by_id"])


def validate_routes(config, routes):
    if not isinstance(routes, dict) or len(routes) > 4096:
        raise ValueError("routes_by_id must be an object with at most 4096 entries")
    for destination, route in routes.items():
        if (
            not isinstance(destination, str)
            or not destination.isascii()
            or not destination.isdecimal()
            or str(int(destination)) != destination
            or not 0 < int(destination) <= 0xFFFFFFFF
        ):
            raise ValueError("invalid destination EID")
        if not isinstance(route, dict):
            raise ValueError("route must be an object")
        if route.get("action") == "deliver":
            if set(route) != {"action"} or int(destination) != config["endpoint_id"]:
                raise ValueError("deliver must target local EID")
        elif (
            set(route) != {"action", "leg"}
            or route.get("action") != "forward"
            or not isinstance(route.get("leg"), str)
            or route["leg"] not in config["legs"]
        ):
            raise ValueError("invalid forward route")
    for address, eid in config["endpoints"].items():
        if str(ipaddress.ip_address(address)) != address:
            raise ValueError("endpoint address must be canonical")
        if str(eid) not in routes:
            raise ValueError("endpoint has no route")
    if routes.get(str(config["endpoint_id"])) != {"action": "deliver"}:
        raise ValueError("local endpoint must retain deliver route")


class RouteStore:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.generation = 0
        self.routes = json.loads(json.dumps(config["routes_by_id"]))

    def snapshot(self):
        with self.lock:
            return {
                "generation": self.generation,
                "routes_by_id": json.loads(json.dumps(self.routes)),
            }

    def replace(self, request):
        if not isinstance(request, dict) or set(request) != {"generation", "routes_by_id"}:
            raise ValueError("expected generation and routes_by_id")
        generation = request["generation"]
        if type(generation) is not int or generation < 1:
            raise ValueError("generation must be a positive integer")
        validate_routes(self.config, request["routes_by_id"])
        routes = json.loads(json.dumps(request["routes_by_id"]))
        with self.lock:
            if generation != self.generation + 1:
                raise GenerationConflict("generation must equal current generation + 1")
            self.routes = routes
            self.generation = generation
            return {"generation": generation, "route_count": len(routes)}


class GenerationConflict(ValueError):
    pass


def validate_policies(config, policies):
    if not isinstance(policies, dict) or len(policies) > 4096:
        raise ValueError("policies must be an object with at most 4096 entries")
    topology = config.get("replication_topology", {})
    for source, edges in topology.items():
        if not isinstance(edges, dict):
            raise ValueError("replication topology entry must be an object")
        for leg, peer in edges.items():
            if not isinstance(leg, str) or type(peer) is not int or not 0 < peer <= 0xFFFFFFFF:
                raise ValueError("invalid replication topology edge")
    for destination, paths in policies.items():
        if not isinstance(destination, str) or not destination.isdecimal() or str(int(destination)) != destination or not 0 < int(destination) <= 0xFFFFFFFF:
            raise ValueError("invalid destination EID")
        if not isinstance(paths, list) or len(paths) > MAX_PATHS:
            raise ValueError("destination paths must be an array with at most four paths")
        signatures = set()
        for path in paths:
            signature = json.dumps(path, sort_keys=True)
            if signature in signatures:
                raise ValueError("duplicate redundant path")
            signatures.add(signature)
            if not isinstance(path, list) or not 1 <= len(path) <= MAX_PATH_HOPS:
                raise ValueError("path must contain 1..64 hops")
            current = config["endpoint_id"]
            seen = {current}
            for index, hop in enumerate(path):
                if not isinstance(hop, dict) or set(hop) != {"node", "leg"}:
                    raise ValueError("hop must contain node and leg")
                node, leg_id = hop["node"], hop["leg"]
                if (type(node) is not int or not 0 < node <= 0xFFFFFFFF
                        or not isinstance(leg_id, str) or not 1 <= len(leg_id.encode()) <= 255):
                    raise ValueError("invalid path hop")
                if node in seen or topology.get(str(current), {}).get(leg_id) != node:
                    raise ValueError("path leg does not match trusted topology or loops")
                seen.add(node)
                current = node
            if current != int(destination):
                raise ValueError("path must end at destination")
            # The topology carries EIDs/leg IDs, not remote transport modes.
            # Reserve the largest supported datagram outer header for every
            # edge, using the service's guaranteed minimum path MTU.
            header_size = MSH.size + REPL.size + sum(5 + len(hop["leg"].encode()) for hop in path)
            if ("tun_mtu" in config or "underlay_mtu" in config) and header_size + config.get("tun_mtu", 1400) > envelope_budget(config, "ipv6"):
                raise ValueError(
                    f"replication path requires underlay_mtu >= "
                    f"{header_size + config.get('tun_mtu', 1400) + 48}; "
                    "increase all path MTUs or shorten the path"
                )


class RedundancyStore:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.generation = 0
        self.policies = {}

    def snapshot(self):
        with self.lock:
            return {"generation": self.generation, "policies": json.loads(json.dumps(self.policies))}

    def replace(self, request):
        if not isinstance(request, dict) or set(request) != {"generation", "policies"}:
            raise ValueError("expected generation and policies")
        generation = request["generation"]
        if type(generation) is not int or generation < 1:
            raise ValueError("generation must be a positive integer")
        validate_policies(self.config, request["policies"])
        policies = json.loads(json.dumps(request["policies"]))
        with self.lock:
            if generation != self.generation + 1:
                raise GenerationConflict("generation must equal current generation + 1")
            self.policies, self.generation = policies, generation
            return {"generation": generation, "destination_count": len(policies)}


class DedupCache:
    """At-most-once delivery while entries survive the TTL and bounded cache."""
    def __init__(self, ttl=DEDUP_TTL, max_entries=DEDUP_MAX_ENTRIES, clock=time.monotonic):
        self.ttl, self.max_entries, self.clock = ttl, max_entries, clock
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def seen(self, key):
        now = self.clock()
        with self.lock:
            while self.entries and next(iter(self.entries.values())) <= now:
                self.entries.popitem(last=False)
            if key in self.entries:
                return True
            self.entries[key] = now + self.ttl
            while len(self.entries) > self.max_entries:
                self.entries.popitem(last=False)
            return False


def encode_replication(packet, src, dst, hops, session, sequence, path, index, modality):
    frame = encode(packet, src, dst, hops, modality)
    if len(path) > MAX_PATH_HOPS or not 0 <= index < len(path):
        raise ValueError("invalid replication route")
    extension = REPL.pack(REPL_MAGIC, 1, session, sequence, len(path), index)
    extension += b"".join(struct.pack("!IB", node, len(leg.encode())) + leg.encode() for node, leg in path)
    header = bytearray(frame[:MSH.size])
    header[3] = 5  # data + opt-in source-route extension
    return bytes(header) + extension + frame[MSH.size:]


def decode_replication(payload):
    if len(payload) < MSH.size + REPL.size or payload[3] != 5:
        raise ValueError("short replication frame")
    magic, version, session, sequence, count, index = REPL.unpack_from(payload, MSH.size)
    if magic != REPL_MAGIC or version != 1 or not 1 <= count <= MAX_PATH_HOPS or index >= count:
        raise ValueError("invalid replication extension")
    offset = MSH.size + REPL.size
    path = []
    for _ in range(count):
        if offset + 5 > len(payload):
            raise ValueError("short replication path")
        node, size = struct.unpack_from("!IB", payload, offset)
        offset += 5
        if not size or offset + size > len(payload):
            raise ValueError("invalid replication leg")
        try:
            leg = payload[offset:offset + size].decode("utf-8")
        except UnicodeError as exc:
            raise ValueError("invalid replication leg") from exc
        path.append((node, leg))
        offset += size
    header = bytearray(payload[:MSH.size])
    header[3] = 1
    frame = bytes(header) + payload[offset:]
    packet, src, dst, hops = decode(frame, expected_modality=MSH.unpack_from(frame)[2])
    return packet, src, dst, hops, session, sequence, path, index


def mpls_frame(local_mac, peer_mac, label, payload):
    if type(label) is not int or not 16 <= label <= 1048575:
        raise ValueError("invalid MPLS label")
    return peer_mac + local_mac + b"\x88\x47" + struct.pack("!I", (label << 12) | 0x140) + payload


def parse_mpls(frame, local_mac):
    if (
        len(frame) < 18 + MSH.size + PROBE.size
        or frame[:6] != local_mac
        or frame[12:14] != b"\x88\x47"
    ):
        raise ValueError("not a local MPLS frame")
    header = struct.unpack_from("!I", frame, 14)[0]
    if not header & 0x100 or not header & 0xFF:
        raise ValueError("unsupported MPLS stack or exhausted TTL")
    return header >> 12, frame[6:12], frame[18:]


def resolve_mpls(local_ip, peer_ip, deadline=300.0):
    """Resolve the MPLS next-hop MAC before the bounded startup deadline."""
    expires = time.monotonic() + deadline
    last_error = None

    def remaining():
        budget = expires - time.monotonic()
        if budget <= 0:
            raise RuntimeError(
                f"MPLS neighbor {peer_ip} on {local_ip} unresolved after {deadline:g}s"
            ) from last_error
        return budget

    while True:
        remaining()
        try:
            subprocess.run(
                ["ping", "-I", local_ip, "-c", "1", "-W", "2", peer_ip],
                capture_output=True, timeout=min(4, remaining()),
            )
            interfaces = json.loads(subprocess.check_output(
                ["ip", "-j", "addr"], timeout=min(4, remaining())
            ))
            interface = next(
                item for item in interfaces
                if any(info.get("local") == local_ip for info in item["addr_info"])
            )
            entries = json.loads(subprocess.check_output(
                ["ip", "-j", "neigh", "show", "to", peer_ip, "dev", interface["ifname"]],
                timeout=min(4, remaining()),
            ))
            if len(entries) == 1 and "lladdr" in entries[0]:
                return (
                    interface["ifname"],
                    bytes.fromhex(interface["address"].replace(":", "")),
                    bytes.fromhex(entries[0]["lladdr"].replace(":", "")),
                )
            last_error = ValueError("MPLS neighbor MAC not resolved")
        except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as exc:
            last_error = exc
        time.sleep(min(1.0, remaining()))


PROBE = struct.Struct("!BQ")


def probe_frame(modality, token, response=False):
    return MSH.pack(0x8D, 1, modality, 2, 0, 1, 0, 0, 0) + PROBE.pack(2 if response else 1, token)


def parse_probe(payload, modality):
    if len(payload) < MSH.size or not payload[3] & 2:
        return None
    if len(payload) != MSH.size + PROBE.size:
        raise ValueError("invalid probe length")
    header = MSH.unpack_from(payload)
    kind, token = PROBE.unpack_from(payload, MSH.size)
    if header != (0x8D, 1, modality, 2, 0, 1, 0, 0, 0) or kind not in (1, 2):
        raise ValueError("invalid probe header")
    return kind, token


class ScionSender:
    """A bounded worker per peer keeps subprocess waits off the packet loop."""

    def __init__(self, local_ip, legs, executable="/modal/scion-netcat"):
        self.local_ip = local_ip
        self.executable = executable
        self.queues = {name: queue.Queue(maxsize=8) for name in legs}
        self.results = queue.Queue(maxsize=max(1, len(legs) * 16))
        self.stop = threading.Event()
        self.workers = []
        for name, leg in legs.items():
            worker = threading.Thread(target=self._run, args=(name, leg), daemon=True)
            worker.start()
            self.workers.append(worker)

    def submit(self, name, payload, business=False):
        try:
            self.queues[name].put_nowait((payload, business))
        except queue.Full as exc:
            raise OSError("SCION peer send queue full") from exc

    def _run(self, name, leg):
        pending = self.queues[name]
        while not self.stop.is_set():
            try:
                payload, business = pending.get(timeout=0.1)
            except queue.Empty:
                continue
            frame = socket.inet_aton(leg.get("local_ip", self.local_ip)) + struct.pack("!H", len(payload)) + payload
            try:
                result = subprocess.run(
                    [self.executable, "-N", f"{leg['peer_ia']},[{leg['peer_ip']}]:5000"],
                    input=frame,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
                success = result.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                success = False
            while not self.stop.is_set():
                try:
                    self.results.put((name, business, success), timeout=0.1)
                    break
                except queue.Full:
                    continue

    def close(self):
        self.stop.set()
        for worker in self.workers:
            worker.join(timeout=3)


class PeerProbes:
    def __init__(self, legs, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = {}
        self.next_send = {}
        self.metrics = {
            name: {
                "status": "unknown",
                "peer": leg["peer_ip"],
                "modality": leg["modality"],
                "timeout_s": 3.0 if leg["modality"] == "scion" else 1.0,
                "sent": 0,
                "success": 0,
                "timeouts": 0,
                "consecutive_timeouts": 0,
                "recoveries": 0,
                "rtt_ms": None,
            }
            for name, leg in legs.items()
        }

    def due(self):
        now = self.clock()
        result = []
        with self.lock:
            for name, metrics in self.metrics.items():
                pending = self.pending.get(name)
                if pending and now - pending[1] >= metrics["timeout_s"]:
                    del self.pending[name]
                    metrics["timeouts"] += 1
                    metrics["consecutive_timeouts"] += 1
                    if metrics["consecutive_timeouts"] >= 3:
                        metrics["status"] = "down"
                if name not in self.pending and now >= self.next_send.get(name, 0):
                    token = secrets.randbits(64)
                    self.pending[name] = (token, now)
                    self.next_send[name] = now + 1.0
                    metrics["sent"] += 1
                    result.append((name, token))
        return result

    def receive(self, name, token):
        with self.lock:
            pending = self.pending.get(name)
            if (
                pending is None
                or pending[0] != token
                or self.clock() - pending[1] >= self.metrics[name]["timeout_s"]
            ):
                return False
            del self.pending[name]
            metrics = self.metrics[name]
            metrics["recoveries"] += metrics["status"] == "down"
            metrics["status"] = "up"
            metrics["success"] += 1
            metrics["consecutive_timeouts"] = 0
            metrics["rtt_ms"] = round((self.clock() - pending[1]) * 1000, 3)
            return True

    def snapshot(self):
        with self.lock:
            return {name: dict(value) for name, value in self.metrics.items()}


class Gateway:
    def __init__(self, config):
        validate_config(config)
        self.config = config
        self.route_store = RouteStore(config)
        self.redundancy_store = RedundancyStore(config)
        self.session_id = secrets.token_bytes(16)
        self.sequence = 0
        self.dedup = DedupCache()
        self.counts = Counter()
        self.probes = PeerProbes(config["legs"])
        self.fd = os.open("/dev/net/tun", os.O_RDWR)
        fcntl.ioctl(self.fd, 0x400454CA, struct.pack("16sH", b"modal0", 0x1001))
        self.udp_sockets = {}
        self.udp_peers = {}
        self.mpls_sockets = {}
        self.mpls_peers = {}
        self.mpls_refresh_at = {}
        self.selector = selectors.DefaultSelector()
        for leg_id, leg in config["legs"].items():
            mode = leg["modality"]
            if mode not in UDP_MODES:
                continue
            local = leg_local_ip(config, leg)
            # Keep the historical mode key for default-address sockets.
            default = config.get("local_ipv6" if mode == "ipv6" else "local_ip")
            key = mode if default and local == str(ipaddress.ip_address(default)) else (mode, local)
            if key not in self.udp_sockets:
                ipv6 = mode == "ipv6"
                sock = socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_DGRAM)
                if ipv6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_DONTFRAG, 1)
                else:
                    # Linux IP_MTU_DISCOVER/IP_PMTUDISC_DO: a smaller real
                    # route MTU must report EMSGSIZE, not silently fragment.
                    sock.setsockopt(socket.IPPROTO_IP, 10, 2)
                sock.bind((local, UDP_MODES[mode][1]))
                self.udp_sockets[key] = sock
                self.udp_peers[key] = {}
                self.selector.register(sock, selectors.EVENT_READ, ("udp", key))
            self.udp_peers[key][str(ipaddress.ip_address(leg["peer_ip"]))] = leg_id

        for leg_id, leg in config["legs"].items():
            if leg["modality"] != "mpls":
                continue
            interface, local_mac, peer_mac = resolve_mpls(
                leg_local_ip(config, leg), leg["peer_ip"],
                deadline=config.get("mpls_resolution_timeout", 300),
            )
            if interface not in self.mpls_sockets:
                raw = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x8847))
                raw.bind((interface, 0))
                self.mpls_sockets[interface] = (raw, local_mac)
                self.selector.register(raw, selectors.EVENT_READ, ("mpls", interface))
            self.mpls_peers[leg_id] = (interface, peer_mac)
            self.mpls_refresh_at[leg_id] = 0.0

        self.scion_receiver = None
        self.scion_buffer = b""
        self.scion_legs = {
            leg["peer_ip"]: key
            for key, leg in config["legs"].items()
            if leg["modality"] == "scion"
        }
        if self.scion_legs:
            deadline = time.monotonic() + 60
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", 30255), timeout=1):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("SCION daemon did not become ready")
                    time.sleep(0.25)
            self.scion_receiver = subprocess.Popen(
                ["/modal/scion-netcat", "-l", "-k", "5000"],
                stdout=subprocess.PIPE,
            )
            self.selector.register(self.scion_receiver.stdout, selectors.EVENT_READ, "scion")
        self.scion_sender = None
        if self.scion_legs:
            self.scion_sender = ScionSender(
                config["local_ip"],
                {name: leg for name, leg in config["legs"].items() if leg["modality"] == "scion"},
            )
        self.selector.register(self.fd, selectors.EVENT_READ, "tun")

    def refresh_mpls_peer(self, leg_id):
        """Revalidate an MPLS peer against the current kernel neighbor entry."""
        leg = self.config["legs"][leg_id]
        now = time.monotonic()
        if now < self.mpls_refresh_at.get(leg_id, 0):
            return
        # Bound work on both the periodic path and repeated unknown frames.
        self.mpls_refresh_at[leg_id] = now + 2.0
        interface, old_peer_mac = self.mpls_peers[leg_id]
        try:
            links = json.loads(subprocess.check_output(
                ["ip", "-j", "link", "show", "dev", interface], timeout=0.2,
            ))
            local_mac = bytes.fromhex(links[0]["address"].replace(":", ""))
            entries = json.loads(subprocess.check_output(
                ["ip", "-j", "neigh", "show", "to", leg["peer_ip"], "dev", interface],
                timeout=0.2,
            ))
            if len(local_mac) != 6 or local_mac == bytes(6) or local_mac[0] & 1:
                raise ValueError("invalid local MAC")
            self.mpls_sockets[interface] = (self.mpls_sockets[interface][0], local_mac)
            if len(entries) != 1 or set(entries[0].get("state", [])) & {"FAILED", "INCOMPLETE"}:
                return
            peer_mac = bytes.fromhex(entries[0].get("lladdr", "").replace(":", ""))
            if len(peer_mac) != 6 or peer_mac == bytes(6) or peer_mac[0] & 1:
                return
            self.mpls_peers[leg_id] = (interface, peer_mac)
            if peer_mac != old_peer_mac:
                self.counts["mpls_peer_mac_refresh"] += 1
                # Replies to probes sent to the old identity must not revive
                # the new peer; discard pending RTT and health state.
                with self.probes.lock:
                    self.probes.pending.pop(leg_id, None)
                    self.probes.next_send.pop(leg_id, None)
                    self.probes.metrics[leg_id].update(
                        status="unknown", rtt_ms=None, consecutive_timeouts=0,
                    )
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
            self.counts["mpls_peer_refresh_errors"] += 1

    def send_udp(self, leg_id, payload):
        leg = self.config["legs"][leg_id]
        mode = leg["modality"]
        if mode == "geonet":
            lat, lon, *_ = self.config["location"]
            peer_lat, peer_lon, *_ = leg["peer_location"]
            payload = GEO.pack(*(round(x * 100) for x in (lat, lon, peer_lat, peer_lon))) + payload
        self.check_envelope(payload, mode, geographic=True)
        local = leg_local_ip(self.config, leg)
        key = (mode, local)
        if key not in self.udp_sockets:
            key = mode
        self.udp_sockets[key].sendto(payload, (leg["peer_ip"], UDP_MODES[mode][1]))

    def check_envelope(self, payload, modality, geographic=False):
        budget = envelope_budget(self.config, modality)
        if geographic and modality == "geonet":
            budget += GEO.size  # send_udp has already attached this shim
        if len(payload) > budget:
            self.counts["drop_envelope_budget"] += 1
            raise ValueError(f"{modality} envelope {len(payload)} exceeds budget {budget}")

    def _send_replication(self, packet, src, dst, hops, session, sequence, path, index):
        if hops <= 1 or index >= len(path):
            self.counts["drop_hop_limit"] += 1
            return
        node, leg_id = path[index]
        if (
            leg_id not in self.config["legs"]
            or self.config["legs"][leg_id].get("peer_eid") != node
        ):
            self.counts["drop_replication_route"] += 1
            return
        leg = self.config["legs"][leg_id]
        modality = leg["modality"]
        mode = {"ipv4": 1, "ipv6": 2, "mpls": 3, "scion": 4, "geonet": 5}[modality]
        payload = encode_replication(packet, src, dst, hops - 1, session, sequence, path, index, mode)
        self.check_envelope(payload, modality)
        if modality == "mpls":
            self.refresh_mpls_peer(leg_id)
            interface, peer_mac = self.mpls_peers[leg_id]
            raw, local_mac = self.mpls_sockets[interface]
            self.check_envelope(payload, "mpls")
            raw.send(mpls_frame(local_mac, peer_mac, leg["label"], payload))
        elif modality == "scion":
            self.check_envelope(payload, "scion")
            self.scion_sender.submit(leg_id, payload, business=True)
        else:
            self.send_udp(leg_id, payload)
        self.counts["copies_tx"] += 1
        if modality != "scion":
            self.counts["tx:" + leg_id] += 1
            self.counts["tx_modality:" + modality] += 1

    def accept_replication(self, payload, incoming_leg, modality):
        packet, src, dst, hops, session, sequence, path, index = decode_replication(payload)
        expected = {"ipv4": 1, "ipv6": 2, "mpls": 3, "scion": 4, "geonet": 5}
        if MSH.unpack_from(payload)[2] != expected[modality]:
            raise ValueError("replication modality mismatch")
        node, leg_id = path[index]
        if node != self.config["endpoint_id"]:
            raise ValueError("replication path node mismatch")
        peer_eid = self.config["legs"][incoming_leg].get("peer_eid")
        expected_sender = src if index == 0 else path[index - 1][0]
        topology = self.config.get("replication_topology", {})
        if (peer_eid != expected_sender
                or topology.get(str(expected_sender), {}).get(leg_id) != node):
            raise ValueError("replication incoming peer mismatch")
        validate_policies(
            {**self.config, "endpoint_id": src},
            {str(dst): [[{"node": n, "leg": leg} for n, leg in path]]},
        )
        if self.config["endpoint_id"] == dst:
            if self.config["endpoints"].get(packet_destination(packet)) != dst:
                raise ValueError("replication destination mismatch")
            if index != len(path) - 1:
                raise ValueError("replication route continues past destination")
            if self.dedup.seen((src, session, sequence, dst)):
                self.counts["dedup_drops"] += 1
                return
            os.write(self.fd, packet)
            self.counts["delivered_to_tun"] += 1
            return
        if index + 1 >= len(path):
            raise ValueError("replication route ended before destination")
        self._send_replication(packet, src, dst, hops, session, sequence, path, index + 1)

    def forward(self, packet, src, dst, hops, replication=None):
        if (replication is None and src == self.config["endpoint_id"]
                and dst != self.config["endpoint_id"] and hasattr(self, "redundancy_store")):
            policies = self.redundancy_store.snapshot()["policies"]
            paths = policies.get(str(dst), [])
            if paths:
                self.sequence += 1
                for path in paths:
                    wire_path = [(hop["node"], hop["leg"]) for hop in path]
                    self._send_replication(packet, src, dst, hops, self.session_id, self.sequence, wire_path, 0)
                return
        route = self.route_store.routes.get(str(dst))
        if route is None:
            self.counts["drop_no_route"] += 1
            return
        if route["action"] == "deliver":
            if self.config["endpoints"].get(packet_destination(packet)) != dst:
                self.counts["drop_destination_mismatch"] += 1
                return
            os.write(self.fd, packet)
            self.counts["delivered_to_tun"] += 1
            return
        if hops <= 1:
            self.counts["drop_hop_limit"] += 1
            return
        leg_id = route["leg"]
        leg = self.config["legs"][leg_id]
        modality = leg["modality"]
        if modality == "mpls":
            interface, peer_mac = self.mpls_peers[leg_id]
            raw, local_mac = self.mpls_sockets[interface]
            payload = encode(packet, src, dst, hops - 1, modality=3)
            self.check_envelope(payload, "mpls")
            raw.send(mpls_frame(local_mac, peer_mac, leg["label"], payload))
        elif modality == "scion":
            payload = encode(packet, src, dst, hops - 1, modality=4)
            self.check_envelope(payload, "scion")
            self.scion_sender.submit(leg_id, payload, business=True)
            return
        else:
            self.send_udp(leg_id, encode(packet, src, dst, hops - 1, modality=UDP_MODES[modality][0]))
        self.counts["tx:" + leg_id] += 1
        self.counts["tx_modality:" + modality] += 1

    def send_probe(self, leg_id, token, response=False):
        leg = self.config["legs"][leg_id]
        if leg["modality"] == "mpls":
            interface, peer_mac = self.mpls_peers[leg_id]
            raw, local_mac = self.mpls_sockets[interface]
            raw.send(
                mpls_frame(local_mac, peer_mac, leg["label"], probe_frame(3, token, response))
            )
        elif leg["modality"] == "scion":
            self.scion_sender.submit(leg_id, probe_frame(4, token, response))
        else:
            self.send_udp(leg_id, probe_frame(UDP_MODES[leg["modality"]][0], token, response))

    def handle_probe(self, payload, modality, leg_id):
        probe = parse_probe(payload, modality)
        if probe is None:
            return False
        kind, token = probe
        if kind == 1:
            self.send_probe(leg_id, token, response=True)
        else:
            self.probes.receive(leg_id, token)
        return True

    def run(self):
        try:
            while True:
                for leg_id in self.mpls_peers:
                    self.refresh_mpls_peer(leg_id)
                if self.scion_sender:
                    while True:
                        try:
                            leg_id, business, success = self.scion_sender.results.get_nowait()
                        except queue.Empty:
                            break
                        if not success:
                            self.counts[
                                "scion_send_errors" if business else "probe_send_errors"
                            ] += 1
                        elif business:
                            self.counts["tx:" + leg_id] += 1
                            self.counts["tx_modality:scion"] += 1
                for leg_id, token in self.probes.due():
                    try:
                        self.send_probe(leg_id, token)
                    except OSError:
                        self.counts["probe_send_errors"] += 1
                for key, _ in self.selector.select(timeout=0.1):
                    try:
                        if key.data == "tun":
                            packet = os.read(self.fd, 65535)
                            if len(packet) < 20:
                                raise ValueError("short packet")
                            dst = self.config["endpoints"].get(packet_destination(packet))
                            if dst is None:
                                self.counts["drop_unknown_endpoint"] += 1
                                continue
                            self.counts["ingress"] += 1
                            self.forward(packet, self.config["endpoint_id"], dst, 64)
                        elif key.data == "scion":
                            chunk = os.read(key.fileobj.fileno(), 65535)
                            if not chunk:
                                raise RuntimeError("SCION receiver exited")
                            self.scion_buffer += chunk
                            while len(self.scion_buffer) >= 6:
                                sender = socket.inet_ntoa(self.scion_buffer[:4])
                                size = struct.unpack_from("!H", self.scion_buffer, 4)[0]
                                if size < MSH.size:
                                    raise RuntimeError("invalid SCION framing")
                                if len(self.scion_buffer) < 6 + size:
                                    break
                                payload = self.scion_buffer[6 : 6 + size]
                                self.scion_buffer = self.scion_buffer[6 + size :]
                                if sender not in self.scion_legs:
                                    self.counts["drop_unknown_scion_peer"] += 1
                                    continue
                                if self.handle_probe(payload, 4, self.scion_legs[sender]):
                                    continue
                                if len(payload) >= MSH.size and payload[3] == 5:
                                    self.accept_replication(payload, self.scion_legs[sender], "scion")
                                else:
                                    packet, src, dst, hops = decode(payload, expected_modality=4)
                                    self.counts["rx:" + self.scion_legs[sender]] += 1
                                    self.counts["rx_modality:scion"] += 1
                                    self.forward(packet, src, dst, hops)
                        elif isinstance(key.data, tuple) and key.data[0] == "mpls":
                            interface = key.data[1]
                            raw, local_mac = self.mpls_sockets[interface]
                            frame = raw.recv(65535)
                            label, peer_mac, payload = parse_mpls(frame, local_mac)
                            matches = [
                                leg_id
                                for leg_id, identity in self.mpls_peers.items()
                                if identity == (interface, peer_mac)
                                and self.config["legs"][leg_id]["label"] == label
                            ]
                            if len(matches) != 1:
                                self.counts["drop_unknown_mpls_peer_or_label"] += 1
                                candidates = [
                                    leg_id for leg_id, leg in self.config["legs"].items()
                                    if leg["modality"] == "mpls"
                                    and self.mpls_peers[leg_id][0] == interface
                                    and leg["label"] == label
                                ]
                                if len(candidates) == 1:
                                    self.refresh_mpls_peer(candidates[0])
                                continue
                            if self.handle_probe(payload, 3, matches[0]):
                                continue
                            if len(payload) >= MSH.size and payload[3] == 5:
                                self.accept_replication(payload, matches[0], "mpls")
                                continue
                            packet, src, dst, hops = decode(payload, expected_modality=3)
                            self.counts["rx:" + matches[0]] += 1
                            self.counts["rx_modality:mpls"] += 1
                            self.forward(packet, src, dst, hops)
                        else:
                            socket_key = key.data[1]
                            mode = socket_key[0] if isinstance(socket_key, tuple) else socket_key
                            frame, addr = key.fileobj.recvfrom(65535)
                            peer = str(ipaddress.ip_address(addr[0]))
                            if peer not in self.udp_peers[socket_key] or addr[1] != UDP_MODES[mode][1]:
                                self.counts["drop_unknown_peer"] += 1
                                continue
                            leg_id = self.udp_peers[socket_key][peer]
                            if mode == "geonet":
                                if len(frame) < GEO.size:
                                    raise ValueError("short geographic shim")
                                frame = frame[GEO.size :]
                            modality = UDP_MODES[mode][0]
                            if self.handle_probe(frame, modality, leg_id):
                                continue
                            if len(frame) >= MSH.size and frame[3] == 5:
                                self.accept_replication(frame, leg_id, mode)
                                continue
                            packet, src, dst, hops = decode(frame, expected_modality=modality)
                            self.counts["rx:" + leg_id] += 1
                            self.counts["rx_modality:" + mode] += 1
                            self.forward(packet, src, dst, hops)
                    except (ValueError, OSError, struct.error, subprocess.TimeoutExpired):
                        self.counts["packet_errors"] += 1
        finally:
            self.selector.close()
            if self.scion_sender:
                self.scion_sender.close()
            if self.scion_receiver:
                self.scion_receiver.terminate()
                self.scion_receiver.wait(timeout=5)
            for sock in self.udp_sockets.values():
                sock.close()
            for raw, _ in self.mpls_sockets.values():
                raw.close()
            os.close(self.fd)


def make_handler(gateway):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def respond(self, status, value):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path not in ("/health", "/telemetry", "/routes", "/probes", "/redundancy"):
                self.send_error(404)
                return
            value = (
                {"status": "ok", "name": gateway.config["name"]}
                if self.path == "/health"
                else (
                    dict(gateway.counts)
                    if self.path == "/telemetry"
                    else (
                        gateway.probes.snapshot()
                        if self.path == "/probes"
                        else (
                            gateway.redundancy_store.snapshot()
                            if self.path == "/redundancy"
                            else gateway.route_store.snapshot()
                        )
                    )
                )
            )
            self.respond(200, value)

        def do_POST(self):
            if self.path not in ("/routes", "/redundancy"):
                self.send_error(404)
                return
            if self.headers.get("Transfer-Encoding"):
                self.respond(400, {"error": "transfer encoding not supported"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    self.respond(413, {"error": "body must contain 1..65536 bytes"})
                    return
                payload = self.rfile.read(length)
                if len(payload) != length:
                    raise ValueError("incomplete request body")
                request = json.loads(payload)
                if self.path == "/redundancy":
                    result = gateway.redundancy_store.replace(request)
                else:
                    result = gateway.route_store.replace(request)
                self.respond(200, result)
            except GenerationConflict as exc:
                self.respond(409, {"error": str(exc)})
            except (ValueError, UnicodeError) as exc:
                self.respond(400, {"error": str(exc)})
            except TimeoutError:
                self.respond(408, {"error": "request body timeout"})
            finally:
                self.close_connection = True

        def log_message(self, *args):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config")
    args = parser.parse_args()
    with open(args.config, encoding="utf-8") as stream:
        gateway = Gateway(json.load(stream))

    Handler = make_handler(gateway)

    server = ThreadingHTTPServer((gateway.config["local_ip"], 50051), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        gateway.run()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
