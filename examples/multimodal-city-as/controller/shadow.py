"""Analyze NSGA-II candidates without applying optimization results."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import random
import time


def validate_metrics(configs, metrics):
    if not isinstance(metrics, dict) or set(metrics) != {"schema_version", "source", "legs"}:
        raise ValueError("metrics require schema_version, source and legs")
    if (
        metrics["schema_version"] != "1.0"
        or not isinstance(metrics["source"], str)
        or not metrics["source"].strip()
    ):
        raise ValueError("metrics require version 1.0 and an explicit source")
    if not isinstance(metrics["legs"], dict) or set(metrics["legs"]) != set(configs):
        raise ValueError("metrics must cover every gateway")
    required = {"configured_latency_ms", "configured_capacity_mbps", "configured_jitter_ms"}
    for name, config in configs.items():
        entries = metrics["legs"][name]
        if not isinstance(entries, dict) or set(entries) != set(config["legs"]):
            raise ValueError(f"{name}: metrics must cover exactly the configured legs")
        for leg_id, values in entries.items():
            if not isinstance(values, dict) or set(values) != required:
                raise ValueError(f"{name}/{leg_id}: missing or unknown metric fields")
            for key, value in values.items():
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError(f"{name}/{leg_id}/{key}: finite nonnegative number required")
            if values["configured_capacity_mbps"] <= 0:
                raise ValueError("configured capacity must be positive")


def load_algorithm():
    spec = importlib.util.spec_from_file_location(
        "modal_shadow_nsgaii", Path(__file__).with_name("nsgaii.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def analyze(configs, observations, metrics, seed=0):
    validate_metrics(configs, metrics)
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    import networkx as nx

    algorithm = load_algorithm()
    graph = nx.DiGraph()
    for name in sorted(configs):
        graph.add_node(("gateway", name))
    eligible = []
    for name in sorted(configs):
        for leg_id, leg in sorted(configs[name]["legs"].items()):
            if observations.get(name, {}).get(leg_id, {}).get("status") != "up":
                continue
            value = metrics["legs"][name][leg_id]
            start, middle, end = ("gateway", name), ("leg", name, leg_id), ("gateway", leg["peer"])
            graph.add_edge(
                start,
                middle,
                status="UP",
                latency_ms=value["configured_latency_ms"],
                remaining_bandwidth_Mbps=value["configured_capacity_mbps"],
                jitter_ms=value["configured_jitter_ms"],
            )
            graph.add_edge(
                middle,
                end,
                status="UP",
                latency_ms=0,
                remaining_bandwidth_Mbps=value["configured_capacity_mbps"],
                jitter_ms=0,
            )
            eligible.append(
                {"source": name, "leg": leg_id, "peer": leg["peer"], "modality": leg["modality"]}
            )
    pairs = []
    token = algorithm._rng.set(random.Random(seed))
    try:
        for source in sorted(configs):
            for destination in sorted(configs):
                if source == destination:
                    continue
                candidates = []
                for individual in algorithm.get_paths_by_NSGAII(
                    graph, ("gateway", source), ("gateway", destination), popnum=20, generations=5
                ):
                    path = individual.solution
                    if (
                        path[0] != ("gateway", source)
                        or path[-1] != ("gateway", destination)
                        or len(path) % 2 != 1
                    ):
                        raise ValueError("invalid expanded candidate")
                    legs = []
                    for index in range(0, len(path) - 1, 2):
                        start, middle, end = path[index : index + 3]
                        if (
                            start[0] != "gateway"
                            or middle[:2] != ("leg", start[1])
                            or end[0] != "gateway"
                        ):
                            raise ValueError("invalid leg expansion")
                        leg_id = middle[2]
                        leg = configs[start[1]]["legs"][leg_id]
                        if (
                            leg["peer"] != end[1]
                            or not graph.has_edge(start, middle)
                            or not graph.has_edge(middle, end)
                        ):
                            raise ValueError("candidate references missing leg")
                        legs.append(
                            {
                                "source": start[1],
                                "leg": leg_id,
                                "peer": end[1],
                                "modality": leg["modality"],
                            }
                        )
                    values = [metrics["legs"][x["source"]][x["leg"]] for x in legs]
                    objective = {
                        "latency": sum(x["configured_latency_ms"] for x in values),
                        "bandwidth": -min(x["configured_capacity_mbps"] for x in values),
                        "jitter": max(x["configured_jitter_ms"] for x in values),
                    }
                    if any(
                        not math.isclose(objective[k], individual.objective[k]) for k in objective
                    ):
                        raise ValueError("expanded objectives differ from actual leg objectives")
                    candidates.append(
                        {
                            "legs": legs,
                            "rank": individual.rank,
                            "objectives": {
                                "configured_latency_sum_ms": objective["latency"],
                                "negative_configured_bottleneck_capacity_mbps": objective[
                                    "bandwidth"
                                ],
                                "configured_jitter_max_ms": objective["jitter"],
                            },
                        }
                    )
                pairs.append(
                    {"source": source, "destination": destination, "candidates": candidates}
                )
    finally:
        algorithm._rng.reset(token)
    return {
        "policy": "nsgaii-shadow",
        "analysis_only": True,
        "optimization_applied": False,
        "status": "ok",
        "seed": seed,
        "metric_source": metrics["source"],
        "metric_semantics": "explicit configured experiment values, not live remaining "
        "bandwidth or one-way measurements",
        "observation_semantics": "current controller poll of reported UP legs; no agent sample"
        " timestamp/freshness guarantee",
        "analyzed_at": time.time(),
        "eligible_legs": eligible,
        "pairs": pairs,
    }
