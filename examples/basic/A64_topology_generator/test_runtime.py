#!/usr/bin/env python3
"""Manually check a running legacy AS64 deployment against its exported topology.json."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Interface, IPv4Network
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener


MAP_SUFFIX = ".a64.map.seed"


def run(*args):
    """Return command output or raise an error with the command's diagnostic message."""
    result = subprocess.run(args, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f"{' '.join(args)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def project_containers(compose_file, project):
    """Index the project's running containers by their SEED ASN and node name labels."""
    compose = ["docker", "compose", "-f", str(compose_file)]
    if project:
        compose += ["-p", project]
    ids = run(*compose, "ps", "-q").split()
    if not ids:
        raise RuntimeError(f"No containers are running for {compose_file}; check the project name")
    labels = run("docker", "inspect", "--format", "{{.Id}} {{json .Config.Labels}}", *ids)
    containers = {}
    for line in labels.splitlines():
        container, fields = line.split(" ", 1)
        metadata = json.loads(fields)
        asn = metadata.get("org.seedsecuritylabs.seedemu.meta.asn")
        name = metadata.get("org.seedsecuritylabs.seedemu.meta.nodename")
        if asn and name:
            key = (int(asn), name)
            if key in containers:
                raise ValueError(f"Multiple containers in the project match AS{asn}/{name}")
            containers[key] = container
    return containers


def check_maps(compose_file, project, data, containers, timeout):
    """Check both map views, their node and network data, and the observer's control port."""
    compose = ["docker", "compose", "-f", str(compose_file)]
    if project:
        compose += ["-p", project]
    config = json.loads(run(*compose, "config", "--format", "json"))
    services = config["services"]
    observer = services["traffic_observer" + MAP_SUFFIX]
    observer_port = int(observer["environment"]["TRAFFIC_CONTROL_ADDR"].rsplit(":", 1)[1])
    urls = {}
    for name in ("internetmap_toplogy", "internetmap_geo"):
        binding = run(*compose, "port", name + MAP_SUFFIX, "80").splitlines()[0]
        port = int(binding.rsplit(":", 1)[1])
        urls[name] = f"http://127.0.0.1:{port}"
    # Query the published loopback ports directly even when HTTP_PROXY is set.
    opener = build_opener(ProxyHandler({}))

    def fetch(base, path):
        """Fetch a page or API response from the map view's Nginx server."""
        with opener.open(base + path, timeout=5) as response:
            return response.read()

    def scoped_rows(base, resource):
        """Select InternetMap records belonging to this Compose project."""
        url = f"/api/v1/{resource}"
        rows = json.loads(fetch(base, url))["result"]
        return [row for row in rows
                if (row.get("Labels") or {}).get("com.docker.compose.project") == config["name"]]

    asn = data["asn"]
    plan = data["plan"]
    planned_nodes = {(asn, name): (site["lat"], site["lon"]) for site in plan["pops"].values()
                     for name in site["edges"] + site["cores"]}
    customers = {(stub["asn"], name): (stub["lat"], stub["lon"]) for stub in data["stubs"]
                 if "lat" in stub and "lon" in stub for name in ("router0", stub["host"])}
    expected_nodes = planned_nodes | customers
    expected_nets = {edge["network"]: edge["prefix"] for edge in plan["links"]}
    deadline = time.monotonic() + timeout
    while True:
        try:
            for view, base in urls.items():
                geo = view == "internetmap_geo"
                html = fetch(base, "/pro/map/3d" if geo else "/pro/map").lower()
                if b'id="app"' not in html or b"internetmap" not in html:
                    raise RuntimeError(f"{view} did not return the InternetMap page")
                nodes = scoped_rows(base, "container")
                metadata = {row["Id"]: row["meta"]["emulatorInfo"] for row in nodes}
                for (node_asn, name), coords in expected_nodes.items():
                    info = metadata.get(containers[node_asn, name], {})
                    if info.get("asn") != node_asn or info.get("name") != name:
                        raise RuntimeError(f"{view} is missing AS{node_asn}/{name} from this project")
                    if geo and (float(info["latitude"]), float(info["longitude"])) != coords:
                        raise RuntimeError(f"Map coordinates for AS{node_asn}/{name} differ from the plan")
                networks = [row["meta"]["emulatorInfo"] for row in scoped_rows(base, "network")]
                visible = {net["name"]: net.get("prefix") for net in networks
                           if net.get("scope") == str(asn)}
                for net, prefix in expected_nets.items():
                    if visible.get(net) != prefix:
                        raise RuntimeError(f"{view} is missing AS{asn} network {net} with prefix {prefix}")
            with socket.create_connection(("127.0.0.1", observer_port), timeout=3):
                pass
            break
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"InternetMap check failed: {error}") from error
            time.sleep(2)
    print(f"Verified {len(planned_nodes)} AS{asn} routers, {len(customers)} customer nodes "
          f"with coordinates, and {len(expected_nets)} internal networks in InternetMap. "
          f"Observer port {observer_port} is reachable.", flush=True)


