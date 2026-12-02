#!/usr/bin/env python3
"""验证 A64 的手算拓扑、链路并集和 iBGP 选址，无需启动 Docker。"""

import ast
from itertools import combinations, count
from pathlib import Path
import random
import re
from runpy import run_path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE))

from mini_internet import IX_LOCATIONS, build_emulator as build_mini_internet  # noqa: E402
from seedemu.core import Emulator  # noqa: E402
from seedemu.layers import Base, Ebgp, Ibgp, Ospf, Routing  # noqa: E402
from seedemu.layers._bgp_metadata import get_bgp_sessions, get_mpls_ldp_intent  # noqa: E402
from topology_generator import ASN, build_emulator  # noqa: E402
from utilities import TopologyGenerator  # noqa: E402


def empty_scene(asn):
    """建立包含所需路由层和指定目标 AS 的空场景。"""
    emu, base, ebgp = Emulator(), Base(), Ebgp()
    for layer in (base, Routing(), ebgp, Ibgp(), Ospf()):
        emu.addLayer(layer)
    return emu, base, ebgp, base.createAutonomousSystem(asn)


def make_scene(site_count, *, existing_link=False, existing_rr=False, degrees=(8, 7, 3, 6, 2, 1),
               longitudes=(0, 1, 2, 10, 11, 12)):
    """按六站手算示例的坐标和邻居数声明真实 IX、边缘设备及私有会话。"""
    emu, base, ebgp, system = empty_scene(2)
    edges = []
    peers = count(120)
    inputs = zip("ABCDEF"[:site_count], longitudes, degrees)
    for ix, (name, lon, degree) in enumerate(inputs, start=100):
        base.createInternetExchange(ix, create_rs=False)
        router = system.createRouter(name).joinNetwork(f"ix{ix}").setGeo(0, lon, name)
        edges.append((router, ix))
        for _ in range(degree):
            peer = next(peers)
            base.createAutonomousSystem(peer).createRouter("border").joinNetwork(f"ix{ix}")
            ebgp.addPrivatePeering(ix, 2, peer)
    if existing_link:
        system.createNetwork("access_af")
        for name in ("A", "F"):
            system.getRouter(name).joinNetwork("access_af")
    if existing_rr:
        system.createBgpCluster("10.2.0.7")
        system.getRouter("A").joinBgpCluster("10.2.0.7").makeRouteReflector()
    return emu, system, TopologyGenerator(emu), edges


