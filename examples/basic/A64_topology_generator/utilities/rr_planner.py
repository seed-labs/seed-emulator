"""在生成物理拓扑时确定 AS 的转发方式及 iBGP 意图，交给 SEED 原生路由层渲染。"""

from dataclasses import dataclass
from math import inf
from random import Random

from seedemu.layers import Mpls

from .pop_topology import distance_km


@dataclass
class RoutingPlan:
    """保存每个 AS 的物理计划、生成参数、路由模式和自动选出的 RR 名单。"""

    physical_plan: dict
    options: tuple
    mode: str
    mpls: bool
    reflectors: tuple[str, ...]
    participants: set[str]


def get_routing_plan(emu, asn):
    """从 Base 读取该 AS 的生成记录，首次生成时返回 None。"""
    return emu.getLayer("Base").getAttribute(f"a64.plan.{asn}")


def plan_routing(emu, asys, physical_plan, *, options, mpls_label):
    """优先沿用已有策略，否则按 PoP 数选择全互联或双 RR，提前校验 MPLS 和站点条件。"""
    asn = asys.getAsn()
    layers = {layer.getName(): layer for layer in emu.getLayers()}
    for name in ("Routing", "Ospf", "Ibgp"):
        if name not in layers:
            raise ValueError(f"请在生成 AS{asn} 拓扑前登记 {name} 层")
    existing = [asys.getRouter(name) for name in asys.getRouters()]
    mode = asys.getIbgpMode()
    has_rr = any(r.isRouteReflector() or r.getBgpClusterId() is not None for r in existing)
    reflectors = ()
    if asn in layers["Ibgp"].getMaskedAsns() or mode == "disabled":
        mode = "disabled"
    elif has_rr:
        if asys.hasIbgpMode() and mode == "full-mesh":
            raise ValueError(f"AS{asn} 同时显式配置了 full-mesh 和 RR")
        mode = "route-reflector"
    elif not asys.hasIbgpMode() and len(physical_plan["pops"]) >= 4:
        if asys.getBgpScope() == "edge-only":
            raise ValueError(f"AS{asn} 的 edge-only 参与范围排除了担任双 RR 的站内核心")
        mode = "route-reflector"
        # 先按 IX 排序，再从汇聚站中选址；本地随机种子使结果可复现。
        sites = sorted((site for site in physical_plan["pops"].values() if site["aggregation"]),
                       key=lambda site: min(site["ix_ids"]))
        if not sites:
            raise ValueError(f"AS{asn} 缺少可承担双 RR 的汇聚站")
        if len(sites) == 1:
            cores = sites[0]["cores"]
            if len(cores) < 2:
                raise ValueError(f"AS{asn} 只有一个汇聚站，双 RR 需要该站至少两个平面")
            reflectors = (cores[0], cores[1])
        else:
            if len(sites) > 2:
                indices = sorted(Random(42).sample(range(len(sites)), 2))
                sites = [sites[i] for i in indices]
            first, second = sites
            second_plane = 1 if len(second["cores"]) > 1 else 0
            reflectors = (first["cores"][0], second["cores"][second_plane])

    # Base 在 render 时才标记边界设备；先用已声明的 IX/XC 和角色确定参与范围。
    edge_names = physical_plan["edge_inputs"]
    participants = set()
    if mode != "disabled":
        all_routers = asys.getBgpScope() == "all-routers"
        participants = {r.getName() for r in existing if not r.isControlPlaneDisabled("ibgp")
                        and (all_routers or r.getName() in edge_names or r.getBgpRole() == "edge"
                             or r.isBorderRouter() or r.getCrossConnects())}
        if all_routers:
            participants.update(physical_plan["cores"])

    layer = layers.get("Mpls")
    mpls = mpls_label or asys.getCoreForwarding() == "mpls" or (
        layer is not None and asn in layer.getEnabled())
    if mpls:
        if mode == "full-mesh":
            mpls_edges = set(edge_names)
            if layer is not None:
                mpls_edges.update(n for a, n in layer.getEdges() if a == asn)
            excluded = mpls_edges - participants
            if excluded:
                raise ValueError(f"AS{asn} 的 MPLS 边缘设备不在 iBGP 参与范围：{sorted(excluded)}")
        for r in existing:
            if r.getRoutingBackend() == "bird" and (
                    any(f.get()[0].startswith("/etc/bird/") and f.get()[1] for f in r.getFiles())
                    or any(path.startswith("/etc/bird/") for path in r.getImportedFiles())):
                raise ValueError(f"AS{asn}/{r.getName()} 已有专用 BIRD 配置，无法自动切换到 FRR")
    return RoutingPlan(physical_plan, options, mode, mpls, reflectors, participants)


def apply_routing(emu, asys, spec):
    """设置转发模式、标记选定 RR，并将计划保存到 Base；会话由 SEED 在 render 时生成。"""
    asn = asys.getAsn()
    routers = [asys.getRouter(n) for n in asys.getRouters()]
    asys.setIbgpMode(spec.mode)
    if spec.mpls:
        if "Mpls" not in {layer.getName() for layer in emu.getLayers()}:
            emu.addLayer(Mpls())
        layer = emu.getLayer("Mpls")
        asys.setCoreForwarding("mpls")
        for r in routers:
            r.setRoutingBackend("frr")
            if spec.mode == "full-mesh" and r.getName() in spec.participants:
                layer.markAsEdge(asn, r.getName())

    for name in spec.reflectors:
        asys.getRouter(name).makeRouteReflector()
    if (spec.mode == "route-reflector" and not spec.reflectors
            and asys.getBgpScope() == "all-routers"):
        # 既有单簇由 SEED 自动补成员。已有多簇时，将新增核心分给最近的已有 RR。
        existing_rrs = [r for r in routers if r.isRouteReflector() and r.getBgpClusterId()]
        if len({r.getBgpClusterId() for r in existing_rrs}) > 1:
            for name in spec.physical_plan["cores"]:
                router = asys.getRouter(name)
                geo = router.getGeo()
                nearest = min(existing_rrs, key=lambda r: (
                    distance_km(geo, r.getGeo()) if geo and r.getGeo() else inf,
                    r.getBgpClusterId(), r.getName()))
                router.joinBgpCluster(nearest.getBgpClusterId())
    emu.getLayer("Base").setAttribute(f"a64.plan.{asn}", spec)
