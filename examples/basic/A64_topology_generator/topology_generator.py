#!/usr/bin/env python3
"""从指定的 IX、边缘位置和客户 eBGP 会话生成 A64 的 PoP 内部拓扑。"""

from __future__ import annotations

import argparse
import json
import math
from ipaddress import IPv4Network
from pathlib import Path
import random
import sys

import yaml


EXAMPLE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EXAMPLE_DIR.parents[2]))

from seedemu.compiler import Docker, Platform  # noqa: E402
from seedemu.containerBundle import InternetMap  # noqa: E402
from seedemu.core import Emulator  # noqa: E402
from seedemu.layers import Base, Ebgp, Ibgp, Ospf, PeerRelationship, Routing  # noqa: E402
from seedemu.utilities import Makers  # noqa: E402
from utilities import TopologyGenerator  # noqa: E402


ASN = 64
DEFAULT_INTERNAL_POOL = "10.64.0.0/16"
DEFAULT_SEED = 42
# 各 IX 从 200 起依次使用下列客户数，客户 ASN 从 220 起连续分配。
CUSTOMER_COUNTS = (12, 5, 1, 1, 1, 1)
# 每项为城市名、纬度、经度。种子用于打乱分配给站点的城市顺序。
CITIES = (
    ("Shanghai", 31.2304, 121.4737),
    ("Beijing", 39.9042, 116.4074),
    ("Xian", 34.3416, 108.9398),
    ("Chengdu", 30.5728, 104.0668),
    ("Guangzhou", 23.1291, 113.2644),
    ("Hangzhou", 30.2741, 120.1551),
)


