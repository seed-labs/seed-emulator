# Adapted from Controller/modules/routing/NSGAII.py.
# Per-call RNG is isolated via ContextVar.
from __future__ import annotations
from contextvars import ContextVar

import networkx as nx
from collections import defaultdict
from itertools import chain, islice
from typing import Dict, FrozenSet, List, Optional, Tuple

_rng = ContextVar("nsgaii_rng")


def path_to_edges(path: list, directed: bool = True) -> FrozenSet[tuple]:
    if not path or len(path) < 2:
        return frozenset()
    if directed:
        return frozenset(((path[i], path[i + 1]) for i in range(len(path) - 1)))
    return frozenset(((min(u, v), max(u, v)) for u, v in zip(path[:-1], path[1:])))


def compute_jaccard(path_a: list, path_b: list, directed: bool = True) -> float:
    ea = path_to_edges(path_a, directed)
    eb = path_to_edges(path_b, directed)
    if not ea and (not eb):
        return 0.0
    union = len(ea | eb)
    if union == 0:
        return 0.0
    return len(ea & eb) / union


def _remove_cycles(path: list) -> list:
    seen: Dict[str, int] = {}
    result: list = []
    for node in path:
        if node in seen:
            idx = seen[node]
            for removed in result[idx + 1 :]:
                del seen[removed]
            result = result[: idx + 1]
        else:
            seen[node] = len(result)
            result.append(node)
    return result


_BridgeCache = Dict[Tuple[str, str], Optional[List[str]]]


def _bi_dijkstra_path(
    G: nx.Graph,
    src: str,
    dst: str,
    weight: str = "latency_ms",
    cache: Optional[_BridgeCache] = None,
) -> Optional[List[str]]:
    if cache is not None:
        key = (src, dst)
        if key in cache:
            return cache[key]
    try:
        _, p = nx.bidirectional_dijkstra(G, src, dst, weight=weight)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        p = None
    if cache is not None:
        cache[src, dst] = p
    return p


def dominates(p: "Individual", q: "Individual") -> bool:
    strictly_better = False
    for k in p.objective:
        pv, qv = (p.objective[k], q.objective[k])
        if pv > qv:
            return False
        if pv < qv:
            strictly_better = True
    return strictly_better


_INF_OBJ = {"latency": float("inf"), "bandwidth": float("inf"), "jitter": float("inf")}


class Individual:
    __slots__ = (
        "solution",
        "objective",
        "rank",
        "domination_count",
        "dominated_set",
        "distance",
        "_edge_cache",
    )

    def __init__(self) -> None:
        self.solution: List[str] = []
        self.objective: Dict[str, float] = {}
        self.rank: int = 0
        self.domination_count: int = 0
        self.dominated_set: List["Individual"] = []
        self.distance: float = 0.0
        self._edge_cache: Optional[FrozenSet[tuple]] = None

    def calculate_objective(self, network: nx.DiGraph) -> None:
        self._edge_cache = None
        self.objective = _objective_fun(network, self.solution)

    def edge_set(self, directed: bool = True) -> FrozenSet[tuple]:
        if self._edge_cache is None:
            self._edge_cache = path_to_edges(self.solution, directed)
        return self._edge_cache


def _objective_fun(network: nx.DiGraph, path: list) -> Dict[str, float]:
    total_latency = 0.0
    max_jitter = 0.0
    min_bw = float("inf")
    for u, v in zip(path[:-1], path[1:]):
        if not network.has_edge(u, v):
            return dict(_INF_OBJ)
        edge = network[u][v]
        if edge.get("status") != "UP":
            return dict(_INF_OBJ)
        total_latency += edge.get("latency_ms", 0.0)
        max_jitter = max(max_jitter, edge.get("jitter_ms", 0.0))
        min_bw = min(min_bw, edge.get("remaining_bandwidth_Mbps", 0.0))
    return {
        "latency": total_latency,
        "bandwidth": -(min_bw if min_bw != float("inf") else 0.0),
        "jitter": max_jitter,
    }


