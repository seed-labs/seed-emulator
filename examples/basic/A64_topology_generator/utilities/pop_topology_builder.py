from collections import defaultdict
from collections.abc import Iterable
from copy import deepcopy
from ipaddress import IPv4Network, ip_network
from itertools import count

from seedemu.core import AutonomousSystem, Router
from seedemu.layers._bgp_metadata import get_bgp_sessions

from .pop_topology import _site_location, topologyGenerator
from .rr_planner import apply_routing, get_routing_plan, plan_routing


def _resolve_attachments(base, system, entries):
    """按设备身份和 IX 登记解析输入清单，保留同一设备的多 IX 接入。"""
    routers = {name: system.getRouter(name) for name in system.getRouters()}
    exchanges = set(base.getInternetExchangeIds())
    attachments = defaultdict(set)
    for entry in entries:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise ValueError("边缘接入项应为 (router 或 router_name, ix_id)")
        router, ix = entry
        if not isinstance(router, str) and not hasattr(router, "getName"):
            raise ValueError("接入清单的第一项须为路由器对象或名称")
        name = router if isinstance(router, str) else router.getName()
        if name not in routers or (not isinstance(router, str) and routers[name] is not router):
            raise ValueError(f"{name} 不是 AS{system.getAsn()} 的路由器")
        if type(ix) is not int or ix not in exchanges:
            raise ValueError(f"路由器 {name} 引用了未登记的 IX {ix}")
        if f"ix{ix}" in system.getNetworks():
            raise ValueError(f"AS{system.getAsn()} 本地网络 ix{ix} 遮蔽了同名 IX")
        attachments[name].add(ix)
    return attachments


def _ix_location(base, locations, ix):
    """优先读取显式站点表，读取所记录的真实 IX 锚点。"""
    if ix in locations:
        return locations[ix]
    server = base.getInternetExchange(ix).getRouteServerNode()
    if server is not None:
        labels = server.getLabel()
        if "geo.anchor_lat" in labels and "geo.anchor_lon" in labels:
            return (labels["geo.anchor_lat"], labels["geo.anchor_lon"],
                    labels.get("geo.city", ""))
    return None


def _edge_location(base, router, ix_ids, locations, previous_edge):
    """优先读取设备地理位置，或采用唯一且无冲突的 IX 锚点。"""
    geo = router.getGeo()
    # 重复调用时，第一次从 IX 复制来的坐标仍由 IX 锚点决定。
    if previous_edge and previous_edge["source"] == "ix-anchor":
        if geo == (previous_edge["lat"], previous_edge["lon"], previous_edge["label"]):
            geo = None
    if geo is not None:
        return (*_site_location(*geo[:2]), geo[2], "router")
    anchors = {}
    for ix in sorted(ix_ids):
        anchor = _ix_location(base, locations, ix)
        if anchor is None:
            continue
        if len(anchor) not in (2, 3):
            raise ValueError(f"IX{ix} 锚点应为 (lat, lon[, label])")
        point = _site_location(*anchor[:2])
        anchors.setdefault(point, anchor[2] if len(anchor) == 3 else "")
    if len(anchors) != 1:
        raise ValueError(f"AS{router.getAsn()}/{router.getName()} 的 IX {sorted(ix_ids)} "
                         "缺少唯一地理锚点，请在设备上 setGeo()")
    (point, label), = anchors.items()
    return (*point, label, "ix-anchor")


