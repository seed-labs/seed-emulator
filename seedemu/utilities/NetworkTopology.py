"""Plan PoP adjacencies and per-plane router links within an AS."""

import json
import math
import re
from abc import ABC, abstractmethod
from collections import defaultdict
from functools import lru_cache
from importlib import resources
from itertools import combinations
from random import Random
from statistics import median


class NetworkTopology(ABC):
    """Plan an AS's physical topology from its edge routers and locations."""

    algorithm = None

    def generate(self, snapshot: dict, plane_num: int = 2,
                 topologySeed: int | None = None) -> dict:
        """Build a physical topology plan from a reusable snapshot.

        The edges mapping is keyed by router name. Each entry contains lat, lon,
        and ix_weights, a mapping from attached IX IDs to nonnegative integer
        weights. The optional label names the city. The snapshot can also
        include asn, internal router coordinates in internal_locations, and
        names already in use in reserved_names.
        """
        if type(plane_num) is not int or plane_num < 1:
            raise ValueError("plane_num must be a positive integer")
        if topologySeed is not None and type(topologySeed) is not int:
            raise ValueError("topologySeed must be an integer or None")
        sites = self._group_sites(snapshot["edges"])
        internal = [self._site_location(*point)
                    for point in snapshot.get("internal_locations", ())]
        plan = self._plan_pops(sites, internal, asn=snapshot.get("asn"), seed=topologySeed)
        sites = plan.get("pops", sites)
        occupied = set(snapshot.get("reserved_names", ())) | set(snapshot["edges"])
        cores, links = self._expand_planes(sites, plan["pop_links"], plane_num, occupied)
        return {
            **plan, "pops": sites, "cores": cores, "links": links, "plane_num": plane_num,
            "has_aggregation_layer": any(site["aggregation"] for site in sites.values()),
            "algorithm": self.algorithm or type(self).__name__,
            "seed": plan.get("seed", topologySeed),
        }

    @abstractmethod
    def _plan_pops(self, sites, internal_locations, *, asn, seed):
        """Plan PoPs and their adjacencies from the grouped IX attachments.

        Each entry in pop_links identifies an undirected link by its left and
        right site IDs. Return a pops mapping when the model supplies its own
        sites. A site without IX attachments supplies a core_prefix for naming
        its per-plane routers. A model may also return its effective seed.
        """

    @staticmethod
    def _site_location(lat, lon):
        """Normalize valid coordinates to six decimals.

        Use a single representation for poles, the date line, and signed zero.
        """
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"Invalid latitude or longitude ({lat}, {lon})")
        lat, lon = round(lat, 6), round(lon, 6)
        if abs(lat) == 90:
            lon = 0.0
        elif lon == 180:
            lon = -180.0
        return lat or 0.0, lon or 0.0

    @classmethod
    def _group_sites(cls, edges):
        """Group colocated edge routers and count each IX once per site."""
        sites = {}
        for name, data in sorted(edges.items()):
            lat, lon = cls._site_location(data["lat"], data["lon"])
            site_id = f"{lat:.6f},{lon:.6f}"
            site = sites.setdefault(site_id, {
                "lat": lat, "lon": lon, "label": "", "edges": [], "ix_weights": {},
                "cores": [], "core_uplinks": [], "aggregation_pop": None,
            })
            if not data["ix_weights"]:
                raise ValueError(f"Edge router {name} has no IX attachments")
            for ix, weight in data["ix_weights"].items():
                if type(weight) is not int or weight < 0:
                    raise ValueError(f"The weight of IX{ix} must be a nonnegative integer")
                if site["ix_weights"].setdefault(ix, weight) != weight:
                    raise ValueError(f"IX{ix} has conflicting weights at site {site_id}")
            site["edges"].append(name)
            if not site["label"] and data.get("label"):
                site["label"] = str(data["label"])
        for site in sites.values():
            site["ix_ids"] = sorted(site["ix_weights"])
            site["pop_weight"] = sum(site["ix_weights"].values())
        return dict(sorted(sites.items()))

    @staticmethod
    def distance_km(a, b):
        """Compute haversine distance in kilometers.

        Each point is a (latitude, longitude) pair in degrees.
        """
        lat_a, lat_b = math.radians(a[0]), math.radians(b[0])
        delta_lon = math.radians(math.remainder(b[1] - a[1], 360.0))
        h = (math.sin((lat_b - lat_a) / 2) ** 2
             + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2)
        h = min(1.0, max(0.0, h))
        return 2 * 6371.0088 * math.atan2(math.sqrt(h), math.sqrt(1 - h))

    @staticmethod
    def _expand_planes(sites, site_links, plane_num, occupied):
        """Expand site links into per-plane core routers and physical links."""
        cores = {}
        links = []

        for site_id, site in sites.items():
            # IX sites use the lowest attached IX ID; internal sites supply a prefix.
            prefix = f"e{site['ix_ids'][0]}c" if site["ix_ids"] else site["core_prefix"]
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


