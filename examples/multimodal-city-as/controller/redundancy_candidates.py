"""Pair-scoped NSGA-II adapter for configured route metrics.

Expand each directed leg into its own node: a DiGraph must not collapse parallel
modalities. Default metric values are experiment parameters, not measurements.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import random


def _load(name):
    spec = importlib.util.spec_from_file_location(
        "redundancy_" + name, Path(__file__).with_name(name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Per-directed-leg (latency ms, capacity Mbps, jitter ms). These deliberately
# simple modality tradeoffs allow an offline experiment without inventing live
# measurements or changing the national graph.
SYNTHETIC_DEFAULTS = {
    "ipv4": (10.0, 100.0, 2.0),
    "ipv6": (9.0, 100.0, 1.5),
    "geonet": (12.0, 80.0, 2.5),
    "mpls": (6.0, 200.0, 0.5),
    "scion": (8.0, 150.0, 1.0),
}


def synthetic_metrics(configs):
    keys = ("configured_latency_ms", "configured_capacity_mbps", "configured_jitter_ms")
    return {
        "schema_version": "1.0",
        "source": "configured experiment values; not measured latency, capacity or jitter",
        "legs": {
            name: {leg_id: dict(zip(keys, SYNTHETIC_DEFAULTS[leg["modality"]]))
                   for leg_id, leg in config["legs"].items()}
            for name, config in configs.items()
        },
    }


class CandidateGenerator:
    population = 24
    generations = 8

    def __init__(self, configs, metrics=None, seed=0):
        if type(seed) is not int:
            raise ValueError("seed must be an integer")
        self.configs, self.seed = configs, seed
        self.synthetic = metrics is None
        self.metrics = synthetic_metrics(configs) if metrics is None else metrics
        shadow = _load("shadow")
        shadow.validate_metrics(configs, self.metrics)
        self.algorithm = shadow.load_algorithm()

    def generate(self, observations, source, destination):
        import networkx as nx

        graph = nx.DiGraph()
        graph.add_nodes_from(("gateway", name) for name in sorted(self.configs))
        for name, config in sorted(self.configs.items()):
            for leg_id, leg in sorted(config["legs"].items()):
                if observations[name][leg_id]["status"] != "up":
                    continue
                value = self.metrics["legs"][name][leg_id]
                start, middle, end = ("gateway", name), ("leg", name, leg_id), ("gateway", leg["peer"])
                graph.add_edge(start, middle, status="UP",
                               latency_ms=value["configured_latency_ms"],
                               remaining_bandwidth_Mbps=value["configured_capacity_mbps"],
                               jitter_ms=value["configured_jitter_ms"])
                graph.add_edge(middle, end, status="UP", latency_ms=0,
                               remaining_bandwidth_Mbps=value["configured_capacity_mbps"], jitter_ms=0)
        token = self.algorithm._rng.set(random.Random(self.seed))
        try:
            individuals = self.algorithm.get_paths_by_NSGAII(
                graph, ("gateway", source), ("gateway", destination),
                popnum=self.population, generations=self.generations,
            )
        finally:
            self.algorithm._rng.reset(token)
        candidates, details = [], []
        for individual in individuals:
            expanded = individual.solution
            if (not expanded or expanded[0] != ("gateway", source)
                    or expanded[-1] != ("gateway", destination) or len(expanded) % 2 != 1):
                raise ValueError("invalid NSGA-II endpoint or leg expansion")
            path = []
            for index in range(0, len(expanded) - 1, 2):
                start, middle, end = expanded[index:index + 3]
                if (start[0] != "gateway" or middle[:2] != ("leg", start[1])
                        or end[0] != "gateway" or not graph.has_edge(start, middle)
                        or not graph.has_edge(middle, end)):
                    raise ValueError("NSGA-II candidate references missing leg")
                path.append((start[1], middle[2]))
            path = tuple(path)
            if not 1 <= len(path) <= 63 or len({node for node, _ in path} | {destination}) != len(path) + 1:
                continue  # Respect the existing shim's hop bound and simple gateway paths.
            if path in candidates:
                continue
            candidates.append(path)
            details.append({"path": [{"source": n, "leg": l} for n, l in path],
                            "rank": individual.rank, "objectives": dict(individual.objective)})
        return candidates, {
            "algorithm": "NSGA-II", "implementation": "controller/nsgaii.py",
            "population": self.population, "generations": self.generations, "seed": self.seed,
            "metric_source": self.metrics["source"], "synthetic_defaults": self.synthetic,
            "metric_semantics": "configured latency sum, negative bottleneck capacity, maximum jitter; not live telemetry",
            "search_semantics": "bounded evolutionary heuristic, 20 shortest-path seeds; not exhaustive or an infeasibility proof",
            "candidate_count": len(candidates), "candidates": details,
        }