def _peer_counts(base, ebgp, system, attachments):
    """按 Ebgp 的端点选择顺序，对实际声明的私有、RS、XC 会话计数。"""
    asn = system.getAsn()
    sessions = defaultdict(set)
    candidates = defaultdict(list)
    for name in system.getRouters():
        for ix in attachments.get(name, ()):
            candidates[ix].append(name)

    def endpoint(ix, name):
        """未显式指定端点时，与 Ebgp 一样选择注册顺序最早的接入路由器。"""
        if name is None and candidates[ix]:
            return candidates[ix][0]
        if name not in candidates[ix]:
            raise ValueError(f"AS{asn} 的 IX{ix} 会话端点 {name!r} 不在接入清单中")
        return name

    explicit = ebgp.getPrivatePeeringRouters()
    for key in ebgp.getPrivatePeerings():
        ix, a, b = key
        if asn in (a, b):
            side = 0 if asn == a else 1
            local = endpoint(ix, explicit.get(key, (None, None))[side])
            sessions[local].add(("private", ix, b if side == 0 else a))
    explicit_rs = ebgp.getRsPeerRouters()
    for ix, member in ebgp.getRsPeers():
        if member == asn:
            local = endpoint(ix, explicit_rs.get((ix, asn)))
            sessions[local].add(("rs", ix))

    for a, b in ebgp.getCrossConnectPeerings():
        if asn not in (a, b):
            continue
        sys_a, sys_b = base.getAutonomousSystem(a), base.getAutonomousSystem(b)
        matches = ((name, peer) for name in sys_a.getRouters()
                   for peer, peer_asn in sys_a.getRouter(name).getCrossConnects()
                   if peer_asn == b and peer in sys_b.getRouters()
                   and (name, a) in sys_b.getRouter(peer).getCrossConnects())
        pair = next(matches, None)
        if pair is None:
            raise ValueError(f"AS{a} 与 AS{b} 声明的 XC 会话缺少匹配的两端")
        local = pair[0] if asn == a else pair[1]
        if local in attachments:
            sessions[local].add(("xc", a, b, pair))
    return {name: len(sessions[name]) for name in attachments}


def _reserved_prefixes(emu, base):
    """收集各 AS、IX、专线、服务网络及 Routing 实际使用的环回地址池。"""
    occupied = {emu.getServiceNetwork().getPrefix(), emu.getLayer("Routing")._loopback_assigner}
    for ix in base.getInternetExchangeIds():
        occupied.add(base.getInternetExchange(ix).getPeeringLan().getPrefix())
    for asn in base.getAsns():
        system = base.getAutonomousSystem(asn)
        occupied.update(system.getNetwork(name).getPrefix() for name in system.getNetworks())
        for name in system.getRouters():
            router = system.getRouter(name)
            if router.getLoopbackAddress():
                occupied.add(ip_network(str(router.getLoopbackAddress()), strict=False))
            occupied.update(info[0].network for info in router.getCrossConnects().values())
        for name in system.getHosts():
            host = system.getHost(name)
            occupied.update(info[0].network for info in host.getCrossConnects().values())
    return occupied


def _allocate_links(plan, existing_names, occupied, pool):
    """一次性规划短网络名和不相交的 /24，地址不足时在创建对象前报错。"""
    if pool.prefixlen > 24:
        raise ValueError(f"{pool} 不能提供 /24 内部链路")
    subnets = pool.subnets(new_prefix=24)
    if pool.prefixlen <= 16:
        # 完整 /16 或更宽的池保留首个 /24；显式小池的所有 /24 均可使用。
        next(subnets)
    prefixes = (subnet for subnet in subnets
                if not any(subnet.overlaps(other) for other in occupied))
    names = (f"pnet{i}" for i in count(1) if f"pnet{i}" not in existing_names)
    for link in plan["links"]:
        prefix = next(prefixes, None)
        if prefix is None:
            raise ValueError(f"{pool} 中可用 /24 不足，需容纳 {len(plan['links'])} 条内部链路")
        link.update(network=next(names), prefix=str(prefix))