def parse_args() -> argparse.Namespace:
    """读取站点数、平面数、路由模式以及 Docker 编译参数。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=["amd", "arm"], default="amd")
    available = min(len(CUSTOMER_COUNTS), len(CITIES))
    parser.add_argument("--pops", type=int, choices=range(1, available + 1), default=available)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED,
                        help="城市随机分配和客户模拟接入位置的种子，默认 42")
    parser.add_argument("--algorithm", choices=TopologyGenerator.POP_ALGORITHMS, default="geo_des",
                        help="PoP 站间拓扑算法，默认 geo_des")
    parser.add_argument("--topology-seed", type=int, help="站间拓扑算法的随机种子")
    parser.add_argument("--planes", type=int, default=2, help="每站的平面数")
    parser.add_argument("--mpls", action="store_true", help="在 AS64 使用 FRR、OSPF 和 LDP")
    parser.add_argument("--internal-pool", default=DEFAULT_INTERNAL_POOL,
                        help="AS64 内部专网地址池，默认 10.64.0.0/16")
    parser.add_argument("--output", type=Path, default=EXAMPLE_DIR / "output")
    parser.add_argument("--override", action="store_true", help="替换先前生成的 A64 输出目录")
    return parser.parse_args()


def resolve_platform(name: str) -> Platform:
    """将命令行平台名称转换为 Docker 编译器使用的枚举值。"""
    return Platform.AMD64 if name == "amd" else Platform.ARM64


def build_emulator(pops=None, plane_num=2, mpls=False,
                   internal_pool=DEFAULT_INTERNAL_POOL, seed=DEFAULT_SEED, *,
                   algorithm="geo_des", topology_seed=None):
    """创建 IX、边缘路由器和客户 eBGP 会话，返回仿真器及内部拓扑生成器。"""
    available = min(len(CUSTOMER_COUNTS), len(CITIES))
    if pops is None:
        pops = available
    if not 1 <= pops <= available:
        raise ValueError("站点数须在客户配置和城市表的范围内")
    emu, base, ebgp = Emulator(), Base(), Ebgp()
    for layer in (base, Routing(), ebgp, Ibgp(), Ospf()):
        emu.addLayer(layer)
    transit = base.createAutonomousSystem(ASN)
    edge_router_list = []

    cities = list(CITIES)
    random.Random(seed).shuffle(cities)
    next_asn = 220
    for ix, (customer_count, location) in enumerate(zip(CUSTOMER_COUNTS[:pops], cities), 200):
        city, lat, lon = location
        base.createInternetExchange(ix, create_rs=False)
        edge = transit.createRouter(f"edge{ix}").joinNetwork(f"ix{ix}")
        edge.setGeo(lat, lon, city)
        edge.setLabel("geo.lat", f"{lat:.6f}")
        edge.setLabel("geo.lon", f"{lon:.6f}")
        edge.setLabel("geo.city", city)
        edge_router_list.append((edge, ix))

        customer_asns = range(next_asn, next_asn + customer_count)
        # 配置表仅有一座城市时，保留 180 公里的最大模拟半径。
        nearest = min(
            (TopologyGenerator.distance_km((lat, lon), (other_lat, other_lon))
             for other_city, other_lat, other_lon in CITIES if other_city != city),
            default=math.inf,
        )
        outer_km = min(180.0, nearest / 3)
        inner_km = min(30.0, outer_km)
        pop_lat, pop_lon = map(math.radians, (lat, lon))
        for sector, asn in enumerate(customer_asns):
            Makers.makeStubAsWithHosts(emu, base, asn, ix, 1)
            ebgp.addPrivatePeering(ix, ASN, asn, PeerRelationship.Provider)
            stub = base.getAutonomousSystem(asn)
            rng = random.Random(f"a64:{seed}:{asn}")
            angular_distance = rng.uniform(inner_km, outer_km) / 6371.0088
            bearing = math.tau * (sector + rng.uniform(0.1, 0.9)) / customer_count
            # 球面正算：输入 PoP 的纬度、经度、初始方位角和角距离。
            sin_arc, cos_arc = math.sin(angular_distance), math.cos(angular_distance)
            dest_lat = math.asin(math.sin(pop_lat) * cos_arc
                                 + math.cos(pop_lat) * sin_arc * math.cos(bearing))
            dest_lon = pop_lon + math.atan2(
                math.sin(bearing) * sin_arc * math.cos(pop_lat),
                cos_arc - math.sin(pop_lat) * math.sin(dest_lat),
            )
            client_lat = round(math.degrees(dest_lat), 6)
            client_lon = round((math.degrees(dest_lon) + 180) % 360 - 180, 6)
            for node in (stub.getRouter("router0"), stub.getHost("host_0")):
                node.setGeo(client_lat, client_lon, f"{city} 接入区 AS{asn}")
                node.setLabel("geo.lat", f"{client_lat:.6f}")
                node.setLabel("geo.lon", f"{client_lon:.6f}")
                node.setLabel("geo.city", city)
                node.setLabel("geo.anchor_ix", str(ix))
                node.setLabel("geo.source", "simulated-customer-location")
        next_asn += customer_count

    builder = TopologyGenerator(emu)
    builder.topology_generate(ASN, mpls_label=mpls, plane_num=plane_num,
                              edge_list=edge_router_list, internal_pool=internal_pool,
                              algorithm=algorithm, seed=topology_seed)
    return emu, builder


def run(pops=None, plane_num=2, mpls=False,
        internal_pool=DEFAULT_INTERNAL_POOL, seed=DEFAULT_SEED, output=None,
        platform=Platform.AMD64, override=False, *, algorithm="geo_des", topology_seed=None):
    """渲染拓扑，编译带 InternetMap 的 Compose 场景，导出实际网络与路由会话。"""
    output_dir = Path(output or EXAMPLE_DIR / "output").resolve()
    if output_dir.exists() and not output_dir.is_dir():
        raise ValueError(f"输出路径不是目录：{output_dir}")
    if output_dir.exists() and any(output_dir.iterdir()):
        marker = output_dir / "topology.json"
        if not (override and marker.is_file()
                and json.loads(marker.read_text()).get("example") == "A64"):
            raise ValueError(f"输出目录已使用：{output_dir}。请指定空目录，或用 --override 替换 A64 输出")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    emu, builder = build_emulator(pops=pops, plane_num=plane_num,
                                  mpls=mpls, internal_pool=internal_pool, seed=seed,
                                  algorithm=algorithm, topology_seed=topology_seed)
    emu.render()
    base = emu.getLayer("Base")
    transit = base.getAutonomousSystem(ASN)
    plan = builder.get_plan(ASN)

    # 与 A00 相同，直接注册标准 InternetMap。管理网避开 AS 已用地址。
    docker = Docker(platform=platform)
    bundle = InternetMap(emu, ".a64.map.seed")
    bundle.setPorts([8081, 8082, 8083])
    occupied = {net.getPrefix() for (_, kind, _), net in emu.getRegistry().getAll().items()
                if kind == "net"}
    occupied.add(IPv4Network(internal_pool))
    subnet = next((net for block in ("172.30.64.0/18", "192.168.64.0/18")
                   for net in IPv4Network(block).subnets(new_prefix=24)
                   if not any(net.overlaps(other) for other in occupied)), None)
    if subnet is None:
        raise ValueError("地图管理网缺少可用的 /24")
    map_addresses = [str(subnet[i]) for i in range(10, 14)]
    bundle.addExternalNetwork("a64_map", str(subnet), map_addresses, str(subnet[1]))
    preload = "/opt/a64/map_project_scope.cjs"
    map_backend = bundle.getContainer("emulator_api_server")
    map_backend.setFile(preload, (EXAMPLE_DIR / "map_project_scope.cjs").read_text())
    docker.addContainerBundle(bundle)
    emu.compile(docker, str(output_dir), override=output_dir.exists())

    # 在标准 Compose 上保留本实验的本机端口、项目过滤、抓包卷与 IX 坐标。
    compose_path = output_dir / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text())
    compose["name"] = "a64pop"
    compose.setdefault("volumes", {})["map_captures"] = {}
    services = compose["services"]
    services["emulator_api_server.a64.map.seed"]["environment"].update(
        A64_MAP_PROJECT="${COMPOSE_PROJECT_NAME}", NODE_OPTIONS=f"--require={preload}")
    for name, port in (("internetmap_toplogy", 8082), ("internetmap_geo", 8083)):
        services[name + ".a64.map.seed"]["ports"] = [f"127.0.0.1:{port}:80"]
    observer = services["traffic_observer.a64.map.seed"]
    observer["volumes"] = ["map_captures:/data/pcap" if volume.endswith(":/data/pcap") else volume
                           for volume in observer["volumes"]]
    for pop in plan["pops"].values():
        for ix in pop["ix_ids"]:
            labels = compose["networks"][f"net_ix_ix{ix}"]["labels"]
            for key in ("lat", "lon"):
                labels[f"org.seedsecuritylabs.seedemu.meta.geo.{key}"] = f"{pop[key]:.6f}"
    # 让 Compose 在构建节点镜像前构建 SEED 生成的基础镜像。
    for service in services.values():
        context = service.get("build")
        bases = [dep for dep in service.get("depends_on", []) if dep == services[dep].get("image")]
        if isinstance(context, str) and bases:
            service["build"] = {
                "context": context,
                "additional_contexts": {dep: f"service:{dep}" for dep in bases},
            }
    compose_path.write_text(
        yaml.safe_dump(compose, sort_keys=False, allow_unicode=True), encoding="utf-8")

    # 输出规划与渲染后的真实 IX 接口地址，供 test_runtime.py 核对容器会话。
    report = builder.get_routing_report(ASN)
    sites, stubs, neighbors = [], [], {}
    by_ix = {ix: [] for pop in plan["pops"].values() for ix in pop["ix_ids"]}
    for ix, provider, customer in sorted(emu.getLayer("Ebgp").getPrivatePeerings()):
        if provider == ASN:
            by_ix[ix].append(customer)
    for pop_id, pop in sorted(plan["pops"].items(), key=lambda item: item[1]["ix_ids"]):
        ix, = pop["ix_ids"]
        edge, = pop["edges"]
        customers = by_ix[ix]
        sites.append(dict(ix=ix, city=pop["label"], lat=pop["lat"], lon=pop["lon"], edge=edge,
                          stub_asns=customers, pop_id=pop_id,
                          expected_peer_count=CUSTOMER_COUNTS[ix - 200],
                          actual_peer_count=len(customers)))
        lan = base.getInternetExchange(ix).getPeeringLan()
        neighbors[edge] = []
        for customer in customers:
            stub = base.getAutonomousSystem(customer)
            interfaces = stub.getRouter("router0").getInterfaces()
            address = next(iface.getAddress() for iface in interfaces if iface.getNet() is lan)
            neighbors[edge].append(dict(ix=ix, peer_asn=customer, peer_address=str(address)))
            host = stub.getHost("host_0")
            lat, lon, _ = host.getGeo()
            stubs.append(dict(
                asn=customer, ix=ix, host=host.getName(), lat=lat, lon=lon,
                location_source=host.getLabel()["geo.source"],
                address=str(host.getInterfaces()[0].getAddress()),
            ))
    routers = [transit.getRouter(name) for name in transit.getRouters()]
    data = dict(example="A64", asn=ASN, seed=seed, plan=plan, sites=sites, stubs=stubs,
                routing=report,
                mpls=transit.getCoreForwarding() == "mpls", ebgp_neighbors=neighbors,
                networks=sorted(transit.getNetworks()),
                backends={r.getName(): r.getRoutingBackend() for r in routers},
                loopbacks={r.getName(): str(r.getLoopbackAddress()) for r in routers})
    (output_dir / "topology.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = [f"AS{ASN} · {len(sites)} 个 PoP · {plane_num} 个平面",
               f"站间拓扑算法 {plan['algorithm']}",
               f"PoP 邻接 {len(plan['pop_links'])} 条，生成设备链路 {len(plan['links'])} 条",
               f"iBGP: {report['mode']}，RR: {', '.join(report['reflectors']) or '无'}"]
    if plan["seed"] is not None:
        summary.append(f"拓扑种子 {plan['seed']}")
    if "core_neighbor_cut" in plan:
        cut = plan["core_neighbor_cut"]
        if cut:
            summary.append(f"Core/Local 分界：首个两倍落差 {cut['upper']} → {cut['lower']}，"
                           f"邻居数不少于 {cut['upper']} 的站点为 Core")
        else:
            summary.append("Core/Local 分界：无两倍落差，所有站点均为 Core")
    summary.append(f"城市分配种子 {seed}，{len(stubs)} 个客户 AS，客户接入位置为模拟值")
    ix_by_pop = {site["pop_id"]: f"IX{site['ix']}" for site in sites}
    opening_costs = plan.get("site_opening_costs_km", {})
    for site in sites:
        pop = plan["pops"][site["pop_id"]]
        role = pop["role"] + (" + aggregation" if pop["aggregation"] else "")
        summary.append(f"IX{site['ix']} {site['city']} ({site['lat']}, {site['lon']})"
                       f" · {role} · eBGP={pop['peer_count']} · edge={site['edge']}"
                       f" · 平面核心={','.join(pop['cores'])}")
        if site["pop_id"] in opening_costs:
            summary.append(f"  DS3 汇聚开设代价 {opening_costs[site['pop_id']]:.2f} km")
        if pop["aggregation_pop"] and pop["aggregation_pop"] != site["pop_id"]:
            summary.append(f"  接入汇聚 {ix_by_pop[pop['aggregation_pop']]}")
        if pop["core_uplinks"]:
            summary.append("  汇聚上联 " + ", ".join(ix_by_pop[p] for p in pop["core_uplinks"]))
    for link in plan["pop_links"]:
        adjacency = f"  {ix_by_pop[link['left']]} ↔ {ix_by_pop[link['right']]}"
        if link.get("reasons"):
            adjacency += f" ({', '.join(link['reasons'])})"
        summary.append(adjacency)
    (output_dir / "topology.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print("启动 Compose 后访问拓扑图 http://127.0.0.1:8082 和地理图 http://127.0.0.1:8083")


def main() -> int:
    """从命令行启动本例，配置有误时给出原因并返回非零退出码。"""
    args = parse_args()
    try:
        run(pops=args.pops, plane_num=args.planes, mpls=args.mpls,
            internal_pool=args.internal_pool, seed=args.seed, output=args.output,
            algorithm=args.algorithm, topology_seed=args.topology_seed,
            platform=resolve_platform(args.platform), override=args.override)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
