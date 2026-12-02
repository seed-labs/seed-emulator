"""根据 IX 边缘路由器的位置和 eBGP 会话数生成可序列化的物理拓扑计划。"""

from heapq import nsmallest
from itertools import combinations
import math
from random import Random
from statistics import median


def distance_km(a, b):
    """按 Haversine 公式计算两组（纬度，经度）之间的大圆距离，单位为公里。"""
    lat_a, lat_b = math.radians(a[0]), math.radians(b[0])
    delta_lon = math.radians(math.remainder(b[1] - a[1], 360.0))
    h = (math.sin((lat_b - lat_a) / 2) ** 2
         + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2)
    h = min(1.0, max(0.0, h))
    return 2 * 6371.0088 * math.atan2(math.sqrt(h), math.sqrt(1 - h))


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


def _group_sites(edges):
    """合并同址边缘路由器并累计对端会话，生成可复现的站点标识。"""
    sites = {}
    for name, data in sorted(edges.items()):
        lat, lon = _site_location(data["lat"], data["lon"])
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


def _distance_scale(pop_positions, internal_positions):
    """每对异地坐标只计算一次距离，返回最近邻距中位数及 PoP 间距离矩阵。"""
    # PoP 坐标已经去重；按其原有顺序排在前面，让矩阵行列与站点顺序一致。
    positions = list(dict.fromkeys([*pop_positions, *internal_positions]))
    pop_count = len(pop_positions)
    distances = [[0.0] * pop_count for _ in pop_positions]
    nearest = [math.inf] * len(positions)
    for i, j in combinations(range(len(positions)), 2):
        distance = distance_km(positions[i], positions[j])
        nearest[i] = min(nearest[i], distance)
        nearest[j] = min(nearest[j], distance)
        if j < pop_count:
            distances[i][j] = distances[j][i] = distance
    scale = median(nearest) if len(positions) > 1 else 0.0
    return scale, distances


def _ds3(distances, scale, opening_costs_km):
    """解无穷范数 DS3 的稀疏线性规划，在最优面上按站点顺序固定代表权重。"""
    import numpy as np
    from scipy import sparse
    from scipy.optimize import linprog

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

    def solve(cost):
        """求解当前线性规划，失败时报告求解器诊断。"""
        result = linprog(cost, A_ub=upper, b_ub=np.zeros(assignments), A_eq=equal,
                         b_eq=rhs, bounds=bounds, method="highs")
        if not result.success:
            raise ValueError(f"DS3 选取汇聚站失败：{result.message}")
        return result

    optimum = solve(objective)
    equal = sparse.vstack((equal, sparse.csr_matrix(objective)), format="csr")
    rhs = np.r_[rhs, optimum.fun]
    priority = np.zeros_like(objective)
    for i in range(size):
        variable = assignments + i
        priority[variable] = -1.0
        optimum = solve(priority)
        value = float(np.clip(optimum.x[variable], 0.0, 1.0))
        bounds[variable] = (value, value)
        priority[variable] = 0.0
    weights = optimum.x[:assignments].reshape(size, size)
    return set(np.flatnonzero(weights.max(axis=1) > 1e-7))


def _classify_core_pops(sites):
    """按邻居数降序，在首次至少两倍的落差处分界；同分站同级，无落差则全为骨干。"""
    levels = sorted({site["peer_count"] for site in sites.values()}, reverse=True)
    for upper, lower in zip(levels, levels[1:]):
        if upper >= 2 * lower:
            cores = {name for name, site in sites.items() if site["peer_count"] >= upper}
            return cores, {"upper": upper, "lower": lower}
    return set(sites), None