class DS3Topology(NetworkTopology):
    """Classify PoPs by IX weight and choose aggregation sites with DS3."""

    algorithm = "ds3"

    def __init__(self, *, alpha: float = 0.5, beta: float = 0.8):
        """Set the parameters for seeded Waxman sampling.

        The probability of a link is beta * exp(-d / (alpha * L)), where d
        is the pair's great-circle distance and L is the greatest distance
        between core sites.
        """
        if not math.isfinite(alpha) or alpha <= 0:
            raise ValueError("Waxman alpha must be finite and positive")
        if not 0 <= beta <= 1:
            raise ValueError("Waxman beta must be in [0, 1]")
        self.alpha = alpha
        self.beta = beta

    def _plan_pops(self, sites, internal_locations, *, asn, seed):
        """Assign site roles, select aggregation sites, and connect the PoPs."""
        if not sites:
            raise ValueError("At least one edge router must be attached to an IX")
        cores, cut = self._classify_core_pops(sites)
        positions = [(site["lat"], site["lon"]) for site in sites.values()]
        scale, distances = self._distance_scale(positions, internal_locations)
        opening_cost = 2 * scale
        representatives = set()
        if len(sites) >= 3:
            selected = self._ds3(distances, scale, opening_cost)
            representatives = {site for index, site in enumerate(sites) if index in selected}

        indices = {site: index for index, site in enumerate(sites)}

        def distance(a, b):
            """Look up the great-circle distance between two sites."""
            return distances[indices[a]][indices[b]]

        if seed is None:
            reasons = self._core_ring(cores, distance)
        else:
            rng = Random(f"{asn}:ds3:{seed}:waxman")
            reasons = self._waxman_links(cores, distance, rng)
        self._attach_sites(sites, cores, representatives, distance, reasons)
        return {
            "pop_links": [{"left": a, "right": b, "reasons": sorted(causes)}
                          for (a, b), causes in sorted(reasons.items())],
            "scale_km": scale, "lambda_km": opening_cost,
            "core_weight_cut": cut,
        }

    @staticmethod
    def _classify_core_pops(sites):
        """Use the first twofold drop in descending weights as the core cutoff.

        If there is no such drop, classify every site as core.
        """
        levels = sorted({site["pop_weight"] for site in sites.values()}, reverse=True)
        for upper, lower in zip(levels, levels[1:]):
            if upper >= 2 * lower:
                cores = {name for name, site in sites.items() if site["pop_weight"] >= upper}
                return cores, {"upper": upper, "lower": lower}
        return set(sites), None

    @classmethod
    def _distance_scale(cls, pop_positions, internal_positions):
        """Return the median nearest-neighbor distance and the PoP distances."""
        # Keep PoPs first so matrix indices follow the site order.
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

    @classmethod
    def _ds3(cls, distances, scale, opening_cost):
        """Solve the infinity-norm DS3 linear program.

        Among optimal solutions, maximize the weight of each candidate site
        in turn, fixing earlier sites' weights to break ties in site order.
        """
        import numpy as np
        from scipy import sparse

        size = len(distances)
        assignments = size * size
        rows = np.arange(assignments)
        # Assignments Z[i, j] in row-major order precede the site bounds t[i].
        objective = np.r_[np.asarray(distances).ravel(), np.full(size, opening_cost)] / scale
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
        """Solve the linear program and report the solver's errors."""
        import numpy as np
        from scipy.optimize import linprog

        result = linprog(cost, A_ub=upper, b_ub=np.zeros(upper.shape[0]), A_eq=equal,
                         b_eq=rhs, bounds=bounds, method="highs")
        if not result.success:
            raise ValueError(f"DS3 could not select aggregation sites: {result.message}")
        return result

    @staticmethod
    def _core_ring(cores, distance):
        """Build a nearest-neighbor ring from the lowest core site ID."""
        remaining = set(cores)
        first = current = min(remaining)
        remaining.remove(first)
        reasons = {}
        while remaining:
            successor = min(remaining, key=lambda other: (distance(current, other), other))
            reasons[tuple(sorted((current, successor)))] = {"core-ring"}
            remaining.remove(successor)
            current = successor
        if len(cores) >= 3:
            reasons[tuple(sorted((current, first)))] = {"core-ring"}
        return reasons

    def _waxman_links(self, cores, distance, rng):
        """Sample core links and join components by their shortest links."""
        candidates = [(distance(a, b), a, b) for a, b in combinations(sorted(cores), 2)]
        if not candidates:
            return {}
        max_distance = max(d for d, _, _ in candidates)
        parent = {site: site for site in cores}

        def component(site):
            """Find the component root and compress the search path."""
            while parent[site] != site:
                parent[site] = parent[parent[site]]
                site = parent[site]
            return site

        reasons = {}
        for d, a, b in candidates:
            probability = self.beta * math.exp(-(d / max_distance) / self.alpha)
            if rng.random() < probability:
                reasons[a, b] = {"waxman"}
                parent[component(a)] = component(b)

        for _, a, b in sorted(candidates):
            left, right = component(a), component(b)
            if left != right:
                reasons[a, b] = {"connectivity-repair"}
                parent[left] = right
        return reasons

    @staticmethod
    def _attach_sites(sites, cores, representatives, distance, reasons):
        """Attach local and aggregation sites and record each link's roles."""
        for site, data in sites.items():
            data["role"] = "core" if site in cores else "local"
            data["aggregation"] = site in representatives
            if site not in cores:
                if len(sites) == 2:
                    target = next(iter(cores))
                    cause = "local-core"
                else:
                    target = min(representatives, key=lambda other: (distance(site, other), other))
                    data["aggregation_pop"] = target
                    cause = "local-aggregation"
                # Local aggregation requires no inter-site link.
                if target != site:
                    reasons.setdefault(tuple(sorted((site, target))), set()).add(cause)
            if site in representatives:
                # Core PoPs can reuse backbone links for aggregation uplinks.
                def priority(other):
                    """Rank uplinks by reuse, then distance and site ID."""
                    pair = tuple(sorted((site, other)))
                    prefer_existing = site in cores and pair in reasons
                    return (not prefer_existing, distance(site, other), other)

                data["core_uplinks"] = sorted(cores - {site}, key=priority)[:2]
                for target in data["core_uplinks"]:
                    pair = tuple(sorted((site, target)))
                    reasons.setdefault(pair, set()).add("aggregation-core")