def _apply_plan(system, plan, mpls):
    """在已有 AS 上创建计划中的平面核心与专网，登记站点坐标和设备角色。"""
    edges = plan["edge_inputs"]
    for name in plan["cores"]:
        system.createRouter(name, routingBackend="frr" if mpls else "bird")
    for site_id, site in plan["pops"].items():
        for name in site["edges"] + site["cores"]:
            router = system.getRouter(name)
            router.setGeo(site["lat"], site["lon"], site["label"])
            labels = {"geo.lat": f"{site['lat']:.6f}", "geo.lon": f"{site['lon']:.6f}",
                      "topology.pop": site_id, "topology.pop_role": site["role"],
                      "topology.aggregation": str(site["aggregation"]).lower(),
                      "topology.role": "edge" if name in edges else "core"}
            if site["label"]:
                labels["geo.label"] = site["label"]
            if "geo.source" not in router.getLabel():
                labels["geo.source"] = edges[name]["source"] if name in edges else "pop"
            if name in plan["cores"]:
                labels["topology.plane"] = str(plan["cores"][name]["plane"])
            for key, value in labels.items():
                router.setLabel(key, value)
    for link in plan["links"]:
        system.createNetwork(link["network"], prefix=link["prefix"])
        system.getRouter(link["left"]).joinNetwork(link["network"])
        system.getRouter(link["right"]).joinNetwork(link["network"])