def bird_neighbors(output):
    """Extract the peer ASN and IPv4 address of each established BIRD session."""
    peers = set()
    for block in re.split(r"(?m)^(?=\S)", output):
        if not re.match(r"\S+\s+BGP\s", block):
            continue
        state = re.search(r"(?m)^\s*BGP state:\s*(\w+)", block)
        remote_as = re.search(r"(?m)^\s*Neighbor AS:\s*(\d+)", block)
        if state and state[1] == "Established":
            address = re.search(r"(?m)^\s*Neighbor address:\s*([\d.]+)", block)
            if not remote_as or not address:
                raise ValueError("Established BIRD session is missing the peer ASN or address")
            peers.add((int(remote_as[1]), address[1]))
    return peers


def expected_external_neighbors(data):
    """Match IXes with stub ASes and derive the expected eBGP peers from their addresses."""
    if "ebgp_neighbors" not in data and "sites" not in data:
        # Older exports contain only stub host addresses and cannot identify IX peers.
        return {}
    neighbors = data["ebgp_neighbors"]
    expected = {}
    for site in data["sites"]:
        edge, ix = site["edge"], site["ix"]
        stubs = {s["asn"] for s in data["stubs"] if s["ix"] == ix}
        declared = neighbors[edge]
        if ({row["ix"] for row in declared} != {ix}
                or {row["peer_asn"] for row in declared} != stubs
                or len(declared) != len(stubs)):
            raise ValueError(f"The eBGP peers of {edge} do not match the stub ASes at IX{ix}")
        expected[edge] = {(row["peer_asn"], str(IPv4Interface(row["peer_address"]).ip))
                          for row in declared}
    if expected.keys() != neighbors.keys():
        raise ValueError("The eBGP peer list and the site table name different edge routers")
    return expected


def expected_neighbors(routing):
    """Validate the rendered iBGP peer table or derive it from a legacy reflector list."""
    nodes = set(routing["participants"])
    reflectors = set(routing["reflectors"])
    if "peers" in routing:
        peers = {node: set(neighbors) for node, neighbors in routing["peers"].items()}
        if peers.keys() != nodes:
            raise ValueError("The rendered iBGP peer table disagrees with the participant list")
        for node, neighbors in peers.items():
            if node in neighbors or any(node not in peers.get(peer, ()) for peer in neighbors):
                raise ValueError(f"The iBGP peer table for {node} contains a self-loop or one-way entry")
            if routing["mode"] == "full-mesh" and neighbors != nodes - {node}:
                raise ValueError(f"The iBGP full mesh for {node} is incomplete")
        return peers
    return {node: nodes - {node} if node in reflectors or not reflectors else set(reflectors)
            for node in nodes}