def _plan_sites(sites, distances, cores, representatives, chord_rng):
    """连接地理骨干环、可选的弦、汇聚上联和本地站，合并同一条边的成因。"""
    indices = {site: index for index, site in enumerate(sites)}
    reasons = {}

    def add_link(a, b, reason):
        """为两个不同站点记录邻接原因，同一无向边只保留一次。"""
        if a != b:
            reasons.setdefault(tuple(sorted((a, b))), set()).add(reason)

    def nearest(site, choices, count):
        """取球面距离最近的 count 个邻居，距离相同时按站点标识选择。"""
        row = distances[indices[site]]
        return nsmallest(count, choices, key=lambda other: (row[indices[other]], other))

    ring_neighbors = {site: set() for site in cores}
    if len(cores) >= 2:
        first = min(cores)
        path = [first]
        unvisited = cores - {first}
        while unvisited:
            successor = nearest(path[-1], unvisited, 1)[0]
            path.append(successor)
            unvisited.remove(successor)
        if len(path) >= 3:
            path.append(first)
        for a, b in zip(path, path[1:]):
            ring_neighbors[a].add(b)
            ring_neighbors[b].add(a)
            add_link(a, b, "core-ring")
    if chord_rng is not None:
        for a, b in combinations(sorted(cores), 2):
            if b not in ring_neighbors[a] and chord_rng.random() < 0.5:
                add_link(a, b, "core-chord")

    for site, data in sites.items():
        data["role"] = "core" if site in cores else "local"
        data["aggregation"] = site in representatives
        if site not in cores and len(sites) == 2:
            # 两站无需汇聚层，直接接入唯一核心，保持原有分级。
            add_link(site, next(iter(cores)), "local-core")
        elif site not in cores:
            target = nearest(site, representatives, 1)[0]
            data["aggregation_pop"] = target
            add_link(site, target, "local-aggregation")
        if site in representatives:
            # 骨干站兼任汇聚时复用环上邻接，避免汇聚上联在无种子时产生额外的弦。
            candidates = ring_neighbors[site] if site in cores else cores
            data["core_uplinks"] = nearest(site, candidates, 2)
            for target in data["core_uplinks"]:
                add_link(site, target, "aggregation-core")
    return [{"left": a, "right": b, "reasons": sorted(causes)}
            for (a, b), causes in sorted(reasons.items())]


def _expand_planes(sites, site_links, plane_num, occupied):
    """为每站创建各平面核心和三类设备链路，避开用户已有设备名称。"""
    cores = {}
    links = []

    def link(left, right, kind, plane=None):
        """写入一条将在仿真器中独占两端点网络的设备链路。"""
        links.append({"left": left, "right": right, "kind": kind, "plane": plane})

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
                link(edge, name, "edge-core", plane)
        for left, right in combinations(site["cores"], 2):
            link(left, right, "intra-pop")
    for pair in site_links:
        left = sites[pair["left"]]["cores"]
        right = sites[pair["right"]]["cores"]
        for plane, (a, b) in enumerate(zip(left, right), start=1):
            link(a, b, "inter-pop", plane)
    return cores, links


def plan_geo_des(sites, internal_locations, *, asn, algorithm, seed):
    """按会话落差确定骨干站，按地理距离求汇聚站和骨干环，再给各站填写角色和上联。"""
    core_sites, cut = _classify_core_pops(sites)
    positions = [(site["lat"], site["lon"]) for site in sites.values()]
    scale, distances = _distance_scale(positions, internal_locations)
    baseline = 2 * scale
    opening_costs = dict.fromkeys(sites, baseline)
    chord_rng = None
    if seed is not None:
        rng = Random(f"{asn}:{algorithm}:{seed}")
        opening_costs = {site: baseline * rng.uniform(0.85, 1.15) for site in sites}
        chord_rng = Random(f"{asn}:{algorithm}:{seed}:core-chords")
    representatives = set()
    if len(sites) >= 3:
        indices = _ds3(distances, scale, list(opening_costs.values()))
        representatives = {site for i, site in enumerate(sites) if i in indices}
    site_links = _plan_sites(sites, distances, core_sites, representatives, chord_rng)
    return {
        "pop_links": site_links, "scale_km": scale, "lambda_km": baseline,
        "site_opening_costs_km": opening_costs, "core_neighbor_cut": cut,
        "all_peer_counts_zero": all(site["peer_count"] == 0 for site in sites.values()),
    }


POP_ALGORITHMS = {"geo_des": plan_geo_des}


def topologyGenerator(snapshot, plane_num=2, *, algorithm="geo_des", seed=None, asn=None):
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
    if not isinstance(algorithm, str) or algorithm not in POP_ALGORITHMS:
        raise ValueError(f"未知的 PoP 算法 {algorithm!r}，可选 {', '.join(sorted(POP_ALGORITHMS))}")
    if seed is not None and type(seed) is not int:
        raise ValueError("seed 必须是整数或 None")
    sites = _group_sites(snapshot["edges"])
    extra = [_site_location(*p) for p in snapshot.get("internal_locations", ())]
    plan = POP_ALGORITHMS[algorithm](sites, extra, asn=asn, algorithm=algorithm, seed=seed)
    occupied = set(snapshot.get("reserved_names", ())) | set(snapshot["edges"])
    cores, links = _expand_planes(sites, plan["pop_links"], plane_num, occupied)
    return {
        **plan, "pops": sites, "cores": cores, "links": links, "plane_num": plane_num,
        "has_aggregation_layer": any(site["aggregation"] for site in sites.values()),
        "algorithm": algorithm, "seed": seed,
    }