class TopologyGenerator:
    """根据已有的 IX 边缘设备和 eBGP 会话，为各 AS 生成内部拓扑。"""

    def __init__(self, emu, *, ix_locations=None, internal_pool=None):
        """绑定仿真器、可选 IX 坐标表和默认内部地址池。"""
        self.emu = emu
        self.ix_locations = dict(ix_locations or {})
        self.internal_pool = None if internal_pool is None else IPv4Network(internal_pool)

    def get_plan(self, asn):
        """返回已应用的计划副本，包括每条专线的实际网络名和网段。"""
        state = get_routing_plan(self.emu, asn)
        if state is None:
            raise KeyError(f"AS{asn} 尚未生成")
        return deepcopy(state.physical_plan)

    def get_routing_report(self, asn):
        """读取该 AS 的 iBGP 模式和 RR，渲染后从 SEED 生成的会话中取得邻居。"""
        state = get_routing_plan(self.emu, asn)
        if state is None:
            raise KeyError(f"AS{asn} 尚未生成")
        system = self.emu.getLayer("Base").getAutonomousSystem(asn)
        participants = sorted(state.participants)
        if self.emu.rendered() and state.mode != "disabled":
            participants = sorted(n for n in system.getIbgpParticipants()
                                  if not system.getRouter(n).isControlPlaneDisabled("ibgp"))
        routers = {n: system.getRouter(n) for n in participants}
        peers = {}
        if self.emu.rendered():
            by_address = {str(r.getLoopbackAddress()): n for n, r in routers.items()}
            for name, router in routers.items():
                peers[name] = sorted(by_address[s["peer_address"]] for s in get_bgp_sessions(router)
                                     if s["kind"] == "ibgp" and s["peer_address"] in by_address)
        return {"mode": state.mode, "mpls": state.mpls, "participants": participants,
                "reflectors": [n for n, r in routers.items() if r.isRouteReflector()],
                "peers": peers}

    def _collect_snapshot(self, base, system, attachments, previous):
        """提取地理位置、已声明的 eBGP 邻居数和占用名称，供纯物理算法读取。"""
        counts = _peer_counts(base, self.emu.getLayer("Ebgp"), system, attachments)
        edges = {}
        previous_edges = previous.physical_plan["edge_inputs"] if previous else {}
        for name, ix_ids in attachments.items():
            lat, lon, label, source = _edge_location(
                base, system.getRouter(name), ix_ids, self.ix_locations, previous_edges.get(name))
            edges[name] = dict(lat=lat, lon=lon, label=label, source=source,
                               peer_count=counts[name], ix_ids=sorted(ix_ids))

        generated = set(previous.physical_plan["cores"]) if previous else set()
        original_routers = set(system.getRouters()) - generated
        positions = []
        for name in sorted(original_routers - edges.keys()):
            location = system.getRouter(name).getGeo()
            if location is not None:
                positions.append(tuple(location[:2]))
        return {"edges": edges, "internal_locations": positions,
                "reserved_names": original_routers | set(system.getHosts())}

    def topology_generate(self, asn: int, mpls_label: bool = False, plane_num: int = 2,
                          edge_list: Iterable[tuple[Router | str, int]] | None = None, *,
                          internal_pool=None, algorithm: str = "geo_des",
                          seed: int | None = None) -> AutonomousSystem:
        """根据已登记的 eBGP 会话生成 AS 内部拓扑，并在首次渲染前配置路由。

        场景先创建 IX 边缘路由器并声明 eBGP 关系，再通过 TopologyGenerator.__init__
        绑定仿真器，将接入清单交给 TopologyGenerator.topology_generate。

        1. get_routing_plan 取该 AS 的生成记录，_resolve_attachments 核对 edge 和 IX。
           TopologyGenerator._collect_snapshot 采集规划输入。_peer_counts 使用
           _peer_counts.endpoint 统计 edge 的会话；_edge_location 读取设备或
           _ix_location 提供的 IX 锚点，_site_location 校验坐标。
        2. topologyGenerator 用 _group_sites 整理站点，从 POP_ALGORITHMS 选取 algorithm。
           默认的 plan_geo_des 调用 _classify_core_pops 按首个两倍落差分级，
           _distance_scale 用 distance_km 计算地理尺度和距离矩阵。至少三站时 _ds3
           通过 _ds3.solve 选汇聚。_plan_sites 用 _plan_sites.nearest 和
           _plan_sites.add_link 连接汇聚上联和 Core 环。整数 seed 控制汇聚站开设代价
           以及非相邻 Core 之间的附加链路。_expand_planes 用 _expand_planes.link
           将每对站点展开为具体设备链路。已有内部专线保留，直接追加新链路。
        3. _reserved_prefixes 收集已用网段；_allocate_links 分配网络名和 /24。
        4. plan_routing 确定 MPLS、iBGP 模式，从汇聚站的平面核心中选择双 RR。
           _apply_plan 创建核心与链路，apply_routing 配置转发、iBGP 和 RR。
        5. TopologyGenerator.get_plan 读取物理计划，TopologyGenerator.get_routing_report
           读取 RR 名单及渲染后生成的会话。二者均通过 get_routing_plan 定位当前计划。
        """
        if self.emu.rendered():
            raise ValueError("topology_generate 需要在首次 render 前调用")
        if type(asn) is not int or type(mpls_label) is not bool:
            raise ValueError("asn 必须是整数，mpls_label 必须是布尔值")
        if seed is not None and type(seed) is not int:
            raise ValueError("seed 必须是整数或 None")
        if edge_list is None:
            raise ValueError("请传入由 (router, ix) 组成的 edge_list")

        base = self.emu.getLayer("Base")
        system = base.getAutonomousSystem(asn)
        pool = self.internal_pool if internal_pool is None else IPv4Network(internal_pool)
        if pool is None:
            pool = IPv4Network(f"10.{asn}.0.0/16" if asn <= 255 else "10.128.0.0/9")

        previous = get_routing_plan(self.emu, asn)
        attachments = _resolve_attachments(base, system, edge_list)
        snapshot = self._collect_snapshot(base, system, attachments, previous)
        options = (mpls_label, plane_num, pool, snapshot, algorithm, seed)
        if previous is not None:
            # 输入相同则复用原 AS，避免重复求解 DS3 和创建两套设备。
            if type(plane_num) is int and previous.options == options:
                return system
            raise ValueError(f"AS{asn} 已生成另一份拓扑，请用原始场景应用新参数")

        plan = topologyGenerator(snapshot, plane_num, algorithm=algorithm, seed=seed, asn=asn)
        occupied = _reserved_prefixes(self.emu, base)
        _allocate_links(plan, set(system.getNetworks()), occupied, pool)
        plan["edge_inputs"] = snapshot["edges"]
        routing = plan_routing(self.emu, system, plan, options=options, mpls_label=mpls_label)
        _apply_plan(system, plan, routing.mpls)
        apply_routing(self.emu, system, routing)
        return system