def check_runtime(data, containers, failed=None):
    """Check active BGP sessions and bidirectional reachability from the first available stub."""
    asn = int(data["asn"])
    peers = expected_neighbors(data["routing"])
    external = expected_external_neighbors(data)
    loopbacks = {node: str(IPv4Interface(address).ip)
                 for node, address in data["loopbacks"].items()}
    participants = set(peers) - {failed}
    routers = set(loopbacks) - {failed}

    def check_router(node):
        """Count established iBGP and eBGP sessions after checking the live peer lists."""
        container = containers[asn, node]
        internal_count = external_count = 0
        if node in participants or node in external:
            output = run("docker", "exec", container, "birdc", "show", "protocols", "all")
            established = bird_neighbors(output)
            expected = {loopbacks[n] for n in peers.get(node, set()) - {failed}}
            actual = {addr for remote, addr in established if remote == asn}
            if actual != expected:
                raise RuntimeError(f"{node} iBGP peers: missing {sorted(expected - actual)}, "
                                   f"unexpected {sorted(actual - expected)}")
            internal_count = len(actual)
            if external:
                actual_external = {pair for pair in established if pair[0] != asn}
                wanted = external.get(node, set())
                if actual_external != wanted:
                    raise RuntimeError(f"{node} eBGP peers: missing {sorted(wanted - actual_external)}, "
                                       f"unexpected {sorted(actual_external - wanted)}")
                external_count = len(actual_external)
        return internal_count, external_count

    missing = (participants | external.keys()) - routers - {failed}
    if missing:
        raise ValueError(f"Missing loopbacks for BGP participants: {sorted(missing)}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(check_router, sorted(routers)))
        sessions = sum(ibgp for ibgp, _ in counts) // 2
        summary = f"{sessions} established iBGP sessions"
        if external:
            summary += f", {sum(ebgp for _, ebgp in counts)} established eBGP sessions"
        down_ixes = {site["ix"] for site in data.get("sites", []) if site["edge"] == failed}
        stubs = [s for s in data["stubs"] if s.get("ix") not in down_ixes]
        if len(stubs) < 2:
            return summary + ". Skipping inter-AS pings because fewer than two stubs are available."
        first, *others = stubs
        remote = [s for s in others if s["asn"] != first["asn"]]
        if not remote:
            return summary + ". Skipping inter-AS pings because all available stubs belong to one AS."

        def ping(pair):
            """Send one ICMP echo request from the stub's host to a host in another AS."""
            source, target = pair
            host = containers[int(source["asn"]), source["host"]]
            address = str(IPv4Interface(target["address"]).ip)
            run("docker", "exec", host, "ping", "-n", "-c", "1", "-W", "2", address)

        probes = (pair for stub in remote for pair in ((first, stub), (stub, first)))
        list(pool.map(ping, probes))
    return summary + f", {2 * len(remote)} directed pings between stubs passed"


def wait_for_convergence(data, containers, timeout, failed=None):
    """Wait for BGP and forwarding checks to pass, reporting the last error on timeout."""
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        try:
            print(check_runtime(data, containers, failed), flush=True)
            return
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Network did not converge within {timeout} seconds: {error}") from error
            if str(error) != previous:
                print(f"Waiting for convergence: {error}", flush=True)
                previous = str(error)
            time.sleep(2)


def direct_probe(link, asn, containers):
    """Ping both ways with TTL 1 using the addresses assigned at either end of a link."""
    network = link["network"]
    subnet = IPv4Network(link["prefix"])
    endpoints = []
    for node in (link["left"], link["right"]):
        container = containers[asn, node]
        state = json.loads(run("docker", "exec", container, "ip", "-j", "-4",
                               "address", "show", "dev", network))
        if len(state) != 1 or "UP" not in state[0]["flags"]:
            raise RuntimeError(f"Interface {node}/{network} is down or missing")
        addresses = [item["local"] for item in state[0]["addr_info"]
                     if IPv4Interface(item["local"]).ip in subnet]
        if len(addresses) != 1:
            raise ValueError(f"Expected one address in {subnet} for {node}/{network}, got {addresses}")
        endpoints.append((container, addresses[0]))
    for source, target in (endpoints, reversed(endpoints)):
        run("docker", "exec", source[0], "ping", "-n", "-c", "1", "-W", "2", "-t", "1",
            "-I", network, target[1])
    print(f"Direct link verified between {link['left']} and {link['right']} on {network} "
          f"({endpoints[0][1]}, {endpoints[1][1]})", flush=True)


def run_link_failover(data, containers, timeout):
    """Disable a plane 1 inter-PoP link, verify its plane 2 counterpart, and restore the link."""
    plan = data["plan"]
    cross = [link for link in plan["links"] if link["kind"] == "inter-pop"]
    primary = next((link for link in cross if link["plane"] == 1), None)
    if primary is None or plan["plane_num"] < 2:
        raise ValueError("--link-failover requires at least two adjacent PoPs and two planes")

    def sites(link):
        """Identify the PoP pair so the backup link connects the same sites."""
        return {plan["cores"][link[end]]["pop"] for end in ("left", "right")}

    backup = next(link for link in cross if link["plane"] == 2 and sites(link) == sites(primary))
    asn = int(data["asn"])
    container = containers[asn, primary["left"]]
    network = primary["network"]
    direct_probe(primary, asn, containers)
    direct_probe(backup, asn, containers)
    print(f"Disabling plane 1 interface {primary['left']}/{network}", flush=True)
    try:
        run("docker", "exec", container, "ip", "link", "set", "dev", network, "down")
        state = json.loads(run("docker", "exec", container, "ip", "-j", "link", "show",
                               "dev", network))
        if "UP" in state[0]["flags"]:
            raise RuntimeError(f"{network} is still up after the simulated link failure")
        direct_probe(backup, asn, containers)
        wait_for_convergence(data, containers, timeout)
    finally:
        print(f"Restoring plane 1 interface {primary['left']}/{network}", flush=True)
        run("docker", "exec", container, "ip", "link", "set", "dev", network, "up")
    direct_probe(primary, asn, containers)
    wait_for_convergence(data, containers, timeout)


def main():
    """Load a legacy AS64 topology export and run the selected checks and failover tests."""
    runner_compose = (os.getenv("TEST_RUNNER_COMPOSE_FILE")
                      or os.getenv("EXAMPLE_RUNNER_COMPOSE_FILE"))
    default_compose = (Path(runner_compose) if runner_compose
                       else Path(__file__).parent / "output/docker-compose.yml")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="directory containing topology.json and docker-compose.yml")
    parser.add_argument("-p", "--project-name", help="project name used by docker compose up")
    parser.add_argument("--timeout", type=int, default=300, help="convergence timeout per stage in seconds")
    parser.add_argument("--failover", metavar="RR", nargs="?", const="",
                        help="stop the named route reflector (defaults to the first RR)")
    parser.add_argument("--link-failover", action="store_true",
                        help="disable a plane 1 inter-PoP link and verify its plane 2 counterpart")
    args = parser.parse_args()
    compose = (args.output / "docker-compose.yml" if args.output else default_compose).resolve()
    data = json.loads((compose.parent / "topology.json").read_text(encoding="utf-8"))
    containers = project_containers(compose, args.project_name)
    wait_for_convergence(data, containers, args.timeout)
    check_maps(compose, args.project_name, data, containers, min(args.timeout, 60))
    if args.link_failover:
        run_link_failover(data, containers, args.timeout)
    if args.failover is not None:
        reflectors = sorted(data["routing"]["reflectors"])
        if len(reflectors) < 2:
            raise ValueError("--failover requires at least two running route reflectors")
        name = args.failover or reflectors[0]
        if name not in reflectors:
            raise ValueError(f"{name} is not among this project's route reflectors: {reflectors}")
        container = containers[int(data["asn"]), name]
        print(f"Stopping route reflector {name}", flush=True)
        try:
            run("docker", "stop", "--time", "3", container)
            wait_for_convergence(data, containers, args.timeout, failed=name)
        finally:
            print(f"Restarting route reflector {name}", flush=True)
            run("docker", "start", container)
        wait_for_convergence(data, containers, args.timeout)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc))
