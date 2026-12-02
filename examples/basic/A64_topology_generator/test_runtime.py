#!/usr/bin/env python3
"""在已启动的 A64 项目中检查真实 eBGP/iBGP 会话、标签、地图和端到端转发。"""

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
    """执行命令并保留标准输出，遇到失败时显示诊断。"""
    result = subprocess.run(args, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f"{' '.join(args)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def project_containers(compose_file, project):
    """以 Compose 项目限定查询范围，用 SEED 的 ASN 和设备名标签定位运行容器。"""
    compose = ["docker", "compose", "-f", str(compose_file)]
    if project:
        compose += ["-p", project]
    ids = run(*compose, "ps", "-q").split()
    if not ids:
        raise RuntimeError(f"{compose_file} 没有运行的容器，请检查项目名称")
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
                raise ValueError(f"项目中有两个 AS{asn}/{name} 容器")
            containers[key] = container
    return containers


def check_maps(compose_file, project, data, containers, timeout):
    """通过本项目发布的端口检查两张地图、节点与专网数据，以及 observer 监听端口。"""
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
    # 本机的端口不要经 HTTP_PROXY 转发，否则可能读到代理的错误页。
    opener = build_opener(ProxyHandler({}))

    def fetch(base, path):
        """读取由该视图的 Nginx 服务提供的真实页面或 API 响应。"""
        with opener.open(base + path, timeout=5) as response:
            return response.read()

    def scoped_rows(base, resource):
        """检查 API 返回的每项都属于当前 Compose 项目，无标签也视为越界。"""
        url = f"/api/v1/{resource}"
        rows = json.loads(fetch(base, url))["result"]
        for row in rows:
            owner = (row.get("Labels") or {}).get("com.docker.compose.project")
            if owner != config["name"]:
                raise RuntimeError(f"{base}{url} 包含项目 {owner!r} 的条目 {row.get('Id')}")
        return rows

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
                    raise RuntimeError(f"{view} 未返回地图应用页面")
                nodes = scoped_rows(base, "container")
                metadata = {row["Id"]: row["meta"]["emulatorInfo"] for row in nodes}
                for (node_asn, name), coords in expected_nodes.items():
                    info = metadata.get(containers[node_asn, name], {})
                    if info.get("asn") != node_asn or info.get("name") != name:
                        raise RuntimeError(f"{view} 缺少本项目的 AS{node_asn}/{name}")
                    if geo and (float(info["latitude"]), float(info["longitude"])) != coords:
                        raise RuntimeError(f"地理视图中 AS{node_asn}/{name} 的经纬度与计划不符")
                networks = [row["meta"]["emulatorInfo"] for row in scoped_rows(base, "network")]
                visible = {net["name"]: net.get("prefix") for net in networks
                           if net.get("scope") == str(asn)}
                for net, prefix in expected_nets.items():
                    if visible.get(net) != prefix:
                        raise RuntimeError(f"{view} 缺少 AS{asn} 的内部网络 {net} {prefix}")
            with socket.create_connection(("127.0.0.1", observer_port), timeout=3):
                pass
            break
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"InternetMap 实测失败：{error}") from error
            time.sleep(2)
    print(f"InternetMap 已核对 AS{asn} 的 {len(planned_nodes)} 台路由器、"
          f"{len(customers)} 台有模拟坐标的客户设备、{len(expected_nets)} 张内部专网；"
          f"observer 端口 {observer_port} 可连接", flush=True)


def bird_neighbors(output):
    """从 BIRD 输出提取已建立会话的对端 ASN 和 IPv4 地址。"""
    peers = set()
    for block in re.split(r"(?m)^(?=\S)", output):
        if not re.match(r"\S+\s+BGP\s", block):
            continue
        state = re.search(r"(?m)^\s*BGP state:\s*(\w+)", block)
        remote_as = re.search(r"(?m)^\s*Neighbor AS:\s*(\d+)", block)
        if state and state[1] == "Established":
            address = re.search(r"(?m)^\s*Neighbor address:\s*([\d.]+)", block)
            if not remote_as or not address:
                raise ValueError("BIRD 已建立的 BGP 会话缺少对端 ASN 或地址")
            peers.add((int(remote_as[1]), address[1]))
    return peers


def frr_neighbors(output):
    """从 FRR IPv4 unicast summary 的 JSON 提取已建立会话的对端 ASN 和地址。"""
    data = json.loads(output)
    peers = data.get("ipv4Unicast", data).get("peers", {})
    return {(int(peer["remoteAs"]), address) for address, peer in peers.items()
            if peer["state"] == "Established"}


def expected_external_neighbors(data):
    """逐站核对 IX 与 stub 的归属，从仿真器导出的接入地址构建 eBGP 预期名单。"""
    if "ebgp_neighbors" not in data and "sites" not in data:
        # 早期编译结果只有 stub 主机地址，无法据此还原实际的 IX 会话。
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
            raise ValueError(f"{edge} 的 eBGP 清单与 IX{ix} 的 stub ASN 不符")
        expected[edge] = {(row["peer_asn"], str(IPv4Interface(row["peer_address"]).ip))
                          for row in declared}
    if expected.keys() != neighbors.keys():
        raise ValueError("eBGP 清单和站点表中的边缘路由器不一致")
    return expected