class PlanningTests(unittest.TestCase):
    """覆盖用户可复算的物理与控制面约束。"""

    def test_utility_functions_in_entrypoint(self):
        """每个工具函数都直接定义为生成器的方法，并在主入口的调用链中列出。"""
        names = re.findall(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*",
                           TopologyGenerator.topology_generate.__doc__, re.ASCII)
        documented = {name.removeprefix("TopologyGenerator.") for name in names}

        for path in sorted((HERE / "utilities").rglob("*.py")):
            with self.subTest(file=path.name):
                module = ast.parse(path.read_text(encoding="utf-8"))
                class_body = {member for node in module.body if isinstance(node, ast.ClassDef)
                              and node.name == "TopologyGenerator" for member in node.body}
                for node in ast.walk(module):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.assertIn(node, class_body, node.name)
                        self.assertIn(node.name, documented)

    def test_mini_passes_ix_edges_to_generator(self):
        """检查 mini 交给生成器的算法、种子、设备接入顺序和 IX。"""
        with patch.object(TopologyGenerator, "topology_generate", autospec=True) as generate:
            emu = build_mini_internet(hosts_per_as=0, algorithm="geo_des", topology_seed=0)
        base = emu.getLayer("Base")
        base.configure(emu)
        self.assertCountEqual([call.kwargs["asn"] for call in generate.call_args_list],
                              [2, 3, 4, 11, 12])
        for call in generate.call_args_list:
            self.assertEqual((call.kwargs["algorithm"], call.kwargs["seed"]), ("geo_des", 0))
            system = base.getAutonomousSystem(call.kwargs["asn"])
            edges = call.kwargs["edge_list"]
            self.assertEqual(system.getNetworks(), [])
            self.assertEqual([router.getName() for router, ix in edges], system.getRouters())
            for router, ix in edges:
                self.assertIs(router, system.getRouter(f"r{ix}"))
                self.assertEqual([i.getNet() for i in router.getInterfaces()],
                                 [base.getInternetExchange(ix).getPeeringLan()])

    def test_mini_dump_can_render_after_load(self):
        """载入 mini 场景时复用已登记的服务网，并保留指定汇聚站的实际 RR 配置。"""
        emu = build_mini_internet(hosts_per_as=0)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mini.bin"
            emu.dump(path)
            restored = Emulator().load(path)
        registered = restored.getRegistry().get("seedemu", "net", "000_svc")
        self.assertIs(restored.getServiceNetwork(), registered)
        restored.render()
        self.assertCountEqual(TopologyGenerator(restored).get_routing_report(2)["reflectors"],
                              ["e102c1", "e102c2"])

    def test_mini_internet_matches_b00_and_dual_plane_design(self):
        """保留 B00 对外会话，按五个 AS 的计数和坐标验证物理接线与真实 iBGP 配置。"""
        original = HERE.parents[1] / "internet/B00_mini_internet/mini_internet.py"
        b00 = run_path(str(original))["build_emulator"](hosts_per_as=0)
        emu = build_mini_internet(hosts_per_as=0)
        original_bgp, ebgp = b00.getLayer("Ebgp"), emu.getLayer("Ebgp")
        self.assertCountEqual(ebgp.getRsPeers(), original_bgp.getRsPeers())
        self.assertEqual(ebgp.getPrivatePeerings(), original_bgp.getPrivatePeerings())
        b00.render()
        emu.render()
        builder = TopologyGenerator(emu)
        # 各 IX 的外部会话数、Core IX、兼任汇聚的 IX、预期直接相邻的 IX 对。
        cases = {
            2: ({100: 3, 101: 1, 102: 3, 105: 1}, {100, 102}, {102},
                [(100, 102), (101, 102), (102, 105)]),
            3: ({100: 2, 103: 3, 104: 2, 105: 3}, {100, 103, 104, 105}, {100, 105},
                [(103, 105), (105, 104), (104, 100), (100, 103)]),
            4: ({100: 1, 102: 3, 104: 3}, {102, 104}, {102}, [(100, 102), (102, 104)]),
            11: ({102: 3, 105: 2}, {102, 105}, set(), [(102, 105)]),
            12: ({101: 3, 104: 3}, {101, 104}, set(), [(101, 104)]),
        }
        for asn, (counts, cores, aggregations, adjacencies) in cases.items():
            with self.subTest(asn=asn):
                system = emu.getLayer("Base").getAutonomousSystem(asn)
                original_as = b00.getLayer("Base").getAutonomousSystem(asn)
                plan = builder.get_plan(asn)
                sites = {p["ix_ids"][0]: p for p in plan["pops"].values()}
                self.assertEqual({ix: p["peer_count"] for ix, p in sites.items()}, counts)
                self.assertEqual({ix for ix, p in sites.items() if p["role"] == "core"}, cores)
                self.assertEqual({ix for ix, p in sites.items() if p["aggregation"]}, aggregations)
                links = []
                for ix in counts:
                    edge, c1, c2 = f"r{ix}", f"e{ix}c1", f"e{ix}c2"
                    links.extend(combinations([edge, c1, c2], 2))
                    for name in (edge, c1, c2):
                        self.assertEqual(system.getRouter(name).getGeo(), IX_LOCATIONS[ix])
                    peers = [s["peer_asn"] for s in get_bgp_sessions(system.getRouter(edge))
                             if s["kind"] == "ebgp"]
                    self.assertEqual(len(peers), counts[ix])
                    self.assertCountEqual(peers, [s["peer_asn"] for s in get_bgp_sessions(
                        original_as.getRouter(edge)) if s["kind"] == "ebgp"])
                # 对每对相邻站点，两个独立二端网络使用不同端点，可承受任一跨站网或核心失效。
                links.extend((f"e{a}c{n}", f"e{b}c{n}") for a, b in adjacencies for n in (1, 2))
                actual = [frozenset(r.getName() for r in system.getNetwork(net).getAssociations())
                          for net in system.getNetworks()]
                self.assertCountEqual(actual, map(frozenset, links))

                report = builder.get_routing_report(asn)
                rr = set(report["reflectors"])
                mode = "route-reflector" if asn in (2, 3) else "full-mesh"
                self.assertEqual(report["mode"], mode)
                expected_rrs = {2: {"e102c1", "e102c2"}, 3: {"e100c1", "e105c2"}}
                self.assertEqual(rr, expected_rrs.get(asn, set()))
                loopbacks = {n: str(system.getRouter(n).getLoopbackAddress())
                             for n in system.getRouters()}
                for n in loopbacks:
                    peers = loopbacks.keys() - {n} if n in rr or not rr else rr
                    self.assertCountEqual(
                        [s["peer_address"] for s in get_bgp_sessions(system.getRouter(n))
                         if s["kind"] == "ibgp"], [loopbacks[p] for p in peers])

    def test_mini_internet_mpls_and_aggregation_rr(self):
        """五个 transit AS 启用 MPLS，自动 RR 和全互联均可渲染，LDP 仅覆盖内部接口。"""
        emu = build_mini_internet(hosts_per_as=0, mpls=True)
        emu.render()
        builder = TopologyGenerator(emu)
        for asn in (2, 3, 4, 11, 12):
            with self.subTest(asn=asn):
                system = emu.getLayer("Base").getAutonomousSystem(asn)
                self.assertEqual(system.getCoreForwarding(), "mpls")
                report = builder.get_routing_report(asn)
                self.assertEqual(set(report["reflectors"]), {
                    2: {"e102c1", "e102c2"}, 3: {"e100c1", "e105c2"}
                }.get(asn, set()))
                cores = builder.get_plan(asn)["cores"]
                self.assertEqual({r["plane"] for r in cores.values()}, {1, 2})
                for name in system.getRouters():
                    router = system.getRouter(name)
                    self.assertEqual(router.getRoutingBackend(), "frr")
                    names = {i.getNet().getName() for i in router.getInterfaces()}
                    internal = names.intersection(system.getNetworks())
                    self.assertTrue(internal)
                    self.assertEqual(set(get_mpls_ldp_intent(router)["interfaces"]), internal)

    def test_default_ebgp_distribution(self):
        """核对默认六站的 21 个 stub、单核心情况下的上联和五条实际站间邻接。"""
        emu, builder = build_emulator()
        plan = builder.get_plan(ASN)
        ebgp = emu.getLayer("Ebgp")
        expected = {200: list(range(220, 232)), 201: list(range(232, 237)),
                    202: [237], 203: [238], 204: [239], 205: [240]}
        self.assertEqual(set(ebgp.getPrivatePeerings()),
                         {(ix, ASN, peer) for ix, peers in expected.items() for peer in peers})
        self.assertFalse(ebgp.getRsPeers())
        self.assertEqual({p["ix_ids"][0]: p["peer_count"] for p in plan["pops"].values()},
                         {ix: len(peers) for ix, peers in expected.items()})
        self.assertEqual({p["label"] for p in plan["pops"].values() if p["role"] == "core"},
                         {"Chengdu"})
        sites = plan["pops"]
        uplinks = {p["label"]: [sites[target]["label"] for target in p["core_uplinks"]]
                   for p in sites.values() if p["aggregation"]}
        self.assertEqual(uplinks, {"Hangzhou": ["Chengdu"], "Xian": ["Chengdu"]})
        pop_edges = {frozenset(sites[link[end]]["label"] for end in ("left", "right"))
                     for link in plan["pop_links"]}
        self.assertEqual(pop_edges, {frozenset(pair) for pair in (
            ("Shanghai", "Hangzhou"), ("Guangzhou", "Hangzhou"), ("Hangzhou", "Chengdu"),
            ("Chengdu", "Xian"), ("Xian", "Beijing"),
        )})
        self.assertEqual(len(plan["links"]), 28)

    def test_default_reflectors_and_rendered_sessions(self):
        """西安和杭州汇聚站各有一台 RR，服务全体 client，RR 之间建立普通 iBGP。"""
        emu, builder = build_emulator()
        emu.render()
        report = builder.get_routing_report(ASN)
        system = emu.getLayer("Base").getAutonomousSystem(ASN)
        reflectors = {"e202c1", "e205c2"}
        self.assertEqual(set(report["reflectors"]), reflectors)
        routers = {name: system.getRouter(name) for name in system.getRouters()}
        self.assertEqual(len(routers), 18)
        by_loopback = {str(router.getLoopbackAddress()): name for name, router in routers.items()}
        for name, router in routers.items():
            expected = (routers.keys() - {name}) if name in reflectors else reflectors
            sessions = [s for s in get_bgp_sessions(router) if s["kind"] == "ibgp"]
            self.assertEqual(len(sessions), len(expected), name)
            self.assertCountEqual(report["peers"][name], expected)
            peer_roles = {by_loopback[s["peer_address"]]: s["route_reflector_client"]
                          for s in sessions}
            self.assertEqual(peer_roles, {peer: name in reflectors and peer not in reflectors
                                          for peer in expected}, name)

    def test_first_twofold_drop(self):
        """从高到低只取首个倍数落差；同分不拆组，全零和无分界时保留全体。"""
        cases = (
            ((1, 12, 5, 1, 1, 1), {"B"}, (12, 5)),  # 12→5 先于比例更大的 5→1。
            ((12, 9, 4, 2), {"A", "B"}, (9, 4)),   # 12→9 相差 3，但未到两倍。
            ((8, 8, 4, 4), {"A", "B"}, (8, 4)),    # 恰好两倍，两侧同分组不拆开。
            ((7, 6, 4, 3), set("ABCD"), None),     # 会话数不同但相邻都小于两倍。
            ((5, 5, 5), set("ABC"), None),
            ((0, 0, 0), set("ABC"), None),
            ((0, 2, 0, 3), {"B", "D"}, (2, 0)),    # 正值降至零产生边界。
            ((5, 12), {"B"}, (12, 5)),
            ((6,), {"A"}, None),
        )
        for counts, expected, cut in cases:
            with self.subTest(counts=counts):
                edges = {name: dict(lat=0, lon=i, peer_count=degree, label=name)
                         for i, (name, degree) in enumerate(zip("ABCDEF", counts))}
                plan = TopologyGenerator.topologyGenerator({"edges": edges})
                self.assertEqual({site["label"] for site in plan["pops"].values()
                                  if site["role"] == "core"}, expected)
                self.assertEqual(plan["core_neighbor_cut"],
                                 {"upper": cut[0], "lower": cut[1]} if cut else None)
                self.assertEqual(plan["all_peer_counts_zero"], not any(counts))

    def test_ds3_uses_all_sites_without_changing_core_roles(self):
        """固定两组地理位置改变会话，B、E 可兼不同主角色；DS3 不得反向晋升。"""
        # B 和 E 分别处在两组地理位置的中心，应始终被同一 DS3 求解选中。
        for counts, expected_cores in (
            ((12, 5, 1, 1, 1, 1), {"A"}),
            ((1, 12, 1, 1, 5, 1), {"B"}),
            ((12, 9, 1, 1, 1, 1), {"A", "B"}),
        ):
            with self.subTest(counts=counts):
                edges = {name: dict(lat=0, lon=lon, peer_count=degree, label=name)
                         for name, lon, degree in zip("ABCDEF", (0, 1, 2, 10, 11, 12), counts)}
                plan = TopologyGenerator.topologyGenerator({"edges": edges})
                sites = plan["pops"]
                self.assertEqual({p["label"] for p in sites.values() if p["aggregation"]},
                                 {"B", "E"})
                self.assertEqual({p["label"] for p in sites.values() if p["role"] == "core"},
                                 expected_cores)

    def test_geographic_core_ring(self):
        """跨越日期变更线按大圆距离择邻，等距按站点 ID；一、二、三站均无重复边。"""
        # A 到 B、C 等距，C 的站点 ID 较小。六站依次访问 A、C、B、E、D、F。
        points = [(79, 179), (80, 178), (80, -180), (81, -179), (81, 176), (82, 175)]
        for size, ring in (
            (1, []), (2, ["AB"]), (3, ["AC", "CB", "BA"]),
            (6, ["AC", "CB", "BE", "ED", "DF", "FA"]),
        ):
            with self.subTest(size=size):
                edges = {name: dict(lat=lat, lon=lon, peer_count=1, label=name)
                         for name, (lat, lon) in zip("ABCDEF", points[:size])}
                plan = TopologyGenerator.topologyGenerator({"edges": edges})
                sites = plan["pops"]
                self.assertEqual((plan["algorithm"], plan["seed"]), ("geo_des", None))
                self.assertTrue(all(p["role"] == "core" for p in sites.values()))
                actual = [frozenset(sites[link[key]]["label"] for key in ("left", "right"))
                          for link in plan["pop_links"]]
                self.assertCountEqual(actual, map(frozenset, ring))
                for link in plan["pop_links"]:
                    self.assertIn("core-ring", link["reasons"])
                    self.assertNotIn("core-chord", link["reasons"])
                for site in sites.values():
                    if site["aggregation"]:
                        neighbors = {name for pair in ring if site["label"] in pair
                                     for name in pair if name != site["label"]}
                        uplinks = [sites[target]["label"] for target in site["core_uplinks"]]
                        self.assertCountEqual(uplinks, neighbors)

    def test_seeded_chords_and_opening_costs(self):
        """同 AS、算法和 seed 可复现；候选弦可选可不选，随机开设代价保持在基准范围内。"""
        edges = {name: dict(lat=0, lon=lon, label=name, peer_count=2)
                 for name, lon in zip("ABCDEF", (0, 1, 20, 21, 40, 41))}
        baseline = TopologyGenerator.topologyGenerator({"edges": edges}, asn=2)
        base_cost = baseline["lambda_km"]
        self.assertEqual(baseline["site_opening_costs_km"],
                         dict.fromkeys(baseline["pops"], base_cost))
        ring = {(link["left"], link["right"]) for link in baseline["pop_links"]}
        candidates = set(combinations(sorted(baseline["pops"]), 2)) - ring
        observed = []
        rng_state = random.getstate()
        for seed in range(16):
            plan = TopologyGenerator.topologyGenerator(
                {"edges": edges}, algorithm="geo_des", asn=2, seed=seed)
            self.assertEqual(plan["seed"], seed)
            self.assertEqual(plan["lambda_km"], base_cost)
            costs = plan["site_opening_costs_km"]
            self.assertEqual(costs.keys(), baseline["pops"].keys())
            self.assertTrue(all(0.85 * base_cost <= cost <= 1.15 * base_cost
                                for cost in costs.values()))
            # 三个相隔甚远的站点对内部分别只差 1°，DS3 应在每对中开设较便宜的一站。
            sites = plan["pops"]
            by_label = {site["label"]: key for key, site in sites.items()}
            cheaper = {min((by_label[a], by_label[b]), key=costs.get)
                       for a, b in ("AB", "CD", "EF")}
            self.assertEqual({key for key, site in sites.items() if site["aggregation"]}, cheaper)
            links = {(link["left"], link["right"]): link["reasons"] for link in plan["pop_links"]}
            self.assertEqual(len(links), len(plan["pop_links"]))
            self.assertEqual({pair for pair, reasons in links.items() if "core-ring" in reasons},
                             ring)
            chords = {pair for pair, reasons in links.items() if "core-chord" in reasons}
            self.assertEqual(set(links) - ring, chords)
            self.assertLessEqual(chords, candidates)
            observed.append(chords)
            if seed == 0:
                reversed_edges = dict(reversed(edges.items()))
                self.assertEqual(plan, TopologyGenerator.topologyGenerator(
                    {"edges": reversed_edges}, asn=2, seed=0))
                self.assertNotEqual(costs, baseline["site_opening_costs_km"])
                other = TopologyGenerator.topologyGenerator({"edges": edges}, asn=3, seed=0)
                self.assertNotEqual(costs, other["site_opening_costs_km"])
        self.assertEqual(random.getstate(), rng_state)
        self.assertEqual(set.union(*observed), candidates)
        self.assertFalse(set.intersection(*observed))
        self.assertTrue(any(0 < len(chords) < len(candidates) for chords in observed))

    def test_builder_dispatch_and_seed_identity(self):
        """另一注册算法可复用平面展开和建网；重试复用原计划，更改算法或种子需新场景。"""
        _, system, builder, edges = make_scene(2)
        with self.assertRaisesRegex(ValueError, "unknown-test"):
            builder.topology_generate(2, edge_list=edges, algorithm="unknown-test")
        self.assertEqual(system.getNetworks(), [])
        self.assertEqual(system.getRouters(), ["A", "B"])

        def connect_pair(sites, internal_locations, *, asn, algorithm, seed):
            """记录两个站点之间的邻接，用于验证其他算法的调用约定。"""
            self.assertEqual((asn, algorithm, seed), (2, "pair", 0))
            for site in sites.values():
                site.update(role="core", aggregation=False)
            left, right = sorted(sites)
            return {"pop_links": [dict(left=left, right=right, reasons=["test-pair"])]}

        with patch.dict(TopologyGenerator.POP_ALGORITHMS, pair=connect_pair):
            for order in (edges, list(reversed(edges))):
                result = builder.topology_generate(2, edge_list=order, algorithm="pair", seed=0)
                self.assertIs(result, system)
            plan = builder.get_plan(2)
            self.assertEqual((plan["algorithm"], plan["seed"]), ("pair", 0))
            self.assertEqual(plan["pop_links"][0]["reasons"], ["test-pair"])
            self.assertEqual(len(system.getNetworks()), 8)
            for algorithm, seed in [("pair", None), ("geo_des", 0)]:
                with self.assertRaises(ValueError):
                    builder.topology_generate(2, edge_list=edges, algorithm=algorithm, seed=seed)
            self.assertEqual(builder.get_plan(2), plan)

    def test_six_sites_and_existing_link_union(self):
        """旧 A–F 专线只进入并集，六站的角色、7 条站间边和 32 条设备边均可复现。"""
        plans = []
        for existing in (False, True):
            emu, system, builder, edges = make_scene(6, existing_link=existing)
            old = system.getNetwork("access_af") if existing else None
            for _ in range(2):
                result = builder.topology_generate(2, edge_list=edges)
                self.assertIs(result, system)
                self.assertEqual(len(system.getRouters()), 18)
                self.assertEqual(len(system.getNetworks()), 32 + int(existing))
            plan = builder.get_plan(2)
            self.assertEqual(len(plan["links"]), 32)
            sites = plan["pops"]
            self.assertEqual({p["label"] for p in sites.values() if p["aggregation"]}, {"B", "E"})
            self.assertEqual({p["label"]: p["peer_count"] for p in sites.values()},
                             dict(zip("ABCDEF", (8, 7, 3, 6, 2, 1))))
            self.assertEqual({p["label"] for p in sites.values() if p["role"] == "core"},
                             {"A", "B", "D"})
            pairs = {tuple(sorted((sites[link["left"]]["label"], sites[link["right"]]["label"])))
                     for link in plan["pop_links"]}
            self.assertEqual(pairs, {("A", "B"), ("A", "D"), ("B", "D"), ("B", "C"),
                                     ("B", "E"), ("D", "E"), ("E", "F")})
            self.assertAlmostEqual(plan["lambda_km"], 222.39, places=2)
            self.assertEqual(len({link["network"] for link in plan["links"]}), 32)
            if existing:
                emu.render()
                self.assertIs(system.getNetwork("access_af"), old)
                self.assertEqual({node.getName() for node in old.getAssociations()}, {"A", "F"})
            plans.append(plan)
        self.assertEqual(plans[0], plans[1])

    def test_pool_default_override_and_overlap(self):
        """复算 AS64 默认池和大 ASN 后备池，核对显式小池、覆盖顺序及避让。"""
        cases = (
            (64, None, None, 2, ["10.64.1.0/24", "10.64.2.0/24", "10.64.3.0/24"]),
            (64512, None, None, 1, ["10.128.1.0/24"]),
            (64, "10.97.100.0/22", None, 1, ["10.97.100.0/24"]),
            (64, "10.98.0.0/16", "10.99.2.0/24", 1, ["10.99.2.0/24"]),
            (64, None, "10.64.0.0/16", 2, ["10.64.3.0/24", "10.64.5.0/24", "10.64.6.0/24"]),
        )
        for asn, ctor_pool, call_pool, planes, expected in cases:
            with self.subTest(asn=asn, constructor=ctor_pool, call=call_pool):
                emu, base, _, system = empty_scene(asn)
                base.createInternetExchange(200, create_rs=False)
                edge = system.createRouter("entry").joinNetwork("ix200", "10.200.0.42")
                edge.setGeo(10, 20)
                if call_pool == "10.64.0.0/16":
                    base.createAutonomousSystem(3).createNetwork("campus", "10.64.1.128/25")
                    system.createNetwork("management", "10.64.2.0/24")
                    base.createInternetExchange(210, prefix="10.64.4.0/24", create_rs=False)
                builder = TopologyGenerator(emu, internal_pool=ctor_pool)
                builder.topology_generate(asn, edge_list=[(edge, 200)], plane_num=planes,
                                          internal_pool=call_pool)
                effective_pool = call_pool or ctor_pool
                result = TopologyGenerator(emu).topology_generate(
                    asn, edge_list=[(edge, 200)], plane_num=planes, internal_pool=effective_pool)
                self.assertIs(result, system)
                plan = builder.get_plan(asn)
                self.assertEqual([link["prefix"] for link in plan["links"]], expected)
                self.assertEqual([str(system.getNetwork(link["network"]).getPrefix())
                                  for link in plan["links"]], expected)
                self.assertEqual(set(plan["cores"]), {f"e200c{n}" for n in range(1, planes + 1)})

    def test_pool_capacity_before_writes(self):
        """单个 /24 无法满足双平面三条专线，过小或不足的池不得部分落地。"""
        emu, base, _, system = empty_scene(64)
        base.createInternetExchange(200, create_rs=False)
        edge = system.createRouter("entry").joinNetwork("ix200").setGeo(10, 20)
        builder = TopologyGenerator(emu)
        for pool in ("10.80.0.0/24", "10.80.0.0/25"):
            with self.subTest(pool=pool):
                with self.assertRaisesRegex(ValueError, "/24"):
                    builder.topology_generate(64, edge_list=[(edge, 200)], internal_pool=pool)
                self.assertEqual(system.getRouters(), ["entry"])
                self.assertEqual(system.getNetworks(), [])

    def test_core_names_follow_ix_and_plane(self):
        """同址选最小 IX 命名，异地采用本站 IX，重名只影响对应的核心。"""
        emu, base, _, system = empty_scene(64)
        for ix in (200, 201, 202):
            base.createInternetExchange(ix, create_rs=False)
        oak = system.createRouter("oak").joinNetwork("ix202").joinNetwork("ix200").setGeo(1, 1)
        ash = system.createRouter("ash").joinNetwork("ix201").setGeo(2, 2)
        reserved = system.createHost("e200c1")
        builder = TopologyGenerator(emu)
        edges = [(oak, 202), (ash, 201), (oak, 200)]
        for order in (edges, list(reversed(edges))):
            builder.topology_generate(64, edge_list=order)
            by_edge = {tuple(pop["edges"]): pop for pop in builder.get_plan(64)["pops"].values()}
            self.assertEqual(by_edge[("oak",)]["ix_ids"], [200, 202])
            self.assertEqual(by_edge[("oak",)]["cores"], ["e200c1x1", "e200c2"])
            self.assertEqual(by_edge[("ash",)]["cores"], ["e201c1", "e201c2"])
            self.assertIs(system.getHost("e200c1"), reserved)

    def test_rr_threshold_and_existing_design(self):
        """三站采用全互联，四站选择汇聚站 RR；显式全互联和已有 RR 配置优先。"""
        for size, policy, expected in (
            (3, "auto", 0), (4, "auto", 2),
            (4, "full-mesh", 0), (4, "existing-rr", 1),
        ):
            with self.subTest(size=size, policy=policy):
                emu, system, builder, edges = make_scene(size, existing_rr=policy == "existing-rr")
                if policy == "full-mesh":
                    system.setIbgpMode("full-mesh")
                builder.topology_generate(2, edge_list=edges)
                emu.render()
                report = builder.get_routing_report(2)
                self.assertEqual(report["mode"], "route-reflector" if expected else "full-mesh")
                self.assertEqual(len(report["reflectors"]), expected)
                self.assertEqual(len(report["participants"]), 3 * size)
                if policy == "auto" and expected:
                    plan = builder.get_plan(2)
                    for rr in report["reflectors"]:
                        self.assertTrue(plan["pops"][plan["cores"][rr]["pop"]]["aggregation"])
                if policy == "existing-rr":
                    self.assertEqual(report["reflectors"], ["A"])
                    for name in report["participants"]:
                        self.assertEqual(system.getRouter(name).getBgpClusterId(), "10.2.0.7")

    def test_single_aggregation_needs_two_local_planes(self):
        """mini AS2 仅西安承担汇聚；一台站内核心无法承载两个不同的 RR。"""
        emu, system, builder, edges = make_scene(4)
        for (router, _), ix in zip(edges, (100, 101, 102, 105)):
            router.setGeo(*IX_LOCATIONS[ix])
        original_routers = set(system.getRouters())
        with self.assertRaises(ValueError):
            builder.topology_generate(2, plane_num=1, edge_list=edges)
        self.assertEqual(set(system.getRouters()), original_routers)
        self.assertEqual(system.getNetworks(), [])

    def test_three_aggregations_seeded_choice_and_single_plane(self):
        """三组地理站点产生三处汇聚，种子 42 选择首末两站，单平面各使用 c1。"""
        emu, _, builder, edges = make_scene(
            6, longitudes=(0, 0.1, 50, 50.1, 100, 100.1))
        builder.topology_generate(2, plane_num=1, edge_list=list(reversed(edges)))
        plan = builder.get_plan(2)
        candidates = sorted(min(site["ix_ids"]) for site in plan["pops"].values()
                            if site["aggregation"])
        self.assertEqual(len(candidates), 3)
        emu.render()
        report = builder.get_routing_report(2)
        # Random(42).sample 从三个有序候选中抽出第 3 和第 1 站。
        self.assertCountEqual(report["reflectors"], [f"e{ix}c1" for ix in candidates[::2]])


if __name__ == "__main__":
    unittest.main()
