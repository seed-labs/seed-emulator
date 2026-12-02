#!/usr/bin/env python3
"""保留 B00 的对外 BGP 关系，按 IX 位置为五个 transit AS 生成内部拓扑。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from seedemu.compiler import Docker, Platform  # noqa: E402
from seedemu.containerBundle import InternetMap  # noqa: E402
from seedemu.core import Emulator, OptionMode, OptionRegistry  # noqa: E402
from seedemu.layers import Base, Ebgp, Ibgp, Ospf, PeerRelationship, Routing  # noqa: E402
from seedemu.utilities import Makers  # noqa: E402
from utilities import POP_ALGORITHMS, TopologyGenerator  # noqa: E402


# IX 锚点依次为纬度、经度、城市名。
IX_LOCATIONS = {
    100: (30.5728, 104.0668, "Chengdu"),
    101: (39.9042, 116.4074, "Beijing"),
    102: (34.3416, 108.9398, "Xian"),
    103: (23.1291, 113.2644, "Guangzhou"),
    104: (31.2304, 121.4737, "Shanghai"),
    105: (30.2741, 120.1551, "Hangzhou"),
}
DEFAULT_OUTPUT = SCRIPT_DIR / "output-mini-internet"


def parse_args() -> argparse.Namespace:
    """读取原 B00 运行参数，以及 transit AS 的 MPLS 和平面数选项。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("legacy_platform", nargs="?", choices=["amd", "arm"])
    parser.add_argument("--platform", choices=["amd", "arm"])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--dumpfile")
    parser.add_argument("--hosts-per-as", type=int, default=2)
    parser.add_argument("--mpls", action="store_true", help="在五个 transit AS 内启用 MPLS")
    parser.add_argument("--planes", type=int, default=2, help="每个 PoP 的平面数，默认 2")
    parser.add_argument("--algorithm", choices=POP_ALGORITHMS, default="geo_des",
                        help="五个 transit AS 使用的 PoP 站间拓扑算法，默认 geo_des")
    parser.add_argument("--topology-seed", type=int, help="各 transit AS 站间拓扑算法的随机种子")
    parser.add_argument("--override", dest="override", action="store_true", default=True)
    parser.add_argument("--no-override", dest="override", action="store_false")
    parser.add_argument("--skip-render", dest="render", action="store_false", default=True,
                        help="仅生成物理计划；可配合 --dumpfile 导出未渲染的仿真器")
    args = parser.parse_args()
    args.platform = args.platform or args.legacy_platform or "amd"
    return args


def resolve_platform(name: str) -> Platform:
    """将平台参数转换为 Docker 编译器所需的枚举值。"""
    return Platform.AMD64 if name == "amd" else Platform.ARM64


