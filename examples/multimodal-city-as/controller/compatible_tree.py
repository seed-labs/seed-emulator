"""Join NSGA-II candidates without rewriting an already fixed destination
suffix.
"""

from __future__ import annotations

from collections import deque
import importlib.util
from pathlib import Path


def load_shadow():
    spec = importlib.util.spec_from_file_location(
        "modal_tree_shadow", Path(__file__).with_name("shadow.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def objectives(legs, metrics):
    values = [metrics["legs"][leg["source"]][leg["leg"]] for leg in legs]
    return {
        "configured_latency_sum_ms": sum(value["configured_latency_ms"] for value in values),
        "negative_configured_bottleneck_capacity_mbps": -min(
            value["configured_capacity_mbps"] for value in values
        ),
        "configured_jitter_max_ms": max(value["configured_jitter_ms"] for value in values),
    }


def validate_path(configs, observations, source, destination, legs):
    if not isinstance(legs, list) or not legs:
        raise ValueError("candidate must contain actual legs")
    current, visited = source, {source}
    for step in legs:
        if not isinstance(step, dict) or step.get("source") != current:
            raise ValueError("candidate is not a continuous path")
        leg = configs[current]["legs"].get(step.get("leg"))
        if (
            leg is None
            or step.get("peer") != leg["peer"]
            or step.get("modality") != leg["modality"]
        ):
            raise ValueError("candidate references a nonexistent leg")
        if observations.get(current, {}).get(step["leg"], {}).get("status") != "up":
            raise ValueError("candidate contains a non-UP leg")
        current = leg["peer"]
        if current not in configs or current in visited:
            raise ValueError("candidate contains a cycle or unknown gateway")
        visited.add(current)
    if current != destination:
        raise ValueError("candidate does not reach its destination")


def trace(configs, fixed, source, destination):
    current, visited, path = source, set(), []
    while current != destination:
        if current in visited or current not in fixed:
            raise ValueError("destination forwarding tree is incomplete or cyclic")
        visited.add(current)
        route = fixed[current]
        if route.get("action") != "forward":
            raise ValueError("premature deliver in destination tree")
        leg = configs[current]["legs"][route["leg"]]
        path.append(
            {
                "source": current,
                "leg": route["leg"],
                "peer": leg["peer"],
                "modality": leg["modality"],
            }
        )
        current = leg["peer"]
    if fixed[destination] != {"action": "deliver"}:
        raise ValueError("destination must deliver locally")
    return path


def attach_candidate(configs, fixed, source, destination, legs):
    for index, step in enumerate(legs):
        if step["source"] in fixed:
            if trace(configs, fixed, step["source"], destination) != legs[index:]:
                return False
            break
    for step in legs:
        if step["source"] not in fixed:
            fixed[step["source"]] = {"action": "forward", "leg": step["leg"]}
    return True


def fallback_prefix(configs, observations, fixed, source):
    queue, visited = deque([(source, [])]), {source}
    while queue:
        current, path = queue.popleft()
        if current in fixed:
            return path
        for leg_id, leg in sorted(configs[current]["legs"].items()):
            if observations.get(current, {}).get(leg_id, {}).get("status") != "up":
                continue
            peer = leg["peer"]
            if peer not in visited:
                visited.add(peer)
                queue.append(
                    (
                        peer,
                        path
                        + [
                            {
                                "source": current,
                                "leg": leg_id,
                                "peer": peer,
                                "modality": leg["modality"],
                            }
                        ],
                    )
                )
    raise ValueError(f"no UP path from {source} to fixed destination tree")


def build_from_analysis(configs, observations, metrics, analysis, baseline):
    load_shadow().validate_metrics(configs, metrics)
    if analysis.get("status") != "ok":
        raise ValueError("NSGA-II candidate analysis did not succeed")
    pairs = {}
    for pair in analysis["pairs"]:
        key = (pair["source"], pair["destination"])
        if key in pairs or key[0] not in configs or key[1] not in configs or key[0] == key[1]:
            raise ValueError("invalid or duplicate candidate pair")
        pairs[key] = pair["candidates"]
        for candidate in pair["candidates"]:
            validate_path(configs, observations, *key, candidate["legs"])
            recalculated = objectives(candidate["legs"], metrics)
            if candidate.get("objectives") != recalculated:
                raise ValueError("candidate objectives differ from actual legs")
            rank = candidate.get("rank")
            if type(rank) is not int or rank < 1:
                raise ValueError("candidate rank must be a positive integer")
    tables, destinations = {name: {} for name in configs}, []
    selected_count = 0
    for destination in sorted(configs):
        fixed = {destination: {"action": "deliver"}}
        choices = []
        for source in sorted(configs):
            if source in fixed:
                continue
            candidates = sorted(
                pairs.get((source, destination), []),
                key=lambda c: (
                    c["rank"],
                    c["objectives"]["configured_latency_sum_ms"],
                    c["objectives"]["negative_configured_bottleneck_capacity_mbps"],
                    c["objectives"]["configured_jitter_max_ms"],
                    tuple((x["source"], x["leg"]) for x in c["legs"]),
                ),
            )
            rejected = []
            for candidate in candidates:
                if attach_candidate(configs, fixed, source, destination, candidate["legs"]):
                    selected_count += 1
                    choices.append(
                        {
                            "source": source,
                            "selection": "nsgaii_candidate",
                            "candidate": candidate,
                            "rejected": rejected,
                        }
                    )
                    break
                rejected.append({"legs": candidate["legs"], "reason": "incompatible_fixed_suffix"})
            else:
                prefix = fallback_prefix(configs, observations, fixed, source)
                for step in prefix:
                    fixed[step["source"]] = {"action": "forward", "leg": step["leg"]}
                choices.append(
                    {
                        "source": source,
                        "selection": "bfs_attachment_fallback",
                        "reason": "no_compatible_candidate" if candidates else "no_candidate",
                        "prefix": prefix,
                        "rejected": rejected,
                    }
                )
        eid = str(configs[destination]["endpoint_id"])
        final_paths = []
        baseline_fixed = {name: baseline[name][eid] for name in configs}
        for source in sorted(configs):
            tables[source][eid] = dict(fixed[source])
            if source == destination:
                continue
            path = trace(configs, fixed, source, destination)
            validate_path(configs, observations, source, destination, path)
            bfs_path = trace(configs, baseline_fixed, source, destination)
            final_paths.append(
                {
                    "source": source,
                    "legs": path,
                    "objectives": objectives(path, metrics),
                    "bfs_legs": bfs_path,
                    "bfs_objectives": objectives(bfs_path, metrics),
                    "differs_from_bfs": path != bfs_path,
                }
            )
        destinations.append(
            {
                "destination": destination,
                "eid": eid,
                "choices": choices,
                "final_paths": final_paths,
            }
        )
    return tables, {
        "policy": "nsgaii-compatible-tree",
        "status": "ok",
        "analysis_only": False,
        "optimization_selected": selected_count > 0,
        "optimization_applied": False,
        "metric_source": metrics["source"],
        "metric_semantics": analysis.get("metric_semantics"),
        "selection_order": "destination then source sorted; rank, latency, negative "
        "capacity, jitter lexicographic",
        "constraints": "fixed suffixes cannot be overwritten; complete desired trees"
        " are acyclic, updates are not transactional",
        "selected_candidate_count": selected_count,
        "changed_path_count": sum(
            p["differs_from_bfs"] for d in destinations for p in d["final_paths"]
        ),
        "fallback_count": sum(
            c["selection"] == "bfs_attachment_fallback" for d in destinations for c in d["choices"]
        ),
        "destinations": destinations,
    }


def plan(configs, observations, metrics, seed, baseline):
    analysis = load_shadow().analyze(configs, observations, metrics, seed)
    tables, tree = build_from_analysis(configs, observations, metrics, analysis, baseline)
    return tables, analysis, tree
