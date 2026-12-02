"""A64 的 AS 内部拓扑生成器，负责 PoP 规划、链路分配及 iBGP/MPLS 配置。"""

from collections import defaultdict
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from heapq import nsmallest
from ipaddress import IPv4Network, ip_network
from itertools import combinations, count
import math
from random import Random
from statistics import median

from seedemu.core import AutonomousSystem, Router
from seedemu.layers import Mpls
from seedemu.layers._bgp_metadata import get_bgp_sessions


@dataclass
class RoutingPlan:
    """保存每个 AS 的物理计划、生成参数、路由模式和自动选出的 RR 名单。"""

    physical_plan: dict
    options: tuple
    mode: str
    mpls: bool
    reflectors: tuple[str, ...]
    participants: set[str]


class TopologyGenerator:
    """根据 IX 上的 eBGP 会话和站点位置，在渲染前生成 AS 的设备、链路与路由计划。"""

    POP_ALGORITHMS: dict

    def __init__(self, emu, *, ix_locations=None, internal_pool=None):
        """绑定仿真器、可选 IX 坐标表和默认内部地址池。"""
        self.emu = emu
        self.ix_locations = dict(ix_locations or {})
        self.internal_pool = None if internal_pool is None else IPv4Network(internal_pool)

    def topology_generate(self, asn: int, mpls_label: bool = False, plane_num: int = 2,
                          edge_list: Iterable[tuple[Router | str, int]] | None = None, *,
                          internal_pool=None, algorithm: str = "geo_des",
                          seed: int | None = None) -> AutonomousSystem:
        """根据已登记的 eBGP 会话生成 AS 内部拓扑，并在首次渲染前配置路由。

        场景先创建 IX 边缘路由器并声明 eBGP 关系，再通过 TopologyGenerator.__init__
        绑定仿真器，将接入清单交给 TopologyGenerator.topology_generate。

        1. get_routing_plan 取该 AS 的生成记录，_resolve_attachments 核对 edge 和 IX。
           TopologyGenerator._collect_snapshot 采集规划输入。_peer_counts 使用
           _peering_endpoint 定位会话端点并按 edge 计数。_edge_location 读取设备或
           _ix_location 提供的 IX 锚点，_site_location 校验坐标。
        2. topologyGenerator 用 _group_sites 整理站点，从 POP_ALGORITHMS 选取 algorithm。
           默认的 plan_geo_des 调用 _classify_core_pops 按首个两倍落差分级，
           _distance_scale 用 distance_km 计算地理尺度和距离矩阵。至少三站时 _ds3
           通过 _solve_ds3 选汇聚。_plan_sites 用 _nearest_sites 和
           _add_pop_link 连接汇聚上联和 Core 环。整数 seed 控制汇聚站开设代价
           以及非相邻 Core 之间的附加链路。_expand_planes 将每对相邻站点展开为
           具体设备链路，再与已有内部专线取并集。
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

        previous = self.get_routing_plan(asn)
        attachments = self._resolve_attachments(base, system, edge_list)
        snapshot = self._collect_snapshot(base, system, attachments, previous)
        options = (mpls_label, plane_num, pool, snapshot, algorithm, seed)
        if previous is not None:
            # 输入相同则复用原 AS，避免重复求解 DS3 和创建两套设备。
            if type(plane_num) is int and previous.options == options:
                return system
            raise ValueError(f"AS{asn} 已生成另一份拓扑，请用原始场景应用新参数")

        plan = self.topologyGenerator(snapshot, plane_num, algorithm=algorithm, seed=seed, asn=asn)
        occupied = self._reserved_prefixes(base)
        self._allocate_links(plan, set(system.getNetworks()), occupied, pool)
        plan["edge_inputs"] = snapshot["edges"]
        routing = self.plan_routing(system, plan, options=options, mpls_label=mpls_label)
        self._apply_plan(system, plan, routing.mpls)
        self.apply_routing(system, routing)
        return system

    @classmethod
    def topologyGenerator(cls, snapshot, plane_num=2, *, algorithm="geo_des", seed=None, asn=None):
        """由边缘路由器快照计算可序列化计划。edges 以设备名为键，每项含 lat、lon、
        peer_count，可选 label 和 ix_ids。internal_locations 是既有设备的坐标列表，
        reserved_names 是新设备须避让的名称。

        POP_ALGORITHMS 中的策略接收按 ID 排序的站点字典、既有设备坐标及关键字参数
        asn、algorithm、seed。策略为各站填写 role 和 aggregation，可补充 core_uplinks
        和 aggregation_pop，并返回 pop_links（每项含 left、right，可附 reasons）及算法指标。
        本入口统一输出 pops、pop_links、cores、links、plane_num、has_aggregation_layer、
        algorithm 和 seed。scale_km、lambda_km 等 DS3 指标由 geo_des 提供。
        """
        if type(plane_num) is not int or plane_num < 1:
            raise ValueError("plane_num 必须是正整数")
        if not isinstance(algorithm, str) or algorithm not in cls.POP_ALGORITHMS:
            raise ValueError(f"未知的 PoP 算法 {algorithm!r}，可选 {', '.join(sorted(cls.POP_ALGORITHMS))}")
        if seed is not None and type(seed) is not int:
            raise ValueError("seed 必须是整数或 None")
        sites = cls._group_sites(snapshot["edges"])
        extra = [cls._site_location(*p) for p in snapshot.get("internal_locations", ())]
        plan = cls.POP_ALGORITHMS[algorithm](sites, extra, asn=asn, algorithm=algorithm, seed=seed)
        occupied = set(snapshot.get("reserved_names", ())) | set(snapshot["edges"])
        cores, links = cls._expand_planes(sites, plan["pop_links"], plane_num, occupied)
        return {
            **plan, "pops": sites, "cores": cores, "links": links, "plane_num": plane_num,
            "has_aggregation_layer": any(site["aggregation"] for site in sites.values()),
            "algorithm": algorithm, "seed": seed,
        }

    @classmethod
    def plan_geo_des(cls, sites, internal_locations, *, asn, algorithm, seed):
        """按会话落差确定骨干站，按地理距离求汇聚站和骨干环，再给各站填写角色和上联。"""
        core_sites, cut = cls._classify_core_pops(sites)
        positions = [(site["lat"], site["lon"]) for site in sites.values()]
        scale, distances = cls._distance_scale(positions, internal_locations)
        baseline = 2 * scale
        opening_costs = dict.fromkeys(sites, baseline)
        chord_rng = None
        if seed is not None:
            rng = Random(f"{asn}:{algorithm}:{seed}")
            opening_costs = {site: baseline * rng.uniform(0.85, 1.15) for site in sites}
            chord_rng = Random(f"{asn}:{algorithm}:{seed}:core-chords")
        representatives = set()
        if len(sites) >= 3:
            indices = cls._ds3(distances, scale, list(opening_costs.values()))
            representatives = {site for i, site in enumerate(sites) if i in indices}
        site_links = cls._plan_sites(sites, distances, core_sites, representatives, chord_rng)
        return {
            "pop_links": site_links, "scale_km": scale, "lambda_km": baseline,
            "site_opening_costs_km": opening_costs, "core_neighbor_cut": cut,
            "all_peer_counts_zero": all(site["peer_count"] == 0 for site in sites.values()),
        }

    def get_plan(self, asn):
        """返回已应用的计划副本，包括每条专线的实际网络名和网段。"""
        state = self.get_routing_plan(asn)
        if state is None:
            raise KeyError(f"AS{asn} 尚未生成")
        return deepcopy(state.physical_plan)

    def get_routing_report(self, asn):
        """读取该 AS 的 iBGP 模式和 RR，渲染后从 SEED 生成的会话中取得邻居。"""
        state = self.get_routing_plan(asn)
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

    def get_routing_plan(self, asn):
        """从 Base 读取该 AS 的生成记录，兼容旧场景的 a64.plan 键。"""
        base = self.emu.getLayer("Base")
        return base.getAttribute(f"routing_plan.{asn}") or base.getAttribute(f"a64.plan.{asn}")

    @staticmethod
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

    def _collect_snapshot(self, base, system, attachments, previous):
        """提取地理位置、已声明的 eBGP 邻居数和占用名称，供纯物理算法读取。"""
        counts = self._peer_counts(base, self.emu.getLayer("Ebgp"), system, attachments)
        edges = {}
        previous_edges = previous.physical_plan["edge_inputs"] if previous else {}
        for name, ix_ids in attachments.items():
            lat, lon, label, source = self._edge_location(
                base, system.getRouter(name), ix_ids, previous_edges.get(name))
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

    @classmethod
    def _peer_counts(cls, base, ebgp, system, attachments):
        """按 Ebgp 的端点选择顺序，对实际声明的私有、RS、XC 会话计数。"""
        asn = system.getAsn()
        sessions = defaultdict(set)
        candidates = defaultdict(list)
        for name in system.getRouters():
            for ix in attachments.get(name, ()):
                candidates[ix].append(name)

        explicit = ebgp.getPrivatePeeringRouters()
        for key in ebgp.getPrivatePeerings():
            ix, a, b = key
            if asn in (a, b):
                side = 0 if asn == a else 1
                name = explicit.get(key, (None, None))[side]
                local = cls._peering_endpoint(asn, ix, name, candidates)
                sessions[local].add(("private", ix, b if side == 0 else a))
        explicit_rs = ebgp.getRsPeerRouters()
        for ix, member in ebgp.getRsPeers():
            if member == asn:
                local = cls._peering_endpoint(asn, ix, explicit_rs.get((ix, asn)), candidates)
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

    @staticmethod
    def _peering_endpoint(asn, ix, name, candidates):
        """未显式指定端点时，与 Ebgp 一样选择注册顺序最早的接入路由器。"""
        if name is None and candidates[ix]:
            return candidates[ix][0]
        if name not in candidates[ix]:
            raise ValueError(f"AS{asn} 的 IX{ix} 会话端点 {name!r} 不在接入清单中")
        return name

    def _edge_location(self, base, router, ix_ids, previous_edge):
        """优先读取设备地理位置，或采用唯一且无冲突的 IX 锚点。"""
        geo = router.getGeo()
        # 重复调用时，第一次从 IX 复制来的坐标仍由 IX 锚点决定。
        if previous_edge and previous_edge["source"] == "ix-anchor":
            if geo == (previous_edge["lat"], previous_edge["lon"], previous_edge["label"]):
                geo = None
        if geo is not None:
            return (*self._site_location(*geo[:2]), geo[2], "router")
        anchors = {}
        for ix in sorted(ix_ids):
            anchor = self._ix_location(base, ix)
            if anchor is None:
                continue
            if len(anchor) not in (2, 3):
                raise ValueError(f"IX{ix} 锚点应为 (lat, lon[, label])")
            point = self._site_location(*anchor[:2])
            anchors.setdefault(point, anchor[2] if len(anchor) == 3 else "")
        if len(anchors) != 1:
            raise ValueError(f"AS{router.getAsn()}/{router.getName()} 的 IX {sorted(ix_ids)} "
                             "缺少唯一地理锚点，请在设备上 setGeo()")
        (point, label), = anchors.items()
        return (*point, label, "ix-anchor")

    def _ix_location(self, base, ix):
        """优先读取显式站点表，读取所记录的真实 IX 锚点。"""
        if ix in self.ix_locations:
            return self.ix_locations[ix]
        server = base.getInternetExchange(ix).getRouteServerNode()
        if server is not None:
            labels = server.getLabel()
            if "geo.anchor_lat" in labels and "geo.anchor_lon" in labels:
                return (labels["geo.anchor_lat"], labels["geo.anchor_lon"],
                        labels.get("geo.city", ""))
        return None

    @staticmethod
    def _site_location(lat, lon):
        """校验经纬度，统一到六位小数，并规范两极、日期变更线和负零。"""
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"无效的经纬度 ({lat}, {lon})")
        lat, lon = round(lat, 6), round(lon, 6)
        if abs(lat) == 90:
            lon = 0.0
        elif lon == 180:
            lon = -180.0
        return lat or 0.0, lon or 0.0

    @classmethod
    def _group_sites(cls, edges):
        """合并同址边缘路由器并累计对端会话，生成可复现的站点标识。"""
        sites = {}
        for name, data in sorted(edges.items()):
            lat, lon = cls._site_location(data["lat"], data["lon"])
            site_id = f"{lat:.6f},{lon:.6f}"
            site = sites.setdefault(site_id, {
                "lat": lat, "lon": lon, "label": "", "edges": [], "peer_count": 0,
                "cores": [], "core_uplinks": [], "aggregation_pop": None, "ix_ids": set(),
            })
            peers = data["peer_count"]
            if type(peers) is not int or peers < 0:
                raise ValueError(f"{name} 的 eBGP 会话数必须是非负整数")
            site["edges"].append(name)
            site["ix_ids"].update(data.get("ix_ids", ()))
            site["peer_count"] += peers
            if not site["label"] and data.get("label"):
                site["label"] = str(data["label"])
        if not sites:
            raise ValueError("缺少具有 IX 接入的边缘路由器")
        for site in sites.values():
            site["ix_ids"] = sorted(site["ix_ids"])
        return dict(sorted(sites.items()))

    @staticmethod
    def _classify_core_pops(sites):
        """按邻居数降序，在首次至少两倍的落差处分界；同分站同级，无落差则全为骨干。"""
        levels = sorted({site["peer_count"] for site in sites.values()}, reverse=True)
        for upper, lower in zip(levels, levels[1:]):
            if upper >= 2 * lower:
                cores = {name for name, site in sites.items() if site["peer_count"] >= upper}
                return cores, {"upper": upper, "lower": lower}
        return set(sites), None

    @classmethod
    def _distance_scale(cls, pop_positions, internal_positions):
        """每对异地坐标只计算一次距离，返回最近邻距中位数及 PoP 间距离矩阵。"""
        # PoP 坐标已经去重；按其原有顺序排在前面，让矩阵行列与站点顺序一致。
        positions = list(dict.fromkeys([*pop_positions, *internal_positions]))
        pop_count = len(pop_positions)
        distances = [[0.0] * pop_count for _ in pop_positions]
        nearest = [math.inf] * len(positions)
        for i, j in combinations(range(len(positions)), 2):
            distance = cls.distance_km(positions[i], positions[j])
            nearest[i] = min(nearest[i], distance)
            nearest[j] = min(nearest[j], distance)
            if j < pop_count:
                distances[i][j] = distances[j][i] = distance
        scale = median(nearest) if len(positions) > 1 else 0.0
        return scale, distances

    @staticmethod
    def distance_km(a, b):
        """按 Haversine 公式计算两组（纬度，经度）之间的大圆距离，单位为公里。"""
        lat_a, lat_b = math.radians(a[0]), math.radians(b[0])
        delta_lon = math.radians(math.remainder(b[1] - a[1], 360.0))
        h = (math.sin((lat_b - lat_a) / 2) ** 2
             + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2)
        h = min(1.0, max(0.0, h))
        return 2 * 6371.0088 * math.atan2(math.sqrt(h), math.sqrt(1 - h))

    @classmethod
    def _ds3(cls, distances, scale, opening_costs_km):
        """解无穷范数 DS3 的稀疏线性规划，在最优面上按站点顺序固定代表权重。"""
        import numpy as np
        from scipy import sparse

        size = len(distances)
        assignments = size * size
        rows = np.arange(assignments)
        # 变量顺序为每行连续的 Z[i,j]，随后是每个候选站的 t[i]。
        objective = np.r_[np.asarray(distances).ravel(), opening_costs_km] / scale
        shape = (assignments, len(objective))
        upper = sparse.coo_matrix(
            (np.r_[np.ones(assignments), -np.ones(assignments)],
             (np.r_[rows, rows], np.r_[rows, assignments + rows // size])),
            shape=shape,
        ).tocsr()
        equal = sparse.coo_matrix(
            (np.ones(assignments), (rows % size, rows)),
            shape=(size, len(objective)),
        ).tocsr()
        rhs = np.ones(size)
        bounds = [(0.0, 1.0)] * len(objective)

        optimum = cls._solve_ds3(objective, upper, equal, rhs, bounds)
        equal = sparse.vstack((equal, sparse.csr_matrix(objective)), format="csr")
        rhs = np.r_[rhs, optimum.fun]
        priority = np.zeros_like(objective)
        for i in range(size):
            variable = assignments + i
            priority[variable] = -1.0
            optimum = cls._solve_ds3(priority, upper, equal, rhs, bounds)
            value = float(np.clip(optimum.x[variable], 0.0, 1.0))
            bounds[variable] = (value, value)
            priority[variable] = 0.0
        weights = optimum.x[:assignments].reshape(size, size)
        return set(np.flatnonzero(weights.max(axis=1) > 1e-7))

    @staticmethod
    def _solve_ds3(cost, upper, equal, rhs, bounds):
        """求解当前线性规划，失败时报告求解器诊断。"""
        import numpy as np
        from scipy.optimize import linprog

        result = linprog(cost, A_ub=upper, b_ub=np.zeros(upper.shape[0]), A_eq=equal,
                         b_eq=rhs, bounds=bounds, method="highs")
        if not result.success:
            raise ValueError(f"DS3 选取汇聚站失败：{result.message}")
        return result

    @classmethod
    def _plan_sites(cls, sites, distances, cores, representatives, chord_rng):
        """连接地理骨干环、可选的弦、汇聚上联和本地站，合并同一条边的成因。"""
        indices = {site: index for index, site in enumerate(sites)}
        reasons = {}

        ring_neighbors = {site: set() for site in cores}
        if len(cores) >= 2:
            first = min(cores)
            path = [first]
            unvisited = cores - {first}
            while unvisited:
                successor = cls._nearest_sites(path[-1], unvisited, distances, indices, 1)[0]
                path.append(successor)
                unvisited.remove(successor)
            if len(path) >= 3:
                path.append(first)
            for a, b in zip(path, path[1:]):
                ring_neighbors[a].add(b)
                ring_neighbors[b].add(a)
                cls._add_pop_link(reasons, a, b, "core-ring")
        if chord_rng is not None:
            for a, b in combinations(sorted(cores), 2):
                if b not in ring_neighbors[a] and chord_rng.random() < 0.5:
                    cls._add_pop_link(reasons, a, b, "core-chord")

        for site, data in sites.items():
            data["role"] = "core" if site in cores else "local"
            data["aggregation"] = site in representatives
            if site not in cores and len(sites) == 2:
                # 两站无需汇聚层，直接接入唯一核心，保持原有分级。
                cls._add_pop_link(reasons, site, next(iter(cores)), "local-core")
            elif site not in cores:
                target = cls._nearest_sites(site, representatives, distances, indices, 1)[0]
                data["aggregation_pop"] = target
                cls._add_pop_link(reasons, site, target, "local-aggregation")
            if site in representatives:
                # 骨干站兼任汇聚时复用环上邻接，避免汇聚上联在无种子时产生额外的弦。
                candidates = ring_neighbors[site] if site in cores else cores
                data["core_uplinks"] = cls._nearest_sites(site, candidates, distances, indices, 2)
                for target in data["core_uplinks"]:
                    cls._add_pop_link(reasons, site, target, "aggregation-core")
        return [{"left": a, "right": b, "reasons": sorted(causes)}
                for (a, b), causes in sorted(reasons.items())]

    @staticmethod
    def _nearest_sites(site, choices, distances, indices, count):
        """取球面距离最近的 count 个邻居，距离相同时按站点标识选择。"""
        row = distances[indices[site]]
        return nsmallest(count, choices, key=lambda other: (row[indices[other]], other))

    @staticmethod
    def _add_pop_link(reasons, a, b, reason):
        """为两个不同站点记录邻接原因，同一无向边只保留一次。"""
        if a != b:
            reasons.setdefault(tuple(sorted((a, b))), set()).add(reason)

    @staticmethod
    def _expand_planes(sites, site_links, plane_num, occupied):
        """为每站创建各平面核心和三类设备链路，避开用户已有设备名称。"""
        cores = {}
        links = []

        for index, (site_id, site) in enumerate(sites.items(), start=1):
            # 同址多个 IX 共用一组站内核心，以最小的实际 IX 编号命名。
            # 早期的纯算法快照未提供 IX 编号，沿用其站点序号。
            prefix = f"e{site['ix_ids'][0]}c" if site["ix_ids"] else f"pc{index}p"
            for plane in range(1, plane_num + 1):
                base = f"{prefix}{plane}"
                name = base
                suffix = 0
                while name in occupied:
                    suffix += 1
                    name = f"{base}x{suffix}"
                occupied.add(name)
                site["cores"].append(name)
                cores[name] = {"pop": site_id, "plane": plane}
                for edge in site["edges"]:
                    links.append(dict(left=edge, right=name, kind="edge-core", plane=plane))
            for left, right in combinations(site["cores"], 2):
                links.append(dict(left=left, right=right, kind="intra-pop", plane=None))
        for pair in site_links:
            left = sites[pair["left"]]["cores"]
            right = sites[pair["right"]]["cores"]
            for plane, (a, b) in enumerate(zip(left, right), start=1):
                links.append(dict(left=a, right=b, kind="inter-pop", plane=plane))
        return cores, links

    def _reserved_prefixes(self, base):
        """收集各 AS、IX、专线、服务网络及 Routing 实际使用的环回地址池。"""
        occupied = {self.emu.getServiceNetwork().getPrefix(),
                    self.emu.getLayer("Routing")._loopback_assigner}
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

    @staticmethod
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

    def plan_routing(self, asys, physical_plan, *, options, mpls_label):
        """优先沿用已有策略，否则按 PoP 数选择全互联或双 RR，提前校验 MPLS 和站点条件。"""
        asn = asys.getAsn()
        layers = {layer.getName(): layer for layer in self.emu.getLayers()}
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

    @staticmethod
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

    def apply_routing(self, asys, spec):
        """设置转发模式、标记选定 RR，并将计划保存到 Base；会话由 SEED 在 render 时生成。"""
        asn = asys.getAsn()
        routers = [asys.getRouter(n) for n in asys.getRouters()]
        asys.setIbgpMode(spec.mode)
        if spec.mpls:
            if "Mpls" not in {layer.getName() for layer in self.emu.getLayers()}:
                self.emu.addLayer(Mpls())
            layer = self.emu.getLayer("Mpls")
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
                        self.distance_km(geo, r.getGeo()) if geo and r.getGeo() else math.inf,
                        r.getBgpClusterId(), r.getName()))
                    router.joinBgpCluster(nearest.getBgpClusterId())
        self.emu.getLayer("Base").setAttribute(f"routing_plan.{asn}", spec)


# 各算法共享站点输入，以及后续的平面展开和路由配置。
TopologyGenerator.POP_ALGORITHMS = {"geo_des": TopologyGenerator.plan_geo_des}