def expected_neighbors(routing):
    """读取渲染后的真实邻居表，检查端点和对称性；早期输出可由 RR 名单还原。"""
    nodes = set(routing["participants"])
    reflectors = set(routing["reflectors"])
    if "peers" in routing:
        peers = {node: set(neighbors) for node, neighbors in routing["peers"].items()}
        if peers.keys() != nodes:
            raise ValueError("渲染后的 iBGP 邻居表与参与设备名单不一致")
        for node, neighbors in peers.items():
            if node in neighbors or any(node not in peers.get(peer, ()) for peer in neighbors):
                raise ValueError(f"{node} 的 iBGP 邻居表存在自环或单向记录")
            if routing["mode"] == "full-mesh" and neighbors != nodes - {node}:
                raise ValueError(f"{node} 的 iBGP 全互联邻居不完整")
        return peers
    return {node: nodes - {node} if node in reflectors or not reflectors else set(reflectors)
            for node in nodes}


def check_runtime(data, containers, failed=None):
    """逐台检查存活节点的会话与 MPLS 转发，再以首个 stub 为端点双向探测各异 AS。"""
    asn = int(data["asn"])
    peers = expected_neighbors(data["routing"])
    external = expected_external_neighbors(data)
    loopbacks = {node: str(IPv4Interface(address).ip)
                 for node, address in data["loopbacks"].items()}
    participants = set(peers) - {failed}
    # 部分 MPLS 骨干可以不运行 iBGP，仍需检查其 LDP 和转发表。
    routers = set(loopbacks) - {failed}
    mpls = data["mpls"]

    def check_router(node):
        """读取当前路由器的实时状态并返回匹配的已建立邻居数。"""
        container = containers[asn, node]
        internal_count = external_count = 0
        if node in participants or node in external:
            backend = data.get("backends", {}).get(node, "frr" if mpls else "bird")
            if backend == "frr":
                output = run("docker", "exec", container, "vtysh", "-c",
                             "show bgp ipv4 unicast summary json")
                established = frr_neighbors(output)
            else:
                output = run("docker", "exec", container, "birdc", "show", "protocols", "all")
                established = bird_neighbors(output)
            expected = {loopbacks[n] for n in peers.get(node, set()) - {failed}}
            actual = {addr for remote, addr in established if remote == asn}
            if actual != expected:
                raise RuntimeError(f"{node} iBGP 缺少 {sorted(expected - actual)}，"
                                   f"额外 {sorted(actual - expected)}")
            internal_count = len(actual)
            if external:
                actual_external = {pair for pair in established if pair[0] != asn}
                wanted = external.get(node, set())
                if actual_external != wanted:
                    raise RuntimeError(f"{node} eBGP 缺少 {sorted(wanted - actual_external)}，"
                                       f"额外 {sorted(actual_external - wanted)}")
                external_count = len(actual_external)
        if mpls:
            neighbors = run("docker", "exec", container, "vtysh", "-c", "show mpls ldp neighbor")
            if not re.search(r"(?im)^\s*ipv4\s+\S+\s+OPERATIONAL\b", neighbors):
                raise RuntimeError(f"{node} 没有 OPERATIONAL 的 IPv4 LDP 邻居")
            table = run("docker", "exec", container, "vtysh", "-c", "show mpls table")
            if not re.search(r"(?im)^\s*\d+\s+LDP\b", table):
                raise RuntimeError(f"{node} 的 MPLS 转发表中没有 LDP 分配的入标签")
        return internal_count, external_count

    missing = (participants | external.keys()) - routers - {failed}
    if missing:
        raise ValueError(f"会话参与者缺少 loopback：{sorted(missing)}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(check_router, sorted(routers)))
        sessions = sum(ibgp for ibgp, _ in counts) // 2
        summary = f"{sessions} 对已建立 iBGP 会话"
        if external:
            summary += f"，{sum(ebgp for _, ebgp in counts)} 条已建立 eBGP 会话"
        down_ixes = {site["ix"] for site in data.get("sites", []) if site["edge"] == failed}
        stubs = [s for s in data["stubs"] if s.get("ix") not in down_ixes]
        if len(stubs) < 2:
            return summary + "；存活接入不足两个 stub，跳过跨 AS ping"
        first, *others = stubs
        remote = [s for s in others if s["asn"] != first["asn"]]
        if not remote:
            return summary + "；所有存活 stub 均属同一 AS，跳过跨 AS ping"

        def ping(pair):
            """从指定 stub 的真实主机容器向另一 AS 的地址发送一个 ICMP 探测。"""
            source, target = pair
            host = containers[int(source["asn"]), source["host"]]
            address = str(IPv4Interface(target["address"]).ip)
            run("docker", "exec", host, "ping", "-n", "-c", "1", "-W", "2", address)

        probes = (pair for stub in remote for pair in ((first, stub), (stub, first)))
        list(pool.map(ping, probes))
    return summary + f"，{2 * len(remote)} 个方向的 stub ping 成功"


def wait_for_convergence(data, containers, timeout, failed=None):
    """在给定时间内等待协议与转发同时满足预期，超时给出最后一次失败原因。"""
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        try:
            print(check_runtime(data, containers, failed), flush=True)
            return
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"等待 {timeout} 秒后仍未收敛：{error}") from error
            if str(error) != previous:
                print(f"等待收敛：{error}", flush=True)
                previous = str(error)
            time.sleep(2)