def build_emulator(hosts_per_as=2, *, mpls=False, plane_num=2, algorithm="geo_des",
                   topology_seed=None) -> Emulator:
    """创建六个 IX，在外部会话登记完成后生成五个 transit AS 的内部拓扑。"""
    emu = Emulator()
    ebgp = Ebgp()
    base = Base()

    for ix, (lat, lon, city) in IX_LOCATIONS.items():
        exchange = base.createInternetExchange(ix)
        exchange.getPeeringLan().setDisplayName(f"{city}-IX{ix}")
        server = exchange.getRouteServerNode()
        server.setGeo(lat, lon, city)
        server.setLabel("geo.lat", f"{lat:.6f}")
        server.setLabel("geo.lon", f"{lon:.6f}")
        server.setLabel("geo.city", city)
        server.setLabel("geo.anchor_ix", str(ix))
        server.setLabel("geo.anchor_lat", f"{lat:.6f}")
        server.setLabel("geo.anchor_lon", f"{lon:.6f}")

    # 此时只创建 IX 边缘路由器，内部链路留到 eBGP 关系声明后生成。
    transit_exchanges = {
        2: [100, 101, 102, 105],
        3: [100, 103, 104, 105],
        4: [100, 102, 104],
        11: [102, 105],
        12: [101, 104],
    }
    transit_edges = {}
    for asn, exchanges in transit_exchanges.items():
        transit = Makers.makeTransitAs(base, asn, exchanges, [])
        transit_edges[asn] = [(transit.getRouter(f"r{ix}"), ix) for ix in exchanges]

    # B00 的十二个 stub AS 仍然接入原先的 IX。
    Makers.makeStubAsWithHosts(emu, base, 150, 100, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 151, 100, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 152, 101, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 153, 101, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 154, 102, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 160, 103, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 161, 103, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 162, 103, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 163, 104, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 164, 104, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 170, 105, hosts_per_as)
    Makers.makeStubAsWithHosts(emu, base, 171, 105, hosts_per_as)

    # B00 的额外主机使用固定地址和两个运行时内核配置。
    as154 = base.getAutonomousSystem(154)
    new_host = as154.createHost("host_new").joinNetwork("net0", address="10.154.0.129")
    o = OptionRegistry().sysctl_netipv4_conf_rp_filter(
        {"all": False, "default": False, "net0": False},
        mode=OptionMode.RUN_TIME,
    )
    new_host.setOption(o)

    o = OptionRegistry().sysctl_netipv4_udp_rmem_min(5000, mode=OptionMode.RUN_TIME)
    new_host.setOption(o)

    # B00 的路由服务器会话。
    ebgp.addRsPeers(100, [2, 3, 4])
    ebgp.addRsPeers(102, [2, 4])
    ebgp.addRsPeers(104, [3, 4])
    ebgp.addRsPeers(105, [2, 3])

    # B00 的私有提供商与客户会话。
    ebgp.addPrivatePeerings(100, [2], [150, 151], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(100, [3], [150], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(101, [2], [12], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(101, [12], [152, 153], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(102, [2, 4], [11, 154], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(102, [11], [154], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(103, [3], [160, 161, 162], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(104, [3, 4], [12], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(104, [4], [163], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(104, [12], [164], PeerRelationship.Provider)

    ebgp.addPrivatePeerings(105, [3], [11, 170], PeerRelationship.Provider)
    ebgp.addPrivatePeerings(105, [11], [171], PeerRelationship.Provider)

    emu.addLayer(base)
    emu.addLayer(Routing())
    emu.addLayer(ebgp)
    emu.addLayer(Ibgp())
    emu.addLayer(Ospf())
    topologyGenerator = TopologyGenerator(emu)
    for asn, edge_list in transit_edges.items():
        topologyGenerator.topology_generate(
            asn=asn, mpls_label=mpls, plane_num=plane_num, edge_list=edge_list,
            algorithm=algorithm, seed=topology_seed,
        )
    return emu


def run(
    dumpfile=None,
    hosts_per_as=2,
    output=None,
    platform=Platform.AMD64,
    override=True,
    render=True,
    *,
    mpls=False,
    plane_num=2,
    algorithm="geo_des",
    topology_seed=None,
):
    """导出可复用的仿真器，或渲染并编译带标准 InternetMap 的 Docker 场景。"""
    emu = build_emulator(hosts_per_as, mpls=mpls, plane_num=plane_num,
                         algorithm=algorithm, topology_seed=topology_seed)
    if dumpfile is not None:
        emu.dump(dumpfile)
        return

    if not render:
        print(f"已使用 {algorithm} 生成五个 transit AS 的物理拓扑。")
        return
    emu.render()

    docker = Docker(platform=platform)
    # 标准 InternetMap 依次使用采集、拓扑图和地理图端口。
    internet_map_bundle = InternetMap(emu, ".map.seed")
    internet_map_bundle.setPorts([8081, 8082, 8083])
    docker.addContainerBundle(internet_map_bundle)
    output_dir = Path(output or DEFAULT_OUTPUT).resolve()
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    emu.compile(docker, str(output_dir), override=override)

    # depends_on 管理启动顺序，additional_contexts 告诉 Compose 先构建节点所用的基础镜像。
    compose_path = output_dir / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    for service in services.values():
        bases = {dep: f"service:{dep}" for dep in service.get("depends_on", [])
                 if services[dep].get("image") == dep}
        if bases and isinstance(service.get("build"), str):
            service["build"] = {"context": service["build"], "additional_contexts": bases}
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def main() -> int:
    """按命令行参数创建地理位置固定的 mini Internet 拓扑。"""
    args = parse_args()
    run(
        dumpfile=args.dumpfile,
        hosts_per_as=args.hosts_per_as,
        output=args.output,
        platform=resolve_platform(args.platform),
        override=args.override,
        render=args.render,
        mpls=args.mpls,
        plane_num=args.planes,
        algorithm=args.algorithm,
        topology_seed=args.topology_seed,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