class TopoHubTopology(NetworkTopology):
    """Map IX-facing sites onto an existing geographic topology from TopoHub."""

    algorithm = "topohub"

    # TopoHub drops the original SNDlib XML nodes.coordinatesType attribute.
    # These SNDlib 1.0 networks explicitly declare geographical coordinates.
    _GEOGRAPHIC_SNDLIB = frozenset((
        "abilene", "brain", "cost266", "dfn-bwin", "dfn-gwin", "geant", "germany50",
        "india35", "janos-us", "janos-us-ca", "nobel-eu", "nobel-germany",
        "nobel-us", "pdh", "polska",
    ))

    def __init__(self, *, dataset: str | None = None, external_pop_num: int = 0,
                 mapAlgorithm: str | dict[int | str, int | str] | None = None, seed: int = 42):
        """Select a dataset by key or exact PoP count and configure IX mapping.

        A positive external_pop_num selects a complete CAIDA or Topology Zoo
        graph. Explicit keys also support backbone and geographic SNDlib graphs.
        The default 'degree' pairs heavier IX sites with higher-degree PoPs.
        'random' samples distinct PoPs uniformly. A dictionary assigns each IX
        ID to an original dataset node ID. Co-located IXs share one assignment.
        A call-level topologySeed overrides seed for random choices.
        """
        if type(external_pop_num) is not int or external_pop_num < 0:
            raise ValueError("external_pop_num must be a nonnegative integer")
        if (dataset is not None) == (external_pop_num > 0):
            raise ValueError("Specify either dataset or a positive external_pop_num")
        if dataset is not None:
            if not isinstance(dataset, str) or not re.fullmatch(
                r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)+[A-Za-z0-9][A-Za-z0-9._-]*", dataset
            ):
                raise ValueError("dataset must be a TopoHub key such as topozoo/Abilene")
            family, _, name = dataset.partition("/")
            if family == "sndlib" and name not in self._GEOGRAPHIC_SNDLIB:
                raise ValueError(f"{dataset!r} does not declare geographic coordinates")
            if family not in ("topozoo", "caida", "backbone", "sndlib"):
                raise ValueError(f"PoPs need a geographic TopoHub dataset, got {dataset!r}")
        self.ix_to_node = None
        if isinstance(mapAlgorithm, dict):
            self.map_algorithm = "custom"
            self.ix_to_node = {}
            for ix, node in mapAlgorithm.items():
                if not isinstance(ix, (int, str)) or not str(ix).isdecimal():
                    raise ValueError(f"Expected a nonnegative IX ID, got {ix!r}")
                if type(node) not in (int, str) or node == "":
                    raise ValueError(f"IX{ix} needs an integer or string TopoHub node ID")
                ix = int(ix)
                if ix in self.ix_to_node:
                    raise ValueError(f"IX{ix} appears twice in the explicit mapping")
                self.ix_to_node[ix] = str(node)
        elif mapAlgorithm in (None, "degree", "random"):
            self.map_algorithm = mapAlgorithm or "degree"
        else:
            raise ValueError("mapAlgorithm must be None, 'degree', 'random' or an IX-to-node dict")
        if type(seed) is not int:
            raise ValueError("seed must be an integer")
        self.dataset = dataset
        self.external_pop_num = external_pop_num
        self.seed = seed

    @classmethod
    def _read_graph(cls, graph):
        """Build geographic sites and their original undirected station adjacencies."""
        if graph["directed"] or graph["multigraph"]:
            raise ValueError("Expected a simple undirected PoP topology")
        sites = {}
        for node in graph["nodes"]:
            site_id = str(node["id"])
            if site_id in sites:
                raise ValueError(f"Duplicate PoP ID {site_id!r}")
            lon, lat = node["pos"]
            lat, lon = cls._site_location(lat, lon)
            sites[site_id] = {
                "lat": lat, "lon": lon, "label": node.get("name") or site_id,
                "source_id": node["id"], "source_name": node.get("name"),
                "source_pos": list(node["pos"]), "edges": [], "cores": [], "ix_ids": [],
                "ix_weights": {}, "pop_weight": 0, "role": "internal", "aggregation": False,
            }
            if "type" in node:
                sites[site_id]["source_type"] = node["type"]
        if not sites:
            raise ValueError("Expected at least one PoP")
        neighbors = {site: set() for site in sites}
        for edge in graph["edges"]:
            left, right = str(edge["source"]), str(edge["target"])
            if left not in sites or right not in sites or left == right:
                raise ValueError(f"Invalid inter-PoP link between {left!r} and {right!r}")
            neighbors[left].add(right)
            neighbors[right].add(left)

        # Disconnected datasets cannot supply routes between all of their PoPs.
        first = next(iter(sites))
        visited = {first}
        pending = [first]
        while pending:
            unvisited = neighbors[pending.pop()] - visited
            visited.update(unvisited)
            pending.extend(unvisited)
        if len(visited) != len(sites):
            raise ValueError("The TopoHub graph is disconnected")

        links = []
        for site in sorted(sites):
            sites[site]["degree"] = len(neighbors[site])
            links.extend({"left": site, "right": other, "reasons": ["topohub"]}
                         for other in sorted(neighbors[site]) if site < other)
        return sites, links

    @classmethod
    @lru_cache(maxsize=1)
    def _size_catalog(cls):
        """Index the installed package's connected geographic graphs by PoP count."""
        catalog = defaultdict(list)
        data = resources.files("topohub").joinpath("data")
        pending = [(family, data.joinpath(family)) for family in ("caida", "topozoo")]
        while pending:
            prefix, directory = pending.pop()
            for entry in directory.iterdir():
                key = f"{prefix}/{entry.name}"
                if entry.is_dir():
                    pending.append((key, entry))
                elif entry.name.endswith(".json"):
                    with entry.open("r", encoding="utf-8") as stream:
                        graph = json.load(stream)
                    try:
                        sites, _ = cls._read_graph(graph)
                    except (KeyError, TypeError, ValueError):
                        continue
                    catalog[len(sites)].append(key[:-5])
        return {size: sorted(keys) for size, keys in catalog.items()}

    def _explicit_targets(self, groups, pops, dataset):
        """Return one source PoP per IX site, in the order of the given groups."""
        attached = {ix for group in groups for ix in group["ix_ids"]}
        missing = attached - self.ix_to_node.keys()
        extra = self.ix_to_node.keys() - attached
        if missing or extra:
            raise ValueError("IX mapping differs from the AS attachments "
                             f"(missing {sorted(missing)}, unexpected {sorted(extra)})")
        targets = []
        for group in groups:
            ix_ids = group["ix_ids"]
            assigned = {self.ix_to_node[ix] for ix in ix_ids}
            if len(assigned) != 1:
                raise ValueError(f"Co-located IXs {ix_ids} must map to the same TopoHub node")
            node = assigned.pop()
            if node not in pops:
                raise ValueError(f"IXs {ix_ids} map to unknown node {node!r} in {dataset}")
            targets.append(node)
        if len(set(targets)) != len(targets):
            raise ValueError("Distinct IX sites must map to distinct TopoHub nodes")
        return targets

    def _plan_pops(self, sites, internal_locations, *, asn, seed):
        """Map the existing IX sites and return all imported PoPs and their links."""
        try:
            import topohub
        except ModuleNotFoundError as exc:
            if exc.name != "topohub":
                raise
            raise ModuleNotFoundError("Install 'topohub' to use TopoHubTopology") from exc

        seed = self.seed if seed is None else seed
        dataset = self.dataset
        if dataset is None:
            catalog = self._size_catalog()
            matches = catalog.get(self.external_pop_num)
            if not matches:
                nearest = sorted(catalog, key=lambda n: (abs(n - self.external_pop_num), n))[:3]
                raise ValueError(f"No TopoHub graph has exactly {self.external_pop_num} PoPs. "
                                 f"Nearest available sizes: {nearest}")
            dataset = Random(seed).choice(matches)
        try:
            graph = topohub.get(dataset)
        except KeyError as exc:
            raise ValueError(f"TopoHub dataset {dataset!r} was not found") from exc
        pops, links = self._read_graph(graph)
        if len(sites) > len(pops):
            raise ValueError(f"{dataset} has {len(pops)} PoPs for {len(sites)} IX sites")

        groups = [sites[key] for key in sorted(sites)]
        if self.ix_to_node is not None:
            candidates = self._explicit_targets(groups, pops, dataset)
        else:
            rng = Random(seed)
            candidates = sorted(pops)
            rng.shuffle(candidates)
            if self.map_algorithm == "degree":
                # Stable sorting after shuffling uses the seed only to resolve ties.
                rng.shuffle(groups)
                groups.sort(key=lambda group: group["pop_weight"], reverse=True)
                candidates.sort(key=lambda site: pops[site]["degree"], reverse=True)

        edge_to_pop = {}
        for group, site_id in zip(groups, candidates):
            pops[site_id].update(group, role="edge")
            edge_to_pop.update((edge, site_id) for edge in group["edges"])
        for index, site_id in enumerate(sorted(pops), start=1):
            if not pops[site_id]["edges"]:
                suffix = site_id if site_id.isascii() and site_id.isdigit() else f"s{index}"
                pops[site_id]["core_prefix"] = f"p{suffix}c"

        return {
            "pops": pops, "pop_links": links, "dataset": dataset, "seed": seed,
            "map_algorithm": self.map_algorithm, "edge_to_pop": edge_to_pop,
        }