def _init_population(
    G: nx.DiGraph, src: str, dst: str, popnum: int, k_paths: int = 20
) -> List[Individual]:
    try:
        paths = list(islice(nx.shortest_simple_paths(G, src, dst, weight="latency_ms"), k_paths))
    except nx.NetworkXNoPath:
        return []
    population: List[Individual] = []
    for p in paths:
        ind = Individual()
        ind.solution = list(p)
        ind.calculate_objective(G)
        population.append(ind)
        if len(population) >= popnum:
            break
    while len(population) < popnum:
        ind = Individual()
        ind.solution = list(_rng.get().choice(paths))
        ind.calculate_objective(G)
        population.append(ind)
    return population


def _fast_non_dominated_sort(P: List[Individual]) -> Dict[int, List[Individual]]:
    F: Dict[int, List[Individual]] = defaultdict(list)
    for p in P:
        p.dominated_set = []
        p.domination_count = 0
        for q in P:
            if dominates(p, q):
                p.dominated_set.append(q)
            elif dominates(q, p):
                p.domination_count += 1
        if p.domination_count == 0:
            p.rank = 1
            F[1].append(p)
    i = 1
    while F[i]:
        Q: list = []
        for p in F[i]:
            for q in p.dominated_set:
                q.domination_count -= 1
                if q.domination_count == 0:
                    q.rank = i + 1
                    Q.append(q)
        i += 1
        F[i] = Q
    return F


def _crowding_distance_assignment(front: List[Individual]) -> None:
    if not front:
        return
    n = len(front)
    for ind in front:
        ind.distance = 0.0
    for m in front[0].objective:
        front.sort(key=lambda x: x.objective[m])
        front[0].distance = float("inf")
        front[-1].distance = float("inf")
        f_min = front[0].objective[m]
        f_max = front[-1].objective[m]
        if f_max == f_min:
            continue
        for i in range(1, n - 1):
            front[i].distance += (front[i + 1].objective[m] - front[i - 1].objective[m]) / (
                f_max - f_min
            )


def _binary_tournament_select(P: List[Individual]) -> Individual:
    if len(P) < 2:
        return P[0]
    a, b = _rng.get().sample(P, 2)
    if a.rank != b.rank:
        return a if a.rank < b.rank else b
    return a if a.distance >= b.distance else b


def _crossover(
    G: nx.DiGraph,
    p1: Individual,
    p2: Individual,
    crossover_rate: float = 0.3,
    cache: Optional[_BridgeCache] = None,
) -> Individual:
    child = Individual()
    if _rng.get().random() > crossover_rate:
        child.solution = list(p1.solution)
    else:
        min_len = min(len(p1.solution), len(p2.solution))
        if min_len < 3:
            child.solution = list(p1.solution)
        else:
            cut = _rng.get().randint(1, min_len - 2)
            prefix = p1.solution[:cut]
            suffix = p2.solution[cut:]
            if prefix[-1] == suffix[0]:
                merged = prefix + suffix[1:]
            else:
                bridge = _bi_dijkstra_path(G, prefix[-1], suffix[0], cache=cache)
                if bridge is None:
                    merged = list(p1.solution)
                else:
                    merged = prefix + bridge[1:-1] + suffix
            child.solution = _remove_cycles(merged)
    return child


def _mutate_detour(G: nx.DiGraph, path: list, prob: float = 0.35) -> list:
    if _rng.get().random() > prob or len(path) < 3:
        return path
    i = _rng.get().randint(0, len(path) - 3)
    j = _rng.get().randint(i + 2, len(path) - 1)
    excluded = set(path[i + 1 : j])
    H = G.subgraph(set(G.nodes) - excluded)
    sub = _bi_dijkstra_path(H, path[i], path[j])
    if sub is None:
        return path
    new_path = path[:i] + sub + path[j + 1 :]
    new_path = _remove_cycles(new_path)
    if len(new_path) >= 2 and new_path[0] == path[0] and (new_path[-1] == path[-1]):
        return new_path
    return path