def direct_probe(link, asn, containers):
    """读取专网两端真实接口地址，绑定各自接口并用 TTL=1 双向检查直连。"""
    network = link["network"]
    subnet = IPv4Network(link["prefix"])
    endpoints = []
    for node in (link["left"], link["right"]):
        container = containers[asn, node]
        state = json.loads(run("docker", "exec", container, "ip", "-j", "-4",
                               "address", "show", "dev", network))
        if len(state) != 1 or "UP" not in state[0]["flags"]:
            raise RuntimeError(f"{node}/{network} 尚未启用")
        addresses = [item["local"] for item in state[0]["addr_info"]
                     if IPv4Interface(item["local"]).ip in subnet]
        if len(addresses) != 1:
            raise ValueError(f"{node}/{network} 在 {subnet} 内的地址有误：{addresses}")
        endpoints.append((container, addresses[0]))
    for source, target in (endpoints, reversed(endpoints)):
        run("docker", "exec", source[0], "ping", "-n", "-c", "1", "-W", "2", "-t", "1",
            "-I", network, target[1])
    print(f"直连验证通过 {link['left']} ↔ {link['right']}，{network}，"
          f"{endpoints[0][1]} ↔ {endpoints[1][1]}", flush=True)


def run_link_failover(data, containers, timeout):
    """单独关闭跨站平面一的接口，检验该邻接在平面二的直连，最后恢复原接口。"""
    plan = data["plan"]
    cross = [link for link in plan["links"] if link["kind"] == "inter-pop"]
    primary = next((link for link in cross if link["plane"] == 1), None)
    if primary is None or plan["plane_num"] < 2:
        raise ValueError("--link-failover 需要至少两个相邻 PoP 和两个平面")

    def sites(link):
        """返回此链路两端的无序 PoP 对，避免将其他邻接当作备份。"""
        return {plan["cores"][link[end]]["pop"] for end in ("left", "right")}

    backup = next(link for link in cross if link["plane"] == 2 and sites(link) == sites(primary))
    asn = int(data["asn"])
    container = containers[asn, primary["left"]]
    network = primary["network"]
    direct_probe(primary, asn, containers)
    direct_probe(backup, asn, containers)
    print(f"关闭平面一接口 {primary['left']}/{network}", flush=True)
    try:
        run("docker", "exec", container, "ip", "link", "set", "dev", network, "down")
        state = json.loads(run("docker", "exec", container, "ip", "-j", "link", "show",
                               "dev", network))
        if "UP" in state[0]["flags"]:
            raise RuntimeError(f"{network} 仍为 UP，链路故障注入失败")
        direct_probe(backup, asn, containers)
        wait_for_convergence(data, containers, timeout)
    finally:
        print(f"恢复平面一接口 {primary['left']}/{network}", flush=True)
        run("docker", "exec", container, "ip", "link", "set", "dev", network, "up")
    direct_probe(primary, asn, containers)
    wait_for_convergence(data, containers, timeout)


def main():
    """加载编译输出并运行检查，可选择在一次 RR 故障前后重复实测。"""
    runner_compose = (os.getenv("TEST_RUNNER_COMPOSE_FILE")
                      or os.getenv("EXAMPLE_RUNNER_COMPOSE_FILE"))
    default_compose = (Path(runner_compose) if runner_compose
                       else Path(__file__).parent / "output/docker-compose.yml")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="含 topology.json 和 docker-compose.yml 的目录")
    parser.add_argument("-p", "--project-name", help="docker compose up 使用的项目名称")
    parser.add_argument("--timeout", type=int, default=300, help="每个阶段的收敛等待上限（秒）")
    parser.add_argument("--failover", metavar="RR", nargs="?", const="", help="停止指定 RR，省略名称则选首台")
    parser.add_argument("--link-failover", action="store_true", help="断开一条平面一跨站链路并验证平面二")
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
            raise ValueError("--failover 需要至少两台已运行的 RR")
        name = args.failover or reflectors[0]
        if name not in reflectors:
            raise ValueError(f"{name} 不是该项目的 RR：{reflectors}")
        container = containers[int(data["asn"]), name]
        print(f"停止 RR {name}", flush=True)
        try:
            run("docker", "stop", "--time", "3", container)
            wait_for_convergence(data, containers, args.timeout, failed=name)
        finally:
            print(f"恢复 RR {name}", flush=True)
            run("docker", "start", container)
        wait_for_convergence(data, containers, args.timeout)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc))