def _mutate_rewire(G: nx.DiGraph, path: list, prob: float = 0.25) -> list:
    if _rng.get().random() > prob or len(path) < 3:
        return path
    idx = _rng.get().randint(1, len(path) - 2)
    dst = path[-1]
    try:
        alt_tails = list(
            islice(nx.shortest_simple_paths(G, path[idx], dst, weight="latency_ms"), 5)
        )
        if not alt_tails:
            return path
        if len(alt_tails) > 1:
            tail = _rng.get().choice(alt_tails[1:])
        else:
            tail = alt_tails[0]
        new_path = path[:idx] + list(tail)
        new_path = _remove_cycles(new_path)
        if len(new_path) >= 2 and new_path[0] == path[0] and (new_path[-1] == path[-1]):
            return new_path
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        pass
    return path


def _reproduce(
    G: nx.DiGraph, p1: Individual, p2: Individual, cache: Optional[_BridgeCache] = None
) -> Individual:
    child = _crossover(G, p1, p2, cache=cache)
    child.solution = _mutate_detour(G, child.solution)
    child.solution = _mutate_rewire(G, child.solution)
    child.calculate_objective(G)
    return child


def _environment_select(
    R: List[Individual],
    popnum: int,
    directed: bool,
    jaccard_thresholds: Tuple[float, ...] = (0.6, 0.5, 0.4, 0.3),
) -> List[Individual]:
    F = _fast_non_dominated_sort(R)
    P: List[Individual] = []
    rank_idx = 1
    while rank_idx in F and F[rank_idx] and (len(P) < popnum):
        front = F[rank_idx]
        _crowding_distance_assignment(front)
        front.sort(key=lambda x: x.distance, reverse=True)
        seen_edges: set = set()
        unique_front: List[Individual] = []
        for ind in front:
            ed = ind.edge_set(directed)
            if ed not in seen_edges:
                seen_edges.add(ed)
                unique_front.append(ind)
        need = popnum - len(P)
        selected: List[Individual] = []
        for thresh in jaccard_thresholds:
            for ind in unique_front:
                if ind in selected:
                    continue
                ed = ind.edge_set(directed)
                too_similar = False
                for other in chain(P, selected):
                    if other.edge_set(directed) == ed:
                        too_similar = True
                        break
                    if compute_jaccard(ind.solution, other.solution, directed) > thresh:
                        too_similar = True
                        break
                if not too_similar:
                    selected.append(ind)
                    if len(selected) >= need:
                        break
            if len(selected) >= need:
                break
        if len(selected) < need:
            for ind in unique_front:
                if ind not in selected:
                    selected.append(ind)
                    if len(selected) >= need:
                        break
        P.extend(selected)
        rank_idx += 1
    return P


def get_paths_by_NSGAII(
    G: nx.DiGraph, src: str, dst: str, popnum: int = 50, generations: int = 20
) -> List[Individual]:
    P = _init_population(G, src, dst, popnum)
    if not P:
        return []
    directed = nx.is_directed(G)
    bridge_cache: _BridgeCache = {}
    F = _fast_non_dominated_sort(P)
    for front in F.values():
        _crowding_distance_assignment(front)
    for _ in range(generations):
        if len(P) < 2:
            break
        Q: List[Individual] = []
        while len(Q) < popnum:
            p1 = _binary_tournament_select(P)
            p2 = _binary_tournament_select(P)
            Q.append(_reproduce(G, p1, p2, cache=bridge_cache))
        R = P + Q
        P = _environment_select(R, popnum, directed)
    _fast_non_dominated_sort(P)
    rank_groups: Dict[int, List[Individual]] = defaultdict(list)
    for ind in P:
        rank_groups[ind.rank].append(ind)
    for front in rank_groups.values():
        _crowding_distance_assignment(front)
    seen: Dict[FrozenSet, Individual] = {}
    for ind in P:
        ed = ind.edge_set(directed)
        if ed not in seen or ind.rank < seen[ed].rank:
            seen[ed] = ind
    result = list(seen.values())
    result.sort(key=lambda x: (x.rank, -x.distance))
    return result
